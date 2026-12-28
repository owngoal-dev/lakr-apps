#!/usr/bin/env python3
"""Publish built app artifacts (.deb, .ipa, .png, .meta.json) into the dedicated
`storage` GitHub Release and prune superseded versions beyond `keep_versions`.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile


def gh_run(args: list[str], capture: bool = False) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    res = subprocess.run(["gh", *args], check=True, capture_output=capture, text=True, env=env)
    return res.stdout if capture else ""


def ensure_storage_release(repo_slug: str, tag: str) -> dict:
    try:
        raw = gh_run(["api", f"repos/{repo_slug}/releases/tags/{tag}"], capture=True)
        return json.loads(raw)
    except subprocess.CalledProcessError:
        print(f"[publish-storage] creating release tag '{tag}' on {repo_slug}")
        gh_run(
            [
                "release",
                "create",
                tag,
                "--repo",
                repo_slug,
                "--title",
                "Package Storage",
                "--notes",
                "Automated binary storage for APT repository .deb/.ipa artifacts.",
            ]
        )
        raw = gh_run(["api", f"repos/{repo_slug}/releases/tags/{tag}"], capture=True)
        return json.loads(raw)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=pathlib.Path)
    parser.add_argument("--artifacts-dir", required=True, type=pathlib.Path)
    parser.add_argument("--repo", default="")
    args = parser.parse_args()

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    repo_cfg = manifest["repository"]
    repo_slug = args.repo or os.environ.get("GITHUB_REPOSITORY") or f"{repo_cfg['owner']}/{repo_cfg['name']}"
    storage_tag = repo_cfg.get("storage_tag", "storage")
    keep_versions = max(1, int(repo_cfg.get("keep_versions", 2)))

    artifacts_dir = args.artifacts_dir.resolve()
    meta_files = sorted(artifacts_dir.rglob("*.meta.json"))
    if not meta_files:
        print("[publish-storage] no .meta.json files found; nothing to publish")
        return 0

    release = ensure_storage_release(repo_slug, storage_tag)
    existing_assets = {a["name"]: a for a in release.get("assets", [])}

    upload_files: list[pathlib.Path] = []
    touched_packages: set[str] = set()

    for meta_path in meta_files:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        base_dir = meta_path.parent
        pkg_id = meta["package_id"]
        touched_packages.add(pkg_id)

        candidates = [meta_path]
        sha_file = base_dir / f"{meta['app_id']}.sha256"
        if sha_file.is_file():
            candidates.append(sha_file)
        if meta.get("icon_filename"):
            icon_file = base_dir / meta["icon_filename"]
            if icon_file.is_file():
                candidates.append(icon_file)
        ipa_name = (meta.get("ipa") or {}).get("filename")
        if ipa_name and (base_dir / ipa_name).is_file():
            candidates.append(base_dir / ipa_name)
        for deb in meta.get("debs", []):
            deb_file = base_dir / deb["filename"]
            if not deb_file.is_file():
                raise SystemExit(f"error: missing deb referenced by {meta_path}: {deb_file}")
            candidates.append(deb_file)

        upload_files.extend(candidates)

    # Upload all new/updated assets with --clobber so re-runs overwrite cleanly.
    print(f"[publish-storage] uploading {len(upload_files)} asset(s) to {repo_slug}@{storage_tag}")
    gh_run(
        [
            "release",
            "upload",
            storage_tag,
            "--repo",
            repo_slug,
            "--clobber",
            *[str(p) for p in upload_files],
        ]
    )

    # Re-fetch release to prune older versions per (package_id, arch) and refresh SHA256SUMS.
    release = json.loads(gh_run(["api", f"repos/{repo_slug}/releases/tags/{storage_tag}"], capture=True))
    assets = release.get("assets", [])

    for pkg_id in sorted(touched_packages):
        for suffix in ("_iphoneos-arm64e.deb", "_iphoneos-arm64.deb", ".ipa"):
            matching = [
                a
                for a in assets
                if a["name"].startswith(pkg_id + "_") and a["name"].endswith(suffix)
            ]
            matching.sort(key=lambda a: a.get("updated_at") or a.get("created_at") or "", reverse=True)
            for stale in matching[keep_versions:]:
                print(f"[publish-storage] pruning old asset: {stale['name']}")
                gh_run(["release", "delete-asset", storage_tag, stale["name"], "--repo", repo_slug, "--yes"])

    # Aggregate SHA256SUMS from all per-app .sha256 assets currently on the release.
    release = json.loads(gh_run(["api", f"repos/{repo_slug}/releases/tags/{storage_tag}"], capture=True))
    assets = release.get("assets", [])
    active_names = {a["name"] for a in assets}
    checksum_lines: dict[str, str] = {}

    with tempfile.TemporaryDirectory(prefix="lakr-sums-") as tmpdir:
        tmp = pathlib.Path(tmpdir)
        for asset in assets:
            if not asset["name"].endswith(".sha256"):
                continue
            dst = tmp / asset["name"]
            gh_run(
                [
                    "release",
                    "download",
                    storage_tag,
                    "--repo",
                    repo_slug,
                    "--pattern",
                    asset["name"],
                    "--dir",
                    str(tmp),
                    "--clobber",
                ]
            )
            for line in dst.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split()
                if len(parts) == 2 and parts[1] in active_names:
                    checksum_lines[parts[1]] = parts[0]

        sums_path = tmp / "SHA256SUMS"
        sums_path.write_text(
            "".join(f"{digest}  {name}\n" for name, digest in sorted(checksum_lines.items())),
            encoding="utf-8",
        )
        gh_run(["release", "upload", storage_tag, "--repo", repo_slug, "--clobber", str(sums_path)])

    print(f"[publish-storage] OK ({len(checksum_lines)} checksummed active archive(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
