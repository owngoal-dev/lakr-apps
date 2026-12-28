#!/usr/bin/env python3
"""Prepare an upstream app checkout before xcodebuild runs.

Runs any configured prebuild command (e.g. BuildInfo generation) and applies
isolated App Group identifier rewrites in the temporary checkout so compiled
code, Info.plist, and entitlements reference the exact same isolated group.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys

TEXT_EXTENSIONS = {
    ".swift",
    ".m",
    ".mm",
    ".h",
    ".c",
    ".plist",
    ".entitlements",
    ".xcconfig",
    ".pbxproj",
}

SKIP_DIRS = {
    ".git",
    ".build",
    "DerivedData",
    "node_modules",
    "Pods",
}


def load_app(manifest_path: pathlib.Path, app_id: str) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for app in manifest["apps"]:
        if app["id"] == app_id:
            return app
    raise SystemExit(f"error: app '{app_id}' not found in {manifest_path}")


def rewrite_app_groups(source_dir: pathlib.Path, rewrites: dict[str, str]) -> int:
    if not rewrites:
        return 0
    touched = 0
    for path in source_dir.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file() or path.suffix not in TEXT_EXTENSIONS:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        updated = text
        for old, new in rewrites.items():
            if old in updated:
                updated = updated.replace(old, new)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
            touched += 1
            print(f"[patch-project] rewrote app group in {path.relative_to(source_dir)}")
    return touched


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=pathlib.Path)
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--source-dir", required=True, type=pathlib.Path)
    args = parser.parse_args()

    app = load_app(args.manifest, args.app_id)
    source_dir = args.source_dir.resolve()
    if not source_dir.is_dir():
        raise SystemExit(f"error: source directory not found: {source_dir}")

    prebuild_cmd = app.get("prebuild_cmd", "").strip()
    if prebuild_cmd:
        print(f"[patch-project] running prebuild_cmd: {prebuild_cmd}")
        subprocess.run(["bash", "-euo", "pipefail", "-c", prebuild_cmd], cwd=source_dir, check=True)

    rewrites = app.get("entitlements", {}).get("app_group_rewrite", {}) or {}
    count = rewrite_app_groups(source_dir, rewrites)
    print(f"[patch-project] done for {app['id']} (rewrote {count} file(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
