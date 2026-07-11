# Source Watermark Detector

A [Stash](https://github.com/stashapp/stash) plugin that OCR-scans your library for the
watermark/caption creators stamp on the **bottom-right corner** of their content
(`onlyfans.com/examplecreator`, `ManyVids - somename`, `@somehandle | OnlyFans`, ...) and
turns it into a proper Stash **Studio** — e.g. `OnlyFans (examplecreator)` — for every
scene and image that has no Studio set yet.

When a creator handle is found behind the slash, the plugin also tries to resolve it to a
**Performer**: first against your own performers (name, aliases, social links like
`onlyfans.com/<handle>`, `instagram.com/<handle>`, `x.com/<handle>`), then via the
stash-box endpoints you already have configured in Stash (StashDB, ThePornDB) — matching
their performer names, aliases and site URLs. A resolved handle stages the performer for
assignment too.

Everything runs inside your Stash environment: OCR is plain
[tesseract](https://github.com/tesseract-ocr/tesseract) driven by Python, video frames are
extracted with the same ffmpeg Stash already uses, and all reads/writes go through Stash's
GraphQL API. The only network calls are to stash-boxes you configured yourself.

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

Performer resolution against StashDB/TPDB uses the stash-boxes configured under
Settings → Metadata Providers → Stash-box Endpoints, with their API keys. No stash-box
configured = the plugin simply matches against your local performers only.

## How it works

Two tasks (Settings → Tasks → Plugin Tasks), deliberately split so nothing is ever written
without review:

1. **Scan for source watermarks (dry-run)** — read-only pass over every scene and image
   that has **no Studio**. For images it OCRs the bottom-right corner (plus a full-width
   bottom strip as fallback), 3× upscaled, normal + inverted (light or dark watermarks).
   For scenes — and image *clips* (.mp4/.webm gallery items) — it extracts two frames (at
   40% and 80% of the duration) and runs the same analysis. OCR text is fuzzy-matched
   against known sources (OnlyFans, ManyVids, Fansly, JustForFans, LoyalFans, Fanhouse,
   Patreon, Chaturbate — tolerant of OCR typos like `0nlyfans`/`llyfans`), and a creator
   handle is extracted from `@handle`, `site.com/handle` or caption-separator patterns.
   Handles are consolidated across the run and against your existing Studios
   (`examplecreat0r`/`exampiecreator` → one `examplecreator`).

   Detections are recorded as tags:
   - `Detected Source: OnlyFans (examplecreator)` — the Studio to assign;
   - `Detected Performer: Example Creator` — when the handle resolved to a performer
     locally or on a stash-box.

   Every scanned item also gets `Source Scan: Checked`, so re-running the task only
   processes new files — the scan is incremental and interrupt-safe for free.

2. **Apply detected sources** — for each pending detection tag: finds or creates the
   Studio or Performer, assigns it to the tagged items, then deletes the tag. Studios are
   only set on items that still have none; performers are **added** (never replacing
   existing ones).

**Review between the two:** pending detections are ordinary Stash tags. Filter your
library by a `Detected Source: ...` / `Detected Performer: ...` tag to eyeball what
matched; delete a tag to reject its detections; rename it (keeping the prefix) to fix a
misread handle or name. Then run Apply.

## Settings

| Setting | Default | Effect |
|---|---|---|
| Match confidence threshold | 0.72 | Fuzzy-match ratio to accept an OCR'd word as a source keyword. Lower = more matches, more false positives. |
| Detect performers | on | Resolve creator handles to Performers (local performers + configured stash-boxes). |
| Performer match confidence | 0.85 | Fuzzy-match ratio for handle-to-performer matching. |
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

## License

MIT — see [LICENSE](LICENSE).
