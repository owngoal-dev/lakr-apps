#!/usr/bin/env bash
# End-to-end local build + rewrite/sign + IPA/DEB packaging for one app.
set -euo pipefail

if [[ $# -lt 3 ]]; then
  echo "usage: $0 <app-id> <source-dir> <work-dir>" >&2
  exit 64
fi

APP_ID="$1"
SOURCE_DIR="$(cd "$2" && pwd -P)"
WORK_DIR="$3"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
MANIFEST="$REPO_ROOT/apps.json"

mkdir -p "$WORK_DIR/archives" "$WORK_DIR/signed" "$WORK_DIR/dist/$APP_ID"

UPSTREAM_SHA="$(git -C "$SOURCE_DIR" rev-parse HEAD 2>/dev/null || echo "")"
UPSTREAM_REF="$(git -C "$SOURCE_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "local")"

echo "=== [$APP_ID] 1/4 pre-build patch ==="
python3 "$REPO_ROOT/scripts/patch-project.py" \
  --manifest "$MANIFEST" \
  --app-id "$APP_ID" \
  --source-dir "$SOURCE_DIR"

echo "=== [$APP_ID] 2/4 xcodebuild archive ==="
ARCHIVE_PATH="$WORK_DIR/archives/${APP_ID}.xcarchive"
DERIVED_DATA="/private/tmp/lakr-apps-${APP_ID}-deriveddata"
bash "$REPO_ROOT/scripts/build-app.sh" \
  --manifest "$MANIFEST" \
  --app-id "$APP_ID" \
  --source-dir "$SOURCE_DIR" \
  --archive-path "$ARCHIVE_PATH" \
  --derived-data "$DERIVED_DATA"

APP_BUNDLE="$(find "$ARCHIVE_PATH/Products/Applications" -maxdepth 1 -name '*.app' -print -quit)"
[[ -d "$APP_BUNDLE" ]] || { echo "error: missing .app in archive" >&2; exit 65; }

echo "=== [$APP_ID] 3/4 rewrite bundle id, sanitize entitlements & ldid sign ==="
SIGNED_APP="$WORK_DIR/signed/${APP_ID}/$(basename "$APP_BUNDLE")"
SIGN_META="$WORK_DIR/signed/${APP_ID}.sign-meta.json"
python3 "$REPO_ROOT/scripts/rewrite-and-sign.py" \
  --manifest "$MANIFEST" \
  --app-id "$APP_ID" \
  --source-dir "$SOURCE_DIR" \
  --input-app "$APP_BUNDLE" \
  --output-app "$SIGNED_APP" \
  --metadata-out "$SIGN_META"

echo "=== [$APP_ID] 4/4 package sandboxed IPA + roothide/rootless DEBs ==="
python3 "$REPO_ROOT/scripts/package-ipa-deb.py" \
  --manifest "$MANIFEST" \
  --app-id "$APP_ID" \
  --signed-app "$SIGNED_APP" \
  --sign-meta "$SIGN_META" \
  --output-dir "$WORK_DIR/dist/$APP_ID" \
  --upstream-sha "$UPSTREAM_SHA" \
  --upstream-ref "$UPSTREAM_REF"

ls -lh "$WORK_DIR/dist/$APP_ID"
