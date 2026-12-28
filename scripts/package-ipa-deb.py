#!/usr/bin/env python3
"""Package a signed sandboxed .app bundle into:
  - <pkg>_<version>.ipa (standard Payload/<App>.app archive)
  - <pkg>_<version>_iphoneos-arm64e.deb (roothide, /Applications/<App>.app)
  - <pkg>_<version>_iphoneos-arm64.deb  (rootless, /var/jb/Applications/<App>.app)
  - <pkg>.png (decoded PNG app icon for APT repo / depictions)
  - <app_id>.meta.json (complete build & release metadata)

Maintainer scripts are pure POSIX /bin/sh with strict safeguards:
  - postinst: stops running app, registers bundle + plug-ins + data/group containers
    via icli (fallback uicache), and repairs network policy when icli is available.
  - prerm: stops running app before files are replaced or removed; never deletes data.
  - postrm: ONLY on remove|purge (never on upgrade/abort/disappear), unregisters app
    and destroys ONLY owngoal.* app/plugin/exclusive-group containers via
    MobileContainerManager (through icli probe) so containermanagerd stays consistent.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import zipfile
import zlib
from datetime import datetime, timezone


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_manifest(manifest_path: pathlib.Path, app_id: str) -> tuple[dict, dict]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for app in manifest["apps"]:
        if app["id"] == app_id:
            return manifest["repository"], app
    raise SystemExit(f"error: app '{app_id}' not found in {manifest_path}")


def normalize_deb_version(marketing: str, build: str, upstream_sha: str, version_override: str | None) -> str:
    if version_override:
        ver = version_override
    else:
        base = re.sub(r"[^0-9A-Za-z.+~]", "", marketing or "0.0.0") or "0.0.0"
        if not base[0].isdigit():
            base = "0." + base
        build_clean = re.sub(r"[^0-9A-Za-z.]", "", build or "0") or "0"
        short_sha = re.sub(r"[^0-9a-f]", "", (upstream_sha or "").lower())[:7]
        if short_sha:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
            ver = f"{base}+{build_clean}.git{stamp}.{short_sha}"
        elif build_clean != "0":
            ver = f"{base}+{build_clean}"
        else:
            ver = base
    if not re.match(r"^[0-9][0-9A-Za-z.+:~-]*$", ver):
        raise SystemExit(f"error: invalid Debian version: {ver}")
    return ver


def decode_cgbi_png(data: bytes) -> bytes:
    """Convert Apple CgBI PNG (optimized by actool/pngcrush) into standard RGBA PNG."""
    sig = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(sig):
        return data
    pos = 8
    is_cgbi = False
    chunks: list[tuple[bytes, bytes]] = []
    width = height = 0
    color_type = 6
    idat_parts: list[bytes] = []

    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"CgBI":
            is_cgbi = True
            continue
        if ctype == b"IHDR" and len(cdata) >= 13:
            width, height, _bit_depth, color_type = struct.unpack(">IIBB", cdata[:10])
        if ctype == b"IDAT":
            idat_parts.append(cdata)
            continue
        chunks.append((ctype, cdata))

    if not is_cgbi:
        return data

    try:
        raw = zlib.decompress(b"".join(idat_parts), -15)
    except zlib.error:
        return data

    bpp = 4 if color_type == 6 else (3 if color_type == 2 else 0)
    if bpp == 0 or width <= 0 or height <= 0:
        return data

    stride = 1 + width * bpp
    if len(raw) != stride * height:
        return data

    fixed = bytearray(len(raw))
    for y in range(height):
        row_start = y * stride
        fixed[row_start] = raw[row_start]
        for x in range(width):
            p = row_start + 1 + x * bpp
            # Swap B and R channels (BGRA -> RGBA).
            fixed[p] = raw[p + 2]
            fixed[p + 1] = raw[p + 1]
            fixed[p + 2] = raw[p]
            if bpp == 4:
                fixed[p + 3] = raw[p + 3]

    new_idat = zlib.compress(bytes(fixed), 9)

    out = bytearray(sig)
    idat_written = False
    for ctype, cdata in chunks:
        if ctype == b"IEND" and not idat_written:
            out.extend(struct.pack(">I", len(new_idat)))
            out.extend(b"IDAT")
            out.extend(new_idat)
            out.extend(struct.pack(">I", zlib.crc32(b"IDAT" + new_idat) & 0xFFFFFFFF))
            idat_written = True
        out.extend(struct.pack(">I", len(cdata)))
        out.extend(ctype)
        out.extend(cdata)
        out.extend(struct.pack(">I", zlib.crc32(ctype + cdata) & 0xFFFFFFFF))
    return bytes(out)


def extract_app_icon(app_bundle: pathlib.Path, out_png: pathlib.Path) -> bool:
    info_path = app_bundle / "Info.plist"
    candidates: list[pathlib.Path] = []
    if info_path.is_file():
        with info_path.open("rb") as fh:
            info = plistlib.load(fh)
        icons = info.get("CFBundleIcons") or info.get("CFBundleIcons~ipad") or {}
        primary = icons.get("CFBundlePrimaryIcon") or {}
        files = primary.get("CFBundleIconFiles") or []
        icon_name = primary.get("CFBundleIconName")
        prefixes = list(files)
        if icon_name:
            prefixes.append(icon_name)
        for pref in prefixes:
            for match in app_bundle.glob(f"{pref}*.png"):
                if match.is_file():
                    candidates.append(match)
    if not candidates:
        candidates = [p for p in app_bundle.glob("AppIcon*.png") if p.is_file()]

    best_path = None
    best_area = -1
    for path in candidates:
        data = decode_cgbi_png(path.read_bytes())
        if len(data) > 24 and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
            w, h = struct.unpack(">II", data[16:24])
            if w * h > best_area:
                best_area = w * h
                best_path = (path, data)
    if best_path is None:
        return False
    out_png.parent.mkdir(parents=True, exist_ok=True)
    out_png.write_bytes(best_path[1])
    return True


def package_ipa(app_bundle: pathlib.Path, out_ipa: pathlib.Path) -> None:
    out_ipa.parent.mkdir(parents=True, exist_ok=True)
    tmp_ipa = out_ipa.with_suffix(".ipa.tmp")
    if tmp_ipa.exists():
        tmp_ipa.unlink()
    with zipfile.ZipFile(tmp_ipa, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        root_name = app_bundle.name
        for entry in sorted(app_bundle.rglob("*")):
            rel = entry.relative_to(app_bundle)
            arcname = f"Payload/{root_name}/{rel.as_posix()}"
            if entry.is_symlink():
                zi = zipfile.ZipInfo(arcname)
                zi.create_system = 3
                zi.external_attr = (0o120755 << 16)
                zf.writestr(zi, os.readlink(entry))
            elif entry.is_dir():
                zi = zipfile.ZipInfo(arcname + "/")
                zi.create_system = 3
                zi.external_attr = (0o040755 << 16)
                zf.writestr(zi, b"")
            else:
                zf.write(entry, arcname)
    tmp_ipa.replace(out_ipa)


def build_postinst(prefix: str, app_bundle_name: str, bundle_id: str, executable: str) -> str:
    app_path = f"{prefix}/Applications/{app_bundle_name}"
    if prefix:
        register_block = f"""\
        if icli="$(find_tool icli)"; then
            if ! "$icli" app register "$app_path" >/dev/null 2>&1; then
                "$icli" app refresh >/dev/null 2>&1 || true
            fi
            # Ensure Wi-Fi/cellular access is allowed on China-region devices.
            "$icli" app network repair "$bundle_id" >/dev/null 2>&1 || true
        elif uicache="$(find_tool uicache)"; then
            "$uicache" -p "$app_path" >/dev/null 2>&1 || true
        fi"""
    else:
        # On roothide, /bin/sh sees vroot (/Applications/...) while icli reads
        # kernel paths (.jbroot-.../Applications/...). `icli app refresh`
        # resolves the active jbroot directly and verifies LaunchServices
        # recorded the bundle, plug-ins, entitlements, and containers.
        register_block = """\
        if icli="$(find_tool icli)"; then
            if ! "$icli" app refresh >/dev/null 2>&1; then
                if uicache="$(find_tool uicache)"; then
                    "$uicache" -p "$app_path" >/dev/null 2>&1 || true
                fi
            fi
            # Ensure Wi-Fi/cellular access is allowed on China-region devices.
            "$icli" app network repair "$bundle_id" >/dev/null 2>&1 || true
        elif uicache="$(find_tool uicache)"; then
            "$uicache" -p "$app_path" >/dev/null 2>&1 || true
        fi"""

    return textwrap.dedent(
        f"""\
        #!/bin/sh
        # Installs and registers a sandboxed owngoal.* application bundle.
        # @PREFIX@ is empty for roothide and /var/jb for rootless.

        find_tool() {{
            for candidate in "{prefix}/usr/bin/$1" "{prefix}/bin/$1" "/usr/bin/$1" "/bin/$1"; do
                if [ -x "$candidate" ]; then
                    echo "$candidate"
                    return 0
                fi
            done
            return 1
        }}

        bundle_id="{bundle_id}"
        app_path="{app_path}"
        exec_name="{executable}"

        # Stop any running instance so upgrades launch the new binary cleanly.
        if icli="$(find_tool icli)"; then
            "$icli" app kill "$bundle_id" --force >/dev/null 2>&1 || true
        elif killall="$(find_tool killall)"; then
            "$killall" -9 "$exec_name" >/dev/null 2>&1 || true
        fi

        # Register the app bundle, plug-ins, entitlements, and sandboxed data/group containers.
{textwrap.indent(textwrap.dedent(register_block), "        ")}

        exit 0
        """
    )


def build_prerm(prefix: str, bundle_id: str, executable: str) -> str:
    return textwrap.dedent(
        f"""\
        #!/bin/sh
        # Stop the running app before dpkg replaces or removes its files.
        # Never delete user data in prerm (upgrades and aborted removals must keep data).

        find_tool() {{
            for candidate in "{prefix}/usr/bin/$1" "{prefix}/bin/$1" "/usr/bin/$1" "/bin/$1"; do
                if [ -x "$candidate" ]; then
                    echo "$candidate"
                    return 0
                fi
            done
            return 1
        }}

        bundle_id="{bundle_id}"
        exec_name="{executable}"

        case "${{1:-}}" in
            remove|deconfigure|upgrade)
                if icli="$(find_tool icli)"; then
                    "$icli" app kill "$bundle_id" --force >/dev/null 2>&1 || true
                elif killall="$(find_tool killall)"; then
                    "$killall" -9 "$exec_name" >/dev/null 2>&1 || true
                fi
                ;;
        esac

        exit 0
        """
    )


def build_postrm(
    prefix: str,
    app_bundle_name: str,
    bundle_id: str,
    plugin_ids: list[str],
    exclusive_app_groups: list[str],
) -> str:
    app_path = f"{prefix}/Applications/{app_bundle_name}"
    if not bundle_id.startswith("owngoal."):
        raise SystemExit(f"error: refusing to generate postrm for non-owngoal bundle_id: {bundle_id}")
    for pid in plugin_ids:
        if not pid.startswith(bundle_id + "."):
            raise SystemExit(f"error: refusing to generate postrm for invalid plugin_id: {pid}")
    for gid in exclusive_app_groups:
        if not gid.startswith("group.owngoal."):
            raise SystemExit(f"error: refusing to generate postrm for non-exclusive group: {gid}")

    # Build a small, self-contained JS snippet for `icli probe` that destroys
    # only the explicitly allowed owngoal.* containers via MobileContainerManager.
    destroy_targets = (
        [{"cls": "MCMAppDataContainer", "id": bundle_id, "prefix": "owngoal."}]
        + [{"cls": "MCMPluginKitPluginDataContainer", "id": pid, "prefix": "owngoal."} for pid in plugin_ids]
        + [{"cls": "MCMSharedDataContainer", "id": gid, "prefix": "group.owngoal."} for gid in exclusive_app_groups]
    )
    targets_json = json.dumps(destroy_targets, separators=(",", ":"))

    return textwrap.dedent(
        f"""\
        #!/bin/sh
        # Unregister the app and remove its sandboxed data containers on real uninstall.
        # Strict safeguards:
        #   1. Only runs on 'remove' or 'purge' (NEVER on 'upgrade', 'failed-upgrade',
        #      'abort-install', 'abort-upgrade', or 'disappear').
        #   2. Only destroys containers whose identifier strictly starts with 'owngoal.'
        #      or 'group.owngoal.', through containermanagerd (MobileContainerManager).

        case "${{1:-}}" in
            remove|purge) ;;
            *) exit 0 ;;
        esac

        bundle_id="{bundle_id}"
        app_path="{app_path}"

        case "$bundle_id" in
            owngoal.*) ;;
            *) exit 0 ;;
        esac

        find_tool() {{
            for candidate in "{prefix}/usr/bin/$1" "{prefix}/bin/$1" "/usr/bin/$1" "/bin/$1"; do
                if [ -x "$candidate" ]; then
                    echo "$candidate"
                    return 0
                fi
            done
            return 1
        }}

        if icli="$(find_tool icli)"; then
            if [ -n "{prefix}" ]; then
                "$icli" app unregister "$app_path" --force >/dev/null 2>&1 || "$icli" app refresh >/dev/null 2>&1 || true
            else
                "$icli" app refresh >/dev/null 2>&1 || true
            fi

            "$icli" probe - >/dev/null 2>&1 <<'EOF_PROBE' || true
        (function () {{
            var b = ObjC.use("NSBundle").bundleWithPath_("/System/Library/PrivateFrameworks/MobileContainerManager.framework");
            if (b) {{ b.load(); }}
            var targets = {targets_json};
            for (var i = 0; i < targets.length; i++) {{
                var t = targets[i];
                if (typeof t.id !== "string" || t.id.indexOf(t.prefix) !== 0) {{
                    continue;
                }}
                var cls = ObjC.use(t.cls);
                if (!cls) {{ continue; }}
                var c = cls.containerWithIdentifier_createIfNecessary_existed_error_(t.id, false, null, null);
                if (!c) {{ continue; }}
                c.destroyContainerWithCompletion_(null);
                for (var attempt = 0; attempt < 25; attempt++) {{
                    sleep(100);
                    if (!cls.containerWithIdentifier_createIfNecessary_existed_error_(t.id, false, null, null)) {{
                        break;
                    }}
                }}
            }}
        }})();
        EOF_PROBE
        elif uicache="$(find_tool uicache)"; then
            "$uicache" -u "$app_path" >/dev/null 2>&1 || true
        fi

        exit 0
        """
    )


def dir_size_kib(path: pathlib.Path) -> int:
    total = 0
    for entry in path.rglob("*"):
        if entry.is_file() and not entry.is_symlink():
            total += entry.stat().st_size
    return max(1, (total + 1023) // 1024)


def package_deb(
    app_bundle: pathlib.Path,
    repo_cfg: dict,
    app_cfg: dict,
    meta: dict,
    version: str,
    arch: str,
    pages_base_url: str,
    out_deb: pathlib.Path,
) -> None:
    if arch == "iphoneos-arm64e":
        prefix = ""
        flavor = "roothide"
    elif arch == "iphoneos-arm64":
        prefix = "/var/jb"
        flavor = "rootless"
    else:
        raise SystemExit(f"error: unsupported architecture: {arch}")

    with tempfile.TemporaryDirectory(prefix=f"lakr-deb-{arch}-") as tmpdir:
        stage = pathlib.Path(tmpdir) / "stage"
        debian_dir = stage / "DEBIAN"
        apps_dir = stage / (prefix.lstrip("/") + "/Applications" if prefix else "Applications")
        debian_dir.mkdir(parents=True, exist_ok=True)
        apps_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(stage, 0o755)
        os.chmod(debian_dir, 0o755)

        installed_app = apps_dir / app_bundle.name
        shutil.copytree(app_bundle, installed_app, symlinks=True)

        installed_size = dir_size_kib(installed_app)
        pkg_id = meta["package_id"]
        min_ios = meta.get("minimum_os_version") or app_cfg["min_ios"]
        base_url = pages_base_url.rstrip("/")

        control_lines = [
            f"Package: {pkg_id}",
            f"Name: {meta['name']}",
            f"Version: {version}",
            f"Architecture: {arch}",
            f"Maintainer: {repo_cfg['maintainer']}",
            f"Author: {app_cfg.get('author', repo_cfg['origin'])}",
            f"Section: {app_cfg.get('section', 'Applications')}",
            "Priority: optional",
            f"Depends: firmware (>= {min_ios}), com.icli.icli (>= 1.2.0)",
            f"Installed-Size: {installed_size}",
            f"Homepage: {app_cfg.get('homepage', '')}",
            f"Icon: {base_url}/icons/{pkg_id}.png",
            f"Depiction: {base_url}/",
            f"SileoDepiction: {base_url}/depictions/{pkg_id}.json",
            f"Description: {app_cfg.get('summary', meta['name'])} ({flavor})",
            f" {app_cfg.get('description', app_cfg.get('summary', meta['name']))}",
        ]
        (debian_dir / "control").write_text("\n".join(control_lines) + "\n", encoding="utf-8")

        postinst = build_postinst(prefix, app_bundle.name, meta["bundle_id"], meta["executable"])
        prerm = build_prerm(prefix, meta["bundle_id"], meta["executable"])
        postrm = build_postrm(
            prefix,
            app_bundle.name,
            meta["bundle_id"],
            [p["bundle_id"] for p in meta.get("plugins", [])],
            list(meta.get("exclusive_app_groups", [])),
        )

        for name, content in (("postinst", postinst), ("prerm", prerm), ("postrm", postrm)):
            script_path = debian_dir / name
            script_path.write_text(content, encoding="utf-8")
            os.chmod(script_path, 0o755)
            # Validate POSIX shell syntax before building the .deb.
            subprocess.run(["sh", "-n", str(script_path)], check=True)

        out_deb.parent.mkdir(parents=True, exist_ok=True)
        tmp_deb = out_deb.with_suffix(".deb.tmp")
        if tmp_deb.exists():
            tmp_deb.unlink()
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "-Zxz", "--build", str(stage), str(tmp_deb)],
            check=True,
        )
        tmp_deb.replace(out_deb)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=pathlib.Path)
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--signed-app", required=True, type=pathlib.Path)
    parser.add_argument("--sign-meta", required=True, type=pathlib.Path)
    parser.add_argument("--output-dir", required=True, type=pathlib.Path)
    parser.add_argument("--upstream-sha", default="")
    parser.add_argument("--upstream-ref", default="")
    parser.add_argument("--version", default="")
    parser.add_argument("--pages-url", default="")
    args = parser.parse_args()

    repo_cfg, app_cfg = load_manifest(args.manifest, args.app_id)
    meta = json.loads(args.sign_meta.read_text(encoding="utf-8"))
    app_bundle = args.signed_app.resolve()
    out_dir = args.output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    pages_url = args.pages_url or f"https://{repo_cfg['owner']}.github.io/{repo_cfg['name']}"
    version = normalize_deb_version(
        meta["marketing_version"],
        meta["build_version"],
        args.upstream_sha,
        args.version or None,
    )

    pkg_id = meta["package_id"]
    ipa_path = out_dir / f"{pkg_id}_{version}.ipa"
    package_ipa(app_bundle, ipa_path)

    icon_path = out_dir / f"{pkg_id}.png"
    has_icon = extract_app_icon(app_bundle, icon_path)

    debs = []
    for arch in repo_cfg.get("architectures", ["iphoneos-arm64e", "iphoneos-arm64"]):
        deb_path = out_dir / f"{pkg_id}_{version}_{arch}.deb"
        package_deb(app_bundle, repo_cfg, app_cfg, meta, version, arch, pages_url, deb_path)
        debs.append(
            {
                "architecture": arch,
                "filename": deb_path.name,
                "size": deb_path.stat().st_size,
                "sha256": sha256_file(deb_path),
            }
        )

    full_meta = {
        **meta,
        "version": version,
        "upstream": app_cfg["upstream"],
        "upstream_ref": args.upstream_ref,
        "upstream_sha": args.upstream_sha,
        "built_at": datetime.now(timezone.utc).isoformat(),
        "has_icon": has_icon,
        "icon_filename": icon_path.name if has_icon else None,
        "ipa": {
            "filename": ipa_path.name,
            "size": ipa_path.stat().st_size,
            "sha256": sha256_file(ipa_path),
        },
        "debs": debs,
    }
    meta_out = out_dir / f"{app_cfg['id']}.meta.json"
    meta_out.write_text(json.dumps(full_meta, indent=2) + "\n", encoding="utf-8")

    # Emit checksum file for all generated archives in this build.
    checksums = [f"{full_meta['ipa']['sha256']}  {full_meta['ipa']['filename']}"]
    for d in debs:
        checksums.append(f"{d['sha256']}  {d['filename']}")
    (out_dir / f"{app_cfg['id']}.sha256").write_text("\n".join(checksums) + "\n", encoding="utf-8")

    print(f"[package-ipa-deb] OK {pkg_id} {version}: ipa + {len(debs)} debs (icon={has_icon})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
