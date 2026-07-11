# Source Watermark Detector

A [Stash](https://github.com/stashapp/stash) plugin that OCR-scans your library for the
watermark/caption creators stamp on the **bottom-right corner** of their content
(`onlyfans.com/handle`, `ManyVids - name`, `@handle | OnlyFans`, ...) and turns it into a
proper Stash **Studio** — e.g. `OnlyFans (haileyrose)` — for every scene and image that has
no Studio set yet.

Everything runs inside your Stash environment: OCR is plain
[tesseract](https://github.com/tesseract-ocr/tesseract) driven by Python, video frames are
extracted with the same ffmpeg Stash already uses, and all reads/writes go through Stash's
GraphQL API. No external services, nothing leaves your machine.

## Install

Settings → Plugins → Available Plugins → **Add Source**:

```
https://raw.githubusercontent.com/NewLouwa/SourceWatermarkDetector/source/index.yml
```

then install **Source Watermark Detector** from the new source and reload plugins.

### Requirements

The plugin needs these available to Stash's Python (`python` on the PATH Stash uses):

- `tesseract` binary + English data
- Python packages: `pytesseract`, `Pillow`, `requests`

On the official Alpine-based Docker image:

```Dockerfile
FROM stashapp/stash:latest
RUN apk add --no-cache py3-requests py3-pillow py3-pip tesseract-ocr tesseract-ocr-data-eng \
    && ln -sf /usr/bin/python3 /usr/local/bin/python \
    && pip install --no-cache-dir --break-system-packages pytesseract
```

On a bare-metal install: install tesseract from your package manager and
`pip install pytesseract Pillow requests`.

ffmpeg/ffprobe are found on the PATH (Stash ships them in Docker); override the paths in
the plugin settings if yours live elsewhere.

## How it works

Two tasks (Settings → Tasks → Plugin Tasks), deliberately split so nothing is ever written
without review:

1. **Scan for source watermarks (dry-run)** — read-only pass over every scene and image
   that has **no Studio**. For images it OCRs the bottom-right corner (plus a full-width
   bottom strip as fallback), 3× upscaled, normal + inverted (light or dark watermarks).
   For scenes it extracts two frames (at 40% and 80% of the duration) and runs the same analysis.
   OCR text is fuzzy-matched against known sources (OnlyFans, ManyVids, Fansly,
   JustForFans, LoyalFans, Fanhouse, Patreon, Chaturbate — tolerant of OCR typos like
   `0nlyfans`/`Llyfans`), and a creator handle is extracted from `@handle`,
   `site.com/handle` or caption-separator patterns. Handles are consolidated across the
   run and against your existing Studios (`haileyroee`/`haiieyrose` → one `haileyrose`).

   Detections are recorded as a tag: `Detected Source: OnlyFans (haileyrose)`.
   Every scanned item also gets `Source Scan: Checked`, so re-running the task only
   processes new files — the scan is incremental and interrupt-safe for free.

2. **Apply detected sources** — for each `Detected Source: <Studio>` tag still present:
   finds or creates that Studio, assigns it to the tagged items (only those still without
   a Studio), then deletes the tag.

**Review between the two:** the pending detections are ordinary Stash tags. Filter your
library by a `Detected Source: ...` tag to eyeball what matched; delete a tag to reject
its detections; rename it (keeping the `Detected Source: ` prefix) to fix a misread
handle. Then run Apply.

## Settings

| Setting | Default | Effect |
|---|---|---|
| Match confidence threshold | 0.72 | Fuzzy-match ratio to accept an OCR'd word as a source keyword. Lower = more matches, more false positives. |
| Force rescan | off | Ignore `Source Scan: Checked` and re-OCR everything without a Studio. |
| Max items per scan run | 0 (unlimited) | Cap per Scan run — handy for a first trial batch. |
| ffmpeg / ffprobe path | PATH | Override binary locations. |

## Development

Plugin source lives on `main` (`source_watermark_detector.yml` + `.py`). The installable
package source (what Stash's Add Source consumes) lives on the `source` branch
(`index.yml` + zip), regenerated with:

```bash
./build_source.sh          # writes dist/index.yml + dist/source_watermark_detector.zip
```

then commit `dist/*` onto the `source` branch.
