#!/usr/bin/env python3
"""Determine which apps in apps.json need to be rebuilt by comparing upstream
commit SHAs (and optionally local packaging script digest) against the state
stored on the `storage` GitHub Release.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request


def github_api_json(url: str, token: str | None) -> dict | list | None:
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "lakr-apps-pipeline")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def fetch_raw_text(url: str, token: str | None) -> str | None:
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "lakr-apps-pipeline")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def pipeline_digest(repo_root: pathlib.Path) -> str:
    h = hashlib.sha256()
    for rel in sorted(
        [
            "apps.json",
            "scripts/patch-project.py",
            "scripts/build-app.sh",
            "scripts/rewrite-and-sign.py",
            "scripts/package-ipa-deb.py",
        ]
    ):
        p = repo_root / rel
        if p.is_file():
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
    return h.hexdigest()[:16]


def resolve_upstream(upstream: str, track: str, ref_override: str, token: str | None) -> tuple[str, str]:
    if ref_override:
        commit = github_api_json(f"https://api.github.com/repos/{upstream}/commits/{ref_override}", token)
        if not isinstance(commit, dict) or not commit.get("sha"):
            raise SystemExit(f"error: failed to resolve {upstream}@{ref_override}")
        return ref_override, commit["sha"]

    if track == "latest_release":
        rel = github_api_json(f"https://api.github.com/repos/{upstream}/releases/latest", token)
        if isinstance(rel, dict) and rel.get("tag_name"):
            tag = rel["tag_name"]
            commit = github_api_json(f"https://api.github.com/repos/{upstream}/commits/{tag}", token)
            if isinstance(commit, dict) and commit.get("sha"):
                return tag, commit["sha"]

    repo = github_api_json(f"https://api.github.com/repos/{upstream}", token)
    if not isinstance(repo, dict):
        raise SystemExit(f"error: failed to inspect upstream repo {upstream}")
    branch = repo.get("default_branch", "main")
    commit = github_api_json(f"https://api.github.com/repos/{upstream}/commits/{branch}", token)
    if not isinstance(commit, dict) or not commit.get("sha"):
        raise SystemExit(f"error: failed to resolve {upstream}@{branch}")
    return branch, commit["sha"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=pathlib.Path)
    parser.add_argument("--target-app", default="all")
    parser.add_argument("--ref-override", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--github-output", type=pathlib.Path)
    args = parser.parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or None
    repo_root = args.manifest.resolve().parent
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    repo_cfg = manifest["repository"]
    repo_slug = os.environ.get("GITHUB_REPOSITORY") or f"{repo_cfg['owner']}/{repo_cfg['name']}"
    storage_tag = repo_cfg.get("storage_tag", "storage")
    p_digest = pipeline_digest(repo_root)

    storage_rel = github_api_json(f"https://api.github.com/repos/{repo_slug}/releases/tags/{storage_tag}", token)
    asset_urls: dict[str, str] = {}
    if isinstance(storage_rel, dict):
        for asset in storage_rel.get("assets", []):
            asset_urls[asset["name"]] = asset["browser_download_url"]

    include: list[dict] = []
    for app in manifest["apps"]:
        app_id = app["id"]
        if args.target_app not in ("", "all") and app_id != args.target_app:
            continue

        ref_override = args.ref_override if args.target_app == app_id else ""
        ref, sha = resolve_upstream(app["upstream"], app.get("track", "default_branch"), ref_override, token)

        prev_sha = ""
        prev_digest = ""
        meta_url = asset_urls.get(f"{app_id}.meta.json")
        if meta_url:
            raw = fetch_raw_text(meta_url, token)
            if raw:
                try:
                    prev_meta = json.loads(raw)
                    prev_sha = str(prev_meta.get("upstream_sha", ""))
                    prev_digest = str(prev_meta.get("pipeline_digest", ""))
                except json.JSONDecodeError:
                    pass

        needs_build = args.force or (sha != prev_sha) or (p_digest != prev_digest)
        reason = "forced" if args.force else ("upstream changed" if sha != prev_sha else ("pipeline changed" if p_digest != prev_digest else "up-to-date"))
        print(f"[detect] {app_id}: upstream={app['upstream']}@{ref} ({sha[:8]}), prev={prev_sha[:8] or 'none'} -> {reason}")
        if needs_build:
            include.append(
                {
                    "id": app_id,
                    "name": app["name"],
                    "upstream": app["upstream"],
                    "ref": ref,
                    "sha": sha,
                    "submodules": bool(app.get("submodules", False)),
                    "needs_metal": bool(app.get("needs_metal", False)),
                    "pipeline_digest": p_digest,
                }
            )

    matrix_json = json.dumps({"include": include}, separators=(",", ":"))
    has_changes = "true" if include else "false"
    print(f"[detect] matrix={matrix_json}")

    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"matrix={matrix_json}\n")
            fh.write(f"has_changes={has_changes}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
