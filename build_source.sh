#!/usr/bin/env bash
# Build a Stash plugin SOURCE so this plugin installs/updates like the community
# plugins: Settings > Plugins > Available Plugins > Add Source > <URL>/index.yml.
#
# Output: dist/index.yml + dist/source_watermark_detector.zip  (host dist/ at any
# URL Stash can reach — this repo publishes it on the `source` branch).
#
# Uses python for zip + sha256 so the same script runs on Linux and Git Bash on
# Windows (no `zip`/`sha256sum` binaries required).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

VERSION="$(grep -m1 '^version:' source_watermark_detector.yml | awk '{print $2}' | tr -d '"')"
DATE="$(date '+%Y-%m-%d %H:%M:%S')"
STAMP="$(date '+%Y%m%d-%H%M%S')"

rm -rf dist
mkdir -p dist

# NOTE: never ship a `manifest` file in the zip — Stash's package manager writes
# its own manifest into the install dir to track the package; shipping one breaks
# the install. Files go at the archive ROOT (Stash extracts into plugins/<id>/).
FILES="source_watermark_detector.yml source_watermark_detector.py source_watermark_detector.js source_watermark_detector.css README.md LICENSE"

# Probe for a WORKING python: on Windows a `python3` PATH entry may be the fake
# Microsoft Store alias that exists but cannot run anything.
PYBIN=""
for c in python3 python; do
    if "$c" -c 'import sys' >/dev/null 2>&1; then PYBIN="$c"; break; fi
done
[ -n "$PYBIN" ] || { echo "error: no working python found" >&2; exit 1; }
"$PYBIN" - "$FILES" <<'PY'
import hashlib, sys, zipfile
files = sys.argv[1].split()
with zipfile.ZipFile("dist/source_watermark_detector.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in files:
        z.write(f)
sha = hashlib.sha256(open("dist/source_watermark_detector.zip", "rb").read()).hexdigest()
open("dist/.sha", "w").write(sha)
PY
SHA="$(cat dist/.sha)"; rm -f dist/.sha

cat > dist/index.yml <<YML
- id: source_watermark_detector
  name: Source Watermark Detector
  metadata:
    description: OCR-scans images and scene video frames for a bottom-right watermark/caption (OnlyFans, ManyVids, Fansly, ...) and attributes the Studio - and the Performer when the creator handle resolves via your performers or a configured stash-box (StashDB, TPDB). Two-step - Scan tags candidates for review, Apply assigns them.
  version: "${VERSION}-${STAMP}"
  date: "${DATE}"
  path: source_watermark_detector.zip
  sha256: ${SHA}
  requires: []
YML

echo "Built dist/ : version ${VERSION}-${STAMP}, sha ${SHA:0:12}..."
echo "Publish: git checkout source && cp dist/* . && commit && push"
echo "Stash source URL: https://raw.githubusercontent.com/NewLouwa/SourceWatermarkDetector/source/index.yml"
