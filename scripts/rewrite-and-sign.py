#!/usr/bin/env python3
"""Rewrite bundle identifiers with the configured prefix, sanitize and merge
sandboxed entitlements, bottom-up ad-hoc sign with ldid, and verify embedded
entitlements via ldid -e.

Runs identically on ARM64 Linux (CI host) and macOS (local validation).
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import tempfile

FORBIDDEN_SANDBOX_ESCAPE_KEYS = {
    "com.apple.private.security.no-sandbox",
    "com.apple.private.security.no-container",
    "platform-application",
}

MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
}


def is_macho(path: pathlib.Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        with path.open("rb") as fh:
            return fh.read(4) in MACHO_MAGICS
    except OSError:
        return False


def load_manifest(manifest_path: pathlib.Path, app_id: str) -> tuple[dict, dict, dict]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for app in manifest["apps"]:
        if app["id"] == app_id:
            return manifest["repository"], manifest.get("defaults", {}), app
    raise SystemExit(f"error: app '{app_id}' not found in {manifest_path}")


def read_plist(path: pathlib.Path) -> dict:
    with path.open("rb") as fh:
        data = plistlib.load(fh)
    if not isinstance(data, dict):
        raise SystemExit(f"error: plist root is not a dict: {path}")
    return data


def write_plist(path: pathlib.Path, data: dict, binary: bool = False) -> None:
    fmt = plistlib.FMT_BINARY if binary else plistlib.FMT_XML
    with path.open("wb") as fh:
        plistlib.dump(data, fh, fmt=fmt, sort_keys=True)


def replace_strings_recursive(obj, replacements: dict[str, str]):
    if not replacements:
        return obj
    if isinstance(obj, str):
        for old, new in replacements.items():
            obj = obj.replace(old, new)
        return obj
    if isinstance(obj, list):
        return [replace_strings_recursive(v, replacements) for v in obj]
    if isinstance(obj, dict):
        return {k: replace_strings_recursive(v, replacements) for k, v in obj.items()}
    return obj


def assert_no_unresolved_vars(obj, context: str) -> None:
    if isinstance(obj, str):
        if "$(" in obj or "${" in obj:
            raise SystemExit(f"error: unresolved build variable in {context}: {obj}")
    elif isinstance(obj, list):
        for item in obj:
            assert_no_unresolved_vars(item, context)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            assert_no_unresolved_vars(key, context)
            assert_no_unresolved_vars(value, context)


def build_entitlements(
    source_plist_path: pathlib.Path | None,
    bundle_id: str,
    main_bundle_id: str,
    strip_keys: set[str],
    strip_prefixes: list[str],
    app_group_rewrite: dict[str, str],
) -> dict:
    entitlements: dict = {}
    if source_plist_path is not None and source_plist_path.is_file():
        entitlements = read_plist(source_plist_path)

    cleaned: dict = {}
    for key, value in entitlements.items():
        if key in strip_keys or key in FORBIDDEN_SANDBOX_ESCAPE_KEYS:
            continue
        if any(key.startswith(prefix) for prefix in strip_prefixes):
            continue
        cleaned[key] = replace_strings_recursive(value, app_group_rewrite)

    # Guarantee sandboxed identity, dedicated container, and working Keychain.
    cleaned["application-identifier"] = bundle_id
    cleaned["com.apple.private.security.container-required"] = True

    keychain_groups = list(cleaned.get("keychain-access-groups", []))
    keychain_groups = [g for g in keychain_groups if not ("$(" in str(g) or "${" in str(g))]
    if main_bundle_id not in keychain_groups:
        keychain_groups.insert(0, main_bundle_id)
    cleaned["keychain-access-groups"] = keychain_groups

    assert_no_unresolved_vars(cleaned, f"entitlements({bundle_id})")
    return cleaned


def run_ldid_sign(binary: pathlib.Path, entitlements_path: pathlib.Path | None = None, identifier: str | None = None) -> None:
    cmd = ["ldid"]
    if entitlements_path is not None:
        cmd.append(f"-S{entitlements_path}")
    else:
        cmd.append("-S")
    if identifier:
        cmd.append(f"-I{identifier}")
    cmd.extend(["-Cadhoc", str(binary)])
    subprocess.run(cmd, check=True)


def dump_ldid_entitlements(binary: pathlib.Path) -> dict:
    res = subprocess.run(["ldid", "-e", str(binary)], check=True, capture_output=True)
    if not res.stdout.strip():
        return {}
    return plistlib.loads(res.stdout)


def verify_signed_entitlements(binary: pathlib.Path, expected_id: str, required_keys: list[str]) -> dict:
    embedded = dump_ldid_entitlements(binary)
    if embedded.get("application-identifier") != expected_id:
        raise SystemExit(
            f"error: {binary} application-identifier mismatch: got {embedded.get('application-identifier')!r}, expected {expected_id!r}"
        )
    if embedded.get("com.apple.private.security.container-required") is not True:
        raise SystemExit(f"error: {binary} missing com.apple.private.security.container-required=true")
    for forbidden in FORBIDDEN_SANDBOX_ESCAPE_KEYS:
        if forbidden in embedded:
            raise SystemExit(f"error: {binary} unexpectedly carries forbidden entitlement: {forbidden}")
    if not embedded.get("keychain-access-groups"):
        raise SystemExit(f"error: {binary} missing keychain-access-groups")
    for req in required_keys:
        if req not in embedded or embedded[req] in (None, "", []):
            raise SystemExit(f"error: {binary} missing required entitlement: {req}")
    assert_no_unresolved_vars(embedded, f"signed({binary.name})")
    return embedded


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=pathlib.Path)
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--source-dir", required=True, type=pathlib.Path)
    parser.add_argument("--input-app", required=True, type=pathlib.Path)
    parser.add_argument("--output-app", required=True, type=pathlib.Path)
    parser.add_argument("--metadata-out", type=pathlib.Path)
    args = parser.parse_args()

    repo_cfg, defaults, app_cfg = load_manifest(args.manifest, args.app_id)
    prefix = repo_cfg.get("bundle_id_prefix", "owngoal.")
    if not prefix.endswith("."):
        raise SystemExit(f"error: bundle_id_prefix must end with '.': {prefix}")

    input_app = args.input_app.resolve()
    output_app = args.output_app.resolve()
    source_dir = args.source_dir.resolve()
    if not (input_app / "Info.plist").is_file():
        raise SystemExit(f"error: invalid .app bundle: {input_app}")

    if output_app.exists():
        shutil.rmtree(output_app)
    output_app.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(input_app, output_app, symlinks=True)

    # Strip old signatures, provisioning profiles, and optional AppClips.
    for stale in output_app.rglob("_CodeSignature"):
        if stale.is_dir():
            shutil.rmtree(stale)
    for prof in output_app.rglob("embedded.mobileprovision"):
        if prof.is_file() or prof.is_symlink():
            prof.unlink()

    strip_app_clips = app_cfg.get("strip_app_clips", defaults.get("strip_app_clips", True))
    app_clips_dir = output_app / "AppClips"
    if strip_app_clips and app_clips_dir.exists():
        print(f"[rewrite-and-sign] removing AppClips bundle: {app_clips_dir.name}")
        shutil.rmtree(app_clips_dir)

    ent_defaults = defaults.get("entitlements", {})
    ent_cfg = app_cfg.get("entitlements", {})
    strip_keys = set(ent_defaults.get("strip_keys", [])) | set(ent_cfg.get("strip_keys", []))
    strip_prefixes = list(ent_defaults.get("strip_prefixes", [])) + list(ent_cfg.get("strip_prefixes", []))
    app_group_rewrite = dict(ent_cfg.get("app_group_rewrite", {}))

    # Rewrite main app Info.plist
    app_info_path = output_app / "Info.plist"
    app_info = read_plist(app_info_path)
    orig_bundle_id = app_info.get("CFBundleIdentifier")
    if not orig_bundle_id:
        raise SystemExit(f"error: missing CFBundleIdentifier in {app_info_path}")
    new_bundle_id = orig_bundle_id if orig_bundle_id.startswith(prefix) else f"{prefix}{orig_bundle_id}"
    expected_pkg_id = app_cfg["package_id"].lower()
    if new_bundle_id.lower() != expected_pkg_id:
        raise SystemExit(
            f"error: computed bundle id '{new_bundle_id}' does not match manifest package_id '{expected_pkg_id}'"
        )

    app_info = replace_strings_recursive(app_info, app_group_rewrite)
    app_info["CFBundleIdentifier"] = new_bundle_id
    write_plist(app_info_path, app_info, binary=True)

    app_executable_name = app_info.get("CFBundleExecutable")
    app_executable = output_app / str(app_executable_name)
    if not app_executable.is_file():
        raise SystemExit(f"error: main executable missing: {app_executable}")

    # Discover and rewrite both PlugIns/*.appex and ExtensionKit Extensions/*.appex
    plugin_records = []
    for ext_dir_name in ("PlugIns", "Extensions"):
        ext_dir = output_app / ext_dir_name
        if not ext_dir.is_dir():
            continue
        for appex in sorted(ext_dir.glob("*.appex")):
            pinfo_path = appex / "Info.plist"
            if not pinfo_path.is_file():
                continue
            pinfo = read_plist(pinfo_path)
            orig_pid = pinfo.get("CFBundleIdentifier", "")
            if not orig_pid:
                raise SystemExit(f"error: extension missing CFBundleIdentifier: {appex}")
            if orig_pid.startswith(orig_bundle_id + "."):
                new_pid = new_bundle_id + orig_pid[len(orig_bundle_id):]
            elif orig_pid.startswith(prefix):
                new_pid = orig_pid
            else:
                new_pid = f"{prefix}{orig_pid}"
            if not new_pid.startswith(new_bundle_id + "."):
                raise SystemExit(f"error: extension id '{new_pid}' does not extend app id '{new_bundle_id}'")

            pinfo = replace_strings_recursive(pinfo, app_group_rewrite)
            pinfo["CFBundleIdentifier"] = new_pid
            write_plist(pinfo_path, pinfo, binary=True)

            pexec_name = pinfo.get("CFBundleExecutable")
            pexec = appex / str(pexec_name)
            if not pexec.is_file():
                raise SystemExit(f"error: extension executable missing: {pexec}")

            plugin_ent_rel = (ent_cfg.get("plugins") or {}).get(appex.name)
            plugin_ent_src = (source_dir / plugin_ent_rel) if plugin_ent_rel else None
            plugin_records.append(
                {
                    "name": appex.name,
                    "location": ext_dir_name,
                    "bundle_id": new_pid,
                    "executable": pexec,
                    "entitlements_src": plugin_ent_src,
                }
            )

    # Bottom-up signing inside a temp dir for generated entitlement plists.
    with tempfile.TemporaryDirectory(prefix="lakr-sign-") as tmpdir:
        tmp = pathlib.Path(tmpdir)

        # 1. Sign all embedded frameworks and dylibs (excluding main app and plugin main executables).
        special_execs = {app_executable.resolve()} | {p["executable"].resolve() for p in plugin_records}
        nested_machos: list[pathlib.Path] = []
        for candidate in sorted(output_app.rglob("*")):
            if candidate.resolve() in special_execs:
                continue
            if is_macho(candidate):
                nested_machos.append(candidate)

        for macho in nested_machos:
            os.chmod(macho, 0o755)
            run_ldid_sign(macho)

        # 2. Sign every PlugIn executable with its sanitized sandboxed entitlements.
        signed_plugins_meta = []
        for plugin in plugin_records:
            p_ent = build_entitlements(
                plugin["entitlements_src"],
                bundle_id=plugin["bundle_id"],
                main_bundle_id=new_bundle_id,
                strip_keys=strip_keys,
                strip_prefixes=strip_prefixes,
                app_group_rewrite=app_group_rewrite,
            )
            p_ent_file = tmp / f"{plugin['name']}.entitlements"
            write_plist(p_ent_file, p_ent, binary=False)
            os.chmod(plugin["executable"], 0o755)
            run_ldid_sign(plugin["executable"], p_ent_file, identifier=plugin["bundle_id"])
            verified_p_ent = verify_signed_entitlements(plugin["executable"], plugin["bundle_id"], [])
            signed_plugins_meta.append(
                {
                    "name": plugin["name"],
                    "bundle_id": plugin["bundle_id"],
                    "entitlements_keys": sorted(verified_p_ent.keys()),
                }
            )

        # 3. Sign main app executable with its sanitized sandboxed entitlements.
        app_ent_rel = ent_cfg.get("app")
        app_ent_src = (source_dir / app_ent_rel) if app_ent_rel else None
        app_ent = build_entitlements(
            app_ent_src,
            bundle_id=new_bundle_id,
            main_bundle_id=new_bundle_id,
            strip_keys=strip_keys,
            strip_prefixes=strip_prefixes,
            app_group_rewrite=app_group_rewrite,
        )
        app_ent_file = tmp / "app.entitlements"
        write_plist(app_ent_file, app_ent, binary=False)
        os.chmod(app_executable, 0o755)
        run_ldid_sign(app_executable, app_ent_file, identifier=new_bundle_id)
        verified_app_ent = verify_signed_entitlements(
            app_executable,
            new_bundle_id,
            list(ent_cfg.get("required_keys", [])),
        )

    exclusive_app_groups = sorted(
        g
        for g in verified_app_ent.get("com.apple.security.application-groups", [])
        if isinstance(g, str) and g.startswith(f"group.{prefix}")
    )

    meta = {
        "app_id": app_cfg["id"],
        "name": app_info.get("CFBundleDisplayName") or app_info.get("CFBundleName") or app_cfg["name"],
        "app_bundle_name": output_app.name,
        "executable": str(app_executable_name),
        "original_bundle_id": orig_bundle_id,
        "bundle_id": new_bundle_id,
        "package_id": expected_pkg_id,
        "marketing_version": str(app_info.get("CFBundleShortVersionString", "0.0.0")),
        "build_version": str(app_info.get("CFBundleVersion", "0")),
        "minimum_os_version": str(app_info.get("MinimumOSVersion", app_cfg["min_ios"])),
        "plugins": signed_plugins_meta,
        "exclusive_app_groups": exclusive_app_groups,
        "entitlements_keys": sorted(verified_app_ent.keys()),
    }

    if args.metadata_out:
        args.metadata_out.parent.mkdir(parents=True, exist_ok=True)
        args.metadata_out.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    print(
        f"[rewrite-and-sign] OK {meta['name']} -> {meta['bundle_id']} "
        f"(v{meta['marketing_version']} build {meta['build_version']}, "
        f"{len(signed_plugins_meta)} plugins, {len(nested_machos)} nested binaries)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
