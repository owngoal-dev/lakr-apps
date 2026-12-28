#!/usr/bin/env bash
# Build an unsigned iOS Release .xcarchive for an app defined in apps.json.
# Designed to run inside either the macOS guest of xcodebuild-linux-action-arm64
# or natively on macOS for local validation.
set -euo pipefail

usage() {
  echo "usage: $0 --manifest <apps.json> --app-id <id> --source-dir <dir> --archive-path <path> [--derived-data <dir>] [--source-packages <dir>]" >&2
  exit 64
}

MANIFEST=""
APP_ID=""
SOURCE_DIR=""
ARCHIVE_PATH=""
DERIVED_DATA=""
SOURCE_PACKAGES=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --manifest) MANIFEST="$2"; shift 2 ;;
    --app-id) APP_ID="$2"; shift 2 ;;
    --source-dir) SOURCE_DIR="$2"; shift 2 ;;
    --archive-path) ARCHIVE_PATH="$2"; shift 2 ;;
    --derived-data) DERIVED_DATA="$2"; shift 2 ;;
    --source-packages) SOURCE_PACKAGES="$2"; shift 2 ;;
    *) usage ;;
  esac
done

[[ -n "$MANIFEST" && -n "$APP_ID" && -n "$SOURCE_DIR" && -n "$ARCHIVE_PATH" ]] || usage

eval "$(python3 - "$MANIFEST" "$APP_ID" <<'PY'
import json, shlex, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
for app in m["apps"]:
    if app["id"] == sys.argv[2]:
        print("WORKSPACE=" + shlex.quote(app.get("workspace", "")))
        print("PROJECT=" + shlex.quote(app.get("project", "")))
        print("SCHEME=" + shlex.quote(app["scheme"]))
        sys.exit(0)
raise SystemExit(f"error: app '{sys.argv[2]}' not found")
PY
)"

mkdir -p "$(dirname "$ARCHIVE_PATH")"
rm -rf "$ARCHIVE_PATH"

CMD=(
  xcodebuild
  -scheme "$SCHEME"
  -configuration Release
  -destination "generic/platform=iOS"
  -archivePath "$ARCHIVE_PATH"
  -skipMacroValidation
  -skipPackagePluginValidation
)

if [[ -n "$WORKSPACE" ]]; then
  CMD+=(-workspace "$SOURCE_DIR/$WORKSPACE")
elif [[ -n "$PROJECT" ]]; then
  CMD+=(-project "$SOURCE_DIR/$PROJECT")
else
  echo "error: app '$APP_ID' must specify workspace or project" >&2
  exit 64
fi

if [[ -n "$DERIVED_DATA" ]]; then
  mkdir -p "$DERIVED_DATA"
  CMD+=(-derivedDataPath "$DERIVED_DATA")
fi

if [[ -n "$SOURCE_PACKAGES" && -d "$SOURCE_PACKAGES" ]]; then
  CMD+=(-clonedSourcePackagesDirPath "$SOURCE_PACKAGES")
fi

CMD+=(
  archive
  CODE_SIGNING_ALLOWED=NO
  CODE_SIGNING_REQUIRED=NO
  CODE_SIGN_IDENTITY=""
  DEVELOPMENT_TEAM=""
  PROVISIONING_PROFILE_SPECIFIER=""
)

echo "[build-app] running: ${CMD[*]}"
"${CMD[@]}"

APP_DIR="$(find "$ARCHIVE_PATH/Products/Applications" -maxdepth 1 -name '*.app' -print -quit)"
if [[ -z "$APP_DIR" || ! -d "$APP_DIR" ]]; then
  echo "error: no .app bundle produced under $ARCHIVE_PATH/Products/Applications" >&2
  exit 65
fi
echo "[build-app] produced $APP_DIR"
