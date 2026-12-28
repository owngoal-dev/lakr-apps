#!/usr/bin/env python3
"""Build the static GitHub Pages APT repository (_site/) from either the
`storage` GitHub Release or a local directory (for offline testing).

Generates:
  - _site/Packages, _site/Packages.xz, _site/Release
  - _site/icons/<package_id>.png
  - _site/depictions/<package_id>.json (Sileo Native Depiction)
  - _site/index.html + _site/.nojekyll

All `Filename:` entries in `Packages` are rewritten to public HTTPS URLs
pointing at the `storage` Release so Pages stays tiny and git stays script-only.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import urllib.request


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_file(url: str, dst: pathlib.Path, token: str | None) -> None:
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "lakr-apps-apt-builder")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=120) as resp, dst.open("wb") as out:
        shutil.copyfileobj(resp, out)


def parse_control_from_deb(deb_path: pathlib.Path) -> dict[str, str]:
    raw = subprocess.run(["dpkg-deb", "-f", str(deb_path)], check=True, capture_output=True, text=True).stdout
    fields: dict[str, str] = {}
    last_key = ""
    for line in raw.splitlines():
        if not line:
            continue
        if line[0] in (" ", "\t") and last_key:
            fields[last_key] += "\n" + line
        elif ":" in line:
            key, val = line.split(":", 1)
            fields[key.strip()] = val.strip()
            last_key = key.strip()
    return fields


def build_packages_pure_python(debs: list[pathlib.Path], url_map: dict[str, str]) -> str:
    """Fallback Packages generator when apt-ftparchive is unavailable (e.g. local macOS)."""
    stanzas: list[str] = []
    for deb in sorted(debs, key=lambda p: p.name):
        raw = subprocess.run(["dpkg-deb", "-f", str(deb)], check=True, capture_output=True, text=True).stdout.strip()
        data = deb.read_bytes()
        md5 = hashlib.md5(data).hexdigest()
        sha1 = hashlib.sha1(data).hexdigest()
        sha256 = hashlib.sha256(data).hexdigest()
        filename = url_map.get(deb.name, f"debs/{deb.name}")
        stanza = "\n".join(
            [
                raw,
                f"Filename: {filename}",
                f"Size: {len(data)}",
                f"MD5sum: {md5}",
                f"SHA1: {sha1}",
                f"SHA256: {sha256}",
            ]
        )
        stanzas.append(stanza)
    return "\n\n".join(stanzas) + ("\n" if stanzas else "")


def build_release_pure_python(repo_cfg: dict, index_dir: pathlib.Path) -> str:
    files = sorted(p for p in index_dir.iterdir() if p.is_file())
    lines = [
        f"Origin: {repo_cfg['origin']}",
        f"Label: {repo_cfg['label']}",
        f"Suite: {repo_cfg['suite']}",
        "Version: 1.0",
        f"Codename: {repo_cfg['codename']}",
        f"Architectures: {' '.join(repo_cfg['architectures'])}",
        "Components: main",
        f"Description: {repo_cfg['description']}",
    ]
    for label, algo in (("MD5Sum", hashlib.md5), ("SHA256", hashlib.sha256)):
        lines.append(f"{label}:")
        for f in files:
            data = f.read_bytes()
            lines.append(f" {algo(data).hexdigest()} {len(data)} {f.name}")
    return "\n".join(lines) + "\n"


def make_sileo_depiction(app_cfg: dict, meta: dict | None, pages_url: str) -> dict:
    pkg_id = app_cfg["package_id"]
    version = (meta or {}).get("version", "latest")
    min_ios = (meta or {}).get("minimum_os_version", app_cfg["min_ios"])
    upstream = app_cfg["upstream"]
    upstream_sha = ((meta or {}).get("upstream_sha") or "")[:8]
    ent_keys = (meta or {}).get("entitlements_keys") or []
    return {
        "minVersion": "0.1",
        "headerImage": "",
        "tintColor": "#0A84FF",
        "tabs": [
            {
                "tabname": "Details",
                "class": "DepictionStackView",
                "views": [
                    {
                        "class": "DepictionSubheaderView",
                        "title": app_cfg["name"],
                        "useBoldText": True,
                        "useBottomMargin": False,
                    },
                    {
                        "class": "DepictionMarkdownView",
                        "markdown": app_cfg.get("description") or app_cfg.get("summary") or app_cfg["name"],
                    },
                    {"class": "DepictionSeparatorView"},
                    {"class": "DepictionTableTextView", "title": "Version", "text": version},
                    {"class": "DepictionTableTextView", "title": "Bundle ID", "text": pkg_id},
                    {"class": "DepictionTableTextView", "title": "Minimum iOS", "text": f"iOS {min_ios}+"},
                    {"class": "DepictionTableTextView", "title": "Upstream", "text": f"{upstream}@{upstream_sha}" if upstream_sha else upstream},
                    {"class": "DepictionTableTextView", "title": "Entitlements", "text": ", ".join(ent_keys) if ent_keys else "Sandboxed default"},
                    {
                        "class": "DepictionTableButtonView",
                        "title": "Upstream Source",
                        "action": app_cfg.get("homepage", f"https://github.com/{upstream}"),
                    },
                ],
            }
        ],
    }


def make_index_html(repo_cfg: dict, apps: list[dict], metas: dict[str, dict], pages_url: str) -> str:
    source_url = pages_url.rstrip("/") + "/"
    cards = []
    for app in apps:
        meta = metas.get(app["id"]) or {}
        pkg = app["package_id"]
        ver = html.escape(str(meta.get("version", "pending")))
        name = html.escape(app["name"])
        summary = html.escape(app.get("summary", ""))
        homepage = html.escape(app.get("homepage", "#"))
        icon_tag = (
            f'<img src="icons/{html.escape(pkg)}.png" alt="{name}" class="icon" />'
            if meta.get("has_icon")
            else '<div class="icon placeholder"></div>'
        )
        cards.append(
            f"""
            <div class="card">
              {icon_tag}
              <div class="info">
                <div class="title">{name} <span class="ver">{ver}</span></div>
                <div class="pkg">{html.escape(pkg)}</div>
                <div class="desc">{summary}</div>
                <a class="link" href="{homepage}">Upstream ↗</a>
              </div>
            </div>
            """
        )

    title = html.escape(repo_cfg["label"])
    desc = html.escape(repo_cfg["description"])
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{title}</title>
  <link rel="icon" type="image/png" href="CydiaIcon.png" />
  <style>
    :root {{ color-scheme: light dark; font-family: -apple-system, BlinkMacSystemFont, sans-serif; }}
    body {{ max-width: 780px; margin: 40px auto; padding: 0 20px; line-height: 1.5; }}
    h1 {{ margin: 0 0 8px; font-size: 28px; }}
    p.sub {{ opacity: 0.75; margin: 0 0 20px; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 28px; }}
    .btn {{ display: inline-block; padding: 10px 16px; border-radius: 10px; text-decoration: none; font-weight: 600; background: #0a84ff; color: #fff; }}
    .btn.sec {{ background: rgba(128,128,128,0.18); color: inherit; }}
    .grid {{ display: grid; gap: 14px; }}
    .card {{ display: flex; gap: 14px; padding: 14px; border-radius: 14px; background: rgba(128,128,128,0.1); align-items: center; }}
    .icon {{ width: 56px; height: 56px; border-radius: 13px; flex-shrink: 0; object-fit: cover; }}
    .icon.placeholder {{ background: rgba(128,128,128,0.25); }}
    .title {{ font-weight: 700; font-size: 16px; }}
    .ver {{ font-weight: 500; font-size: 12px; opacity: 0.7; margin-left: 6px; }}
    .pkg {{ font-family: ui-monospace, SFMono-Regular, monospace; font-size: 12px; opacity: 0.7; }}
    .desc {{ font-size: 14px; margin: 4px 0; }}
    .link {{ font-size: 13px; color: #0a84ff; text-decoration: none; }}
    code {{ background: rgba(128,128,128,0.15); padding: 2px 6px; border-radius: 6px; }}
  </style>
</head>
<body>
  <h1>{title}</h1>
  <p class="sub">{desc}</p>
  <div class="actions">
    <a class="btn" href="irisin://repository/add?url={html.escape(source_url)}">Add to Irisin</a>
    <a class="btn sec" href="sileo://source/{html.escape(source_url)}">Add to Sileo</a>
    <a class="btn sec" href="zbra://sources/add/{html.escape(source_url)}">Add to Zebra</a>
  </div>
  <p>Repository URL: <code>{html.escape(source_url)}</code></p>
  <div class="grid">
    {''.join(cards)}
  </div>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=pathlib.Path)
    parser.add_argument("--output-dir", required=True, type=pathlib.Path)
    parser.add_argument("--pages-url", default="")
    parser.add_argument("--repo", default="")
    parser.add_argument("--local-dir", type=pathlib.Path, help="Build from local artifacts dir instead of GitHub storage release")
    args = parser.parse_args()

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    repo_cfg = manifest["repository"]
    repo_slug = args.repo or os.environ.get("GITHUB_REPOSITORY") or f"{repo_cfg['owner']}/{repo_cfg['name']}"
    storage_tag = repo_cfg.get("storage_tag", "storage")
    pages_url = (args.pages_url or f"https://{repo_cfg['owner']}.github.io/{repo_cfg['name']}").rstrip("/")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or None

    with tempfile.TemporaryDirectory(prefix="lakr-apt-") as tmpdir:
        tmp = pathlib.Path(tmpdir)
        pool_debs = tmp / "pool" / "debs"
        index_dir = tmp / "indexes"
        site_dir = tmp / "site"
        pool_debs.mkdir(parents=True)
        index_dir.mkdir(parents=True)
        (site_dir / "icons").mkdir(parents=True)
        (site_dir / "depictions").mkdir(parents=True)

        url_map: dict[str, str] = {}
        metas: dict[str, dict] = {}

        if args.local_dir:
            src_dir = args.local_dir.resolve()
            for p in sorted(src_dir.rglob("*.deb")):
                shutil.copy2(p, pool_debs / p.name)
                url_map[p.name] = f"https://github.com/{repo_slug}/releases/download/{storage_tag}/{p.name}"
            for p in sorted(src_dir.rglob("*.png")):
                shutil.copy2(p, site_dir / "icons" / p.name)
            for p in sorted(src_dir.rglob("*.meta.json")):
                m = json.loads(p.read_text(encoding="utf-8"))
                metas[m["app_id"]] = m
        else:
            api_url = f"https://api.github.com/repos/{repo_slug}/releases/tags/{storage_tag}"
            req = urllib.request.Request(api_url)
            req.add_header("Accept", "application/vnd.github+json")
            req.add_header("User-Agent", "lakr-apps-apt-builder")
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            with urllib.request.urlopen(req, timeout=30) as resp:
                release = json.loads(resp.read().decode("utf-8"))

            assets = release.get("assets", [])
            expected_sums: dict[str, str] = {}
            for a in assets:
                if a["name"] == "SHA256SUMS":
                    sums_dst = tmp / "SHA256SUMS"
                    download_file(a["browser_download_url"], sums_dst, token)
                    for line in sums_dst.read_text(encoding="utf-8").splitlines():
                        parts = line.strip().split()
                        if len(parts) == 2:
                            expected_sums[parts[1]] = parts[0]

            for a in assets:
                name = a["name"]
                dl_url = a["browser_download_url"]
                if name.endswith(".deb"):
                    dst = pool_debs / name
                    download_file(dl_url, dst, token)
                    if name in expected_sums and sha256_file(dst) != expected_sums[name]:
                        raise SystemExit(f"error: SHA-256 mismatch for {name}")
                    url_map[name] = dl_url
                elif name.endswith(".png"):
                    download_file(dl_url, site_dir / "icons" / name, token)
                elif name.endswith(".meta.json"):
                    dst = tmp / name
                    download_file(dl_url, dst, token)
                    m = json.loads(dst.read_text(encoding="utf-8"))
                    metas[m["app_id"]] = m

        deb_files = sorted(pool_debs.glob("*.deb"))
        if not deb_files:
            raise SystemExit("error: no .deb files available to index")

        apt_ftparchive = shutil.which("apt-ftparchive")
        packages_path = index_dir / "Packages"
        if apt_ftparchive:
            raw_pkgs = subprocess.run(
                [apt_ftparchive, "packages", "debs"],
                cwd=tmp / "pool",
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            rewritten_lines = []
            seen: set[str] = set()
            for line in raw_pkgs.splitlines():
                if line.startswith("Filename: "):
                    fname = pathlib.Path(line[len("Filename: ") :].strip()).name
                    if fname not in url_map:
                        raise SystemExit(f"error: missing URL mapping for {fname}")
                    rewritten_lines.append(f"Filename: {url_map[fname]}")
                    seen.add(fname)
                else:
                    rewritten_lines.append(line)
            missing = set(url_map.keys()) - seen
            if missing:
                raise SystemExit(f"error: Packages missing Filename entries for: {sorted(missing)}")
            packages_path.write_text("\n".join(rewritten_lines) + "\n", encoding="utf-8")
        else:
            packages_path.write_text(build_packages_pure_python(deb_files, url_map), encoding="utf-8")

        subprocess.run(["xz", "-9e", "-k", "-f", str(packages_path)], check=True)

        release_path = site_dir / "Release"
        if apt_ftparchive:
            rel_txt = subprocess.run(
                [
                    apt_ftparchive,
                    "-o", f"APT::FTPArchive::Release::Origin={repo_cfg['origin']}",
                    "-o", f"APT::FTPArchive::Release::Label={repo_cfg['label']}",
                    "-o", f"APT::FTPArchive::Release::Suite={repo_cfg['suite']}",
                    "-o", "APT::FTPArchive::Release::Version=1.0",
                    "-o", f"APT::FTPArchive::Release::Codename={repo_cfg['codename']}",
                    "-o", f"APT::FTPArchive::Release::Architectures={' '.join(repo_cfg['architectures'])}",
                    "-o", "APT::FTPArchive::Release::Components=main",
                    "-o", f"APT::FTPArchive::Release::Description={repo_cfg['description']}",
                    "release",
                    str(index_dir),
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            release_path.write_text(rel_txt, encoding="utf-8")
        else:
            release_path.write_text(build_release_pure_python(repo_cfg, index_dir), encoding="utf-8")

        shutil.copy2(packages_path, site_dir / "Packages")
        shutil.copy2(index_dir / "Packages.xz", site_dir / "Packages.xz")

        for app in manifest["apps"]:
            dep = make_sileo_depiction(app, metas.get(app["id"]), pages_url)
            (site_dir / "depictions" / f"{app['package_id']}.json").write_text(
                json.dumps(dep, indent=2) + "\n", encoding="utf-8"
            )

        (site_dir / "index.html").write_text(
            make_index_html(repo_cfg, manifest["apps"], metas, pages_url),
            encoding="utf-8",
        )
        icon_url = repo_cfg.get("icon_url", "").strip()
        if icon_url:
            download_file(icon_url, site_dir / "CydiaIcon.png", None)
        (site_dir / ".nojekyll").write_text("", encoding="utf-8")

        out_dir = args.output_dir.resolve()
        if out_dir.exists():
            shutil.rmtree(out_dir)
        shutil.copytree(site_dir, out_dir)

    print(f"[build-apt-repo] OK -> {out_dir} ({len(deb_files)} package(s) indexed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
