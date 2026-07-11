#!/usr/bin/env python3
"""Source Watermark Detector — Stash plugin backend.

OCR-scans images and scene video frames for a bottom-right watermark/caption
(OnlyFans, ManyVids, Fansly, ...) and attributes the Studio for files Stash
has no Studio for. Runs entirely IN the Stash container: OCR is the Alpine
`tesseract-ocr` package via `pytesseract` (no Windows OCR, no host script —
this is the native-Stash-resource replacement for the old winocr helper).

Two-step, non-destructive by design:
    task_scan   Read-only OCR pass. Tags matches "Detected Source: <Studio>"
                and every scanned item "Source Scan: Checked" (so reruns skip
                already-scanned files). Never touches Studio.
    task_apply  For every "Detected Source: <Studio>" tag: find/create that
                Studio, assign it to the tagged scenes/images (only if they
                still have no Studio), then delete the tag.

Review happens natively in Stash: filter by a "Detected Source: ..." tag,
rename/delete the tag to correct or discard it, before running Apply.

--- Stash plugin contract (interface: raw) -------------------------------
Stash invokes `python source_watermark_detector.py` and writes a JSON
payload on stdin: {"args": {"action": "...", ...}, "server_connection": {...}}
We dispatch on args["action"] and print {"output": ..., "error": ...} to
stdout, always exiting 0 (errors surface through runPluginOperation's
GraphQL error channel, same contract as PartialDupChecker / MEGA Import).
"""

import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

VERSION = "0.1.0"
PLUGIN_ID = "source_watermark_detector"
LOG_PREFIX = "[srcwm]"
CHECKED_TAG = "Source Scan: Checked"
DETECTED_PREFIX = "Detected Source: "

_SERVER_CONNECTION = None


# --------------------------------------------------------------------------- #
# Result encoding + logging (same protocol as partialdup.py)
# --------------------------------------------------------------------------- #
def _log(msg):
    print(f"{LOG_PREFIX} {msg}", file=sys.stderr, flush=True)


def _plog(level, msg):
    try:
        sys.stderr.write("\x01%s\x02%s\n" % (level, msg))
        sys.stderr.flush()
    except Exception:
        pass


def _progress(frac):
    _plog("p", "%.4f" % max(0.0, min(1.0, float(frac))))


def _write(result, error):
    sys.stdout.write(json.dumps({"output": result, "error": error}))
    sys.stdout.flush()
    sys.exit(0)


class SwdError(Exception):
    """A handled, user-facing error (returned as {"error": ...})."""


# --------------------------------------------------------------------------- #
# GraphQL bridge to Stash (same pattern as partialdup.py / MEGA Import)
# --------------------------------------------------------------------------- #
def _gql(server_connection, query, variables=None):
    import requests

    sc = server_connection or {}
    scheme = (sc.get("Scheme") or "http").lower()
    port = sc.get("Port") or 9999
    url = f"{scheme}://localhost:{port}/graphql"
    cookies = {}
    sk = sc.get("SessionCookie") or {}
    if sk.get("Name"):
        cookies[sk["Name"]] = sk.get("Value", "")
    r = requests.post(url, json={"query": query, "variables": variables or {}},
                       cookies=cookies, timeout=120)
    return r.json()


def _gql_data(server_connection, query, variables=None):
    resp = _gql(server_connection, query, variables)
    if not isinstance(resp, dict):
        raise SwdError(f"GraphQL: unexpected response: {resp!r}")
    if resp.get("errors"):
        msgs = "; ".join(e.get("message", str(e)) for e in resp["errors"])
        raise SwdError(f"GraphQL error: {msgs}")
    return resp.get("data") or {}


# --------------------------------------------------------------------------- #
# Settings (Settings > Plugins page)
# --------------------------------------------------------------------------- #
DEFAULT_CONFIG = {
    "min_confidence": 0.72,     # fuzzy-match ratio to accept a source keyword
    "force_rescan": False,      # ignore the "Source Scan: Checked" tag
    "max_items_per_run": 0,     # 0 = unlimited; cap for a first trial run
    "ffmpeg_path": "",
    "ffprobe_path": "",
}
_NATIVE_KEYS = tuple(DEFAULT_CONFIG)


def _native_settings():
    if not _SERVER_CONNECTION:
        return {}
    try:
        data = _gql_data(_SERVER_CONNECTION, "query { configuration { plugins } }")
        raw = ((data.get("configuration") or {}).get("plugins") or {}).get(PLUGIN_ID) or {}
    except Exception:
        return {}
    out = {}
    for k in _NATIVE_KEYS:
        v = raw.get(k)
        if v is None or v == "":
            continue
        d = DEFAULT_CONFIG[k]
        try:
            if isinstance(d, bool):
                v = bool(v)
            elif isinstance(d, int):
                v = int(v)
            elif isinstance(d, float):
                v = float(v)
            else:
                v = str(v)
        except (TypeError, ValueError):
            continue
        out[k] = v
    return out


def _get_config():
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(_native_settings())
    return cfg


# --------------------------------------------------------------------------- #
# Known source registry (OCR-tolerant variants -> canonical name)
# --------------------------------------------------------------------------- #
KNOWN_SOURCES = {
    "OnlyFans": ["onlyfans", "0nlyfans", "onlyfams", "onlyfas", "llyfans",
                 "nlyfans", "yfans", "only fans", "fansonly"],
    "ManyVids": ["manyvids", "many vids", "mvids", "manyvid"],
    "Fansly": ["fansly", "fans1y", "fanslγ"],
    "JustForFans": ["justforfans", "just for fans", "jff"],
    "LoyalFans": ["loyalfans", "loyal fans"],
    "Fanhouse": ["fanhouse", "fan house"],
    "Patreon": ["patreon"],
    "Chaturbate": ["chaturbate"],
    "ManyVids Premium": ["manyvidspremium"],
}


def _match_source(text, min_confidence):
    """Best (source_name, confidence, matched_variant) in normalized OCR text, or None."""
    if not text:
        return None
    dense = re.sub(r"\s+", "", text)
    tokens = [t.strip(".,:;|•·-_") for t in text.split() if len(t.strip(".,:;|•·-_")) >= 4]
    best = None
    for name, variants in KNOWN_SOURCES.items():
        for variant in variants:
            v_dense = variant.replace(" ", "")
            if v_dense and v_dense in dense:
                return (name, 1.0, variant)
            for tok in tokens:
                ratio = difflib.SequenceMatcher(None, v_dense, tok).ratio()
                if ratio >= min_confidence and (best is None or ratio > best[1]):
                    best = (name, ratio, variant)
    return best


_HANDLE_RE = re.compile(r"@([a-z0-9_.]{3,30})")


def _extract_handle(text, matched_variant):
    """Best-effort handle/username near the matched source keyword."""
    m = _HANDLE_RE.search(text)
    if m:
        return m.group(1).strip("._")
    v = re.escape(matched_variant.replace(" ", ""))
    m = re.search(v + r"\.?(?:com)?[/\s]+([a-z0-9_.]{3,30})", text)
    if m:
        return m.group(1).strip("._")
    parts = re.split(r"[|\-•·]", text)
    dense_variant = matched_variant.replace(" ", "")
    for part in parts:
        p = re.sub(r"[^a-z0-9_.]", "", part.strip())
        if p and dense_variant not in p and 3 <= len(p) <= 30:
            return p.strip("._")
    return None


def _consolidate_handle(canonical, source_name, handle):
    """Reuse an existing handle spelling if this run/library already saw a close one."""
    if not handle:
        return None
    seen = canonical.setdefault(source_name, [])
    for existing in seen:
        if difflib.SequenceMatcher(None, existing, handle).ratio() >= 0.82:
            return existing
    seen.append(handle)
    return handle


# --------------------------------------------------------------------------- #
# OCR (tesseract via apk + pytesseract; no Windows OCR)
# --------------------------------------------------------------------------- #
def _tesseract_available():
    return shutil.which("tesseract") is not None


BR_W_FRAC, BR_H_FRAC = 0.42, 0.16   # bottom-right corner crop
BOTTOM_STRIP_H_FRAC = 0.10          # full-width bottom strip (fallback)
# Quoted: the whitelist includes space/hyphen, which pytesseract's shlex-style
# config parsing would otherwise split into a stray bare "-" argument.
_OCR_CFG = ('--psm 7 -c "tessedit_char_whitelist='
            'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789@._/:| -"')


def _regions(im):
    w, h = im.size
    out = []
    br = im.crop((max(0, int(w * (1 - BR_W_FRAC))), max(0, int(h * (1 - BR_H_FRAC))), w, h))
    if br.size[0] >= 20 and br.size[1] >= 8:
        out.append(br)
    strip = im.crop((0, max(0, int(h * (1 - BOTTOM_STRIP_H_FRAC))), w, h))
    if strip.size[0] >= 20 and strip.size[1] >= 8:
        out.append(strip)
    return out


def _ocr_region_text(region):
    from PIL import Image, ImageOps
    import pytesseract

    texts = []
    up = region.resize((region.width * 3, region.height * 3), Image.LANCZOS)
    gray = ImageOps.grayscale(up)
    gray = ImageOps.autocontrast(gray, cutoff=2)
    for variant in (gray, ImageOps.invert(gray)):
        try:
            t = pytesseract.image_to_string(variant, config=_OCR_CFG)
        except Exception:
            continue
        if t and t.strip():
            texts.append(t.lower())
    return texts


def _scan_image(path, cfg):
    from PIL import Image, ImageOps

    try:
        im = Image.open(path)
        im = ImageOps.exif_transpose(im).convert("RGB")
    except Exception as e:
        _plog("w", f"could not open image {path}: {e}")
        return None
    try:
        for region in _regions(im):
            for text in _ocr_region_text(region):
                m = _match_source(text, cfg["min_confidence"])
                if m:
                    name, conf, variant = m
                    handle = _extract_handle(text, variant)
                    return {"source": name, "confidence": conf, "handle": handle, "text": text.strip()}
    finally:
        im.close()
    return None


def _ffmpeg_paths(cfg):
    ffmpeg = cfg.get("ffmpeg_path") or shutil.which("ffmpeg")
    ffprobe = cfg.get("ffprobe_path") or shutil.which("ffprobe")
    return ffmpeg, ffprobe


def _probe_duration(ffprobe, path):
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return float(out.stdout.strip())
    except Exception:
        return None


def _extract_frame(ffmpeg, path, ts, out_path, timeout):
    try:
        r = subprocess.run(
            [ffmpeg, "-y", "-ss", str(max(0.0, ts)), "-i", path,
             "-frames:v", "1", "-q:v", "2", out_path],
            capture_output=True, timeout=timeout,
        )
        return r.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0
    except Exception:
        return False


def _scan_video(path, cfg):
    ffmpeg, ffprobe = _ffmpeg_paths(cfg)
    if not ffmpeg or not ffprobe:
        _plog("w", "ffmpeg/ffprobe not found; skipping video scan")
        return None
    duration = _probe_duration(ffprobe, path)
    fracs = (0.4, 0.8) if duration else None
    positions = [duration * f for f in fracs] if fracs else [3.0, 8.0]
    tmpdir = tempfile.mkdtemp(prefix="srcwm_")
    try:
        for i, ts in enumerate(positions):
            frame_path = os.path.join(tmpdir, f"frame{i}.jpg")
            if not _extract_frame(ffmpeg, path, ts, frame_path, timeout=60):
                continue
            det = _scan_image(frame_path, cfg)
            if det:
                return det
        return None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Stash object helpers
# --------------------------------------------------------------------------- #
def _find_or_create_tag(sc, name):
    data = _gql_data(sc,
        "query($n:String!){findTags(tag_filter:{name:{value:$n,modifier:EQUALS}}){tags{id}}}",
        {"n": name})
    tags = (data.get("findTags") or {}).get("tags") or []
    if tags:
        return tags[0]["id"]
    data = _gql_data(sc, "mutation($n:String!){tagCreate(input:{name:$n}){id}}", {"n": name})
    return (data.get("tagCreate") or {}).get("id")


def _find_or_create_studio(sc, name):
    data = _gql_data(sc,
        "query($n:String!){findStudios(studio_filter:{name:{value:$n,modifier:EQUALS}}){studios{id}}}",
        {"n": name})
    studios = (data.get("findStudios") or {}).get("studios") or []
    if studios:
        return studios[0]["id"]
    data = _gql_data(sc, "mutation($n:String!){studioCreate(input:{name:$n}){id}}", {"n": name})
    return (data.get("studioCreate") or {}).get("id")


def _bulk_tag(sc, kind, item_id, tag_ids, mode="ADD"):
    field = "bulkSceneUpdate" if kind == "scene" else "bulkImageUpdate"
    itype = "BulkSceneUpdateInput" if kind == "scene" else "BulkImageUpdateInput"
    _gql_data(sc,
        f"mutation($i:{itype}!){{{field}(input:$i){{id}}}}",
        {"i": {"ids": [str(item_id)], "tag_ids": {"mode": mode, "ids": [str(t) for t in tag_ids]}}})


def _enumerate_targets(sc, kind, checked_tag_id, force_rescan, limit):
    """Page findScenes/findImages: no Studio, (optionally) not yet Checked."""
    query_name = "findScenes" if kind == "scene" else "findImages"
    file_field = ("files { path }" if kind == "scene"
                  else "visual_files { ... on ImageFile { path } }")
    query = f"""
    query($page:Int!, $filter:{"SceneFilterType" if kind=="scene" else "ImageFilterType"}!) {{
      {query_name}(filter:{{per_page:200, page:$page, sort:"id", direction:ASC}}, {"scene_filter" if kind=="scene" else "image_filter"}:$filter) {{
        count
        {"scenes" if kind=="scene" else "images"} {{ id {file_field} }}
      }}
    }}
    """
    gql_filter = {"studios": {"value": [], "modifier": "IS_NULL"}}
    if not force_rescan:
        gql_filter["tags"] = {"value": [str(checked_tag_id)], "modifier": "EXCLUDES"}
    out = []
    page = 1
    while True:
        data = _gql_data(sc, query, {"page": page, "filter": gql_filter})
        block = (data or {}).get(query_name) or {}
        items = block.get("scenes" if kind == "scene" else "images") or []
        if not items:
            break
        for it in items:
            files = it.get("files") if kind == "scene" else it.get("visual_files")
            path = (files or [{}])[0].get("path")
            out.append({"id": it["id"], "path": path})
            if limit and len(out) >= limit:
                return out
        if len(items) < 200:
            break
        page += 1
    return out


def _load_canonical_handles(sc):
    """{'OnlyFans': ['haileyrose', ...], ...} parsed from existing detection/studio names."""
    canonical = {}
    data = _gql_data(sc,
        "query($p:String!){findTags(tag_filter:{name:{value:$p,modifier:MATCHES_REGEX}}){tags{name}}}",
        {"p": "^" + re.escape(DETECTED_PREFIX)})
    for t in (data.get("findTags") or {}).get("tags") or []:
        _register_canonical(canonical, t["name"][len(DETECTED_PREFIX):])
    data = _gql_data(sc, 'query{findStudios(filter:{per_page:-1}){studios{name}}}')
    for s in (data.get("findStudios") or {}).get("studios") or []:
        _register_canonical(canonical, s["name"])
    return canonical


def _register_canonical(canonical, studio_name):
    m = re.match(r"^(.*) \(([^)]+)\)$", studio_name)
    if m:
        canonical.setdefault(m.group(1), []).append(m.group(2))


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #
def action_task_scan(args):
    if not _SERVER_CONNECTION:
        raise SwdError("no server_connection (run inside Stash)")
    if not _tesseract_available():
        raise SwdError(
            "tesseract binary not found in the container. Rebuild the image with "
            "`apk add tesseract-ocr tesseract-ocr-data-eng` and `pip install pytesseract`."
        )
    sc = _SERVER_CONNECTION
    cfg = _get_config()
    _plog("i", "Scanning library for source watermarks (images + video frames)...")

    checked_tag_id = _find_or_create_tag(sc, CHECKED_TAG)
    canonical = _load_canonical_handles(sc)

    limit = cfg["max_items_per_run"] or None
    scenes = _enumerate_targets(sc, "scene", checked_tag_id, cfg["force_rescan"], limit)
    # Remaining image budget; 0 must mean "skip images", not "unlimited".
    img_limit = max(0, limit - len(scenes)) if limit else None
    images = ([] if img_limit == 0 else
              _enumerate_targets(sc, "image", checked_tag_id, cfg["force_rescan"], img_limit))
    total = len(scenes) + len(images)
    if total == 0:
        _plog("i", "Nothing to scan (no Studio-less, unchecked items).")
        return {"scanned": 0, "matches": 0}

    done, matches = 0, 0
    for kind, items in (("scene", scenes), ("image", images)):
        for it in items:
            done += 1
            path = it["path"]
            det = None
            if path and os.path.exists(path):
                det = _scan_video(path, cfg) if kind == "scene" else _scan_image(path, cfg)
            elif path:
                _plog("w", f"{kind} {it['id']}: file not found on disk: {path}")

            tag_ids = [checked_tag_id]
            if det:
                handle = _consolidate_handle(canonical, det["source"], det["handle"])
                studio_name = f'{det["source"]} ({handle})' if handle else det["source"]
                tag_ids.append(_find_or_create_tag(sc, DETECTED_PREFIX + studio_name))
                matches += 1
                _plog("i", f'{kind} {it["id"]}: {studio_name} (conf {det["confidence"]:.2f}) '
                           f'from "{det["text"][:60].strip()}"')
            try:
                _bulk_tag(sc, kind, it["id"], tag_ids, mode="ADD")
            except SwdError as e:
                _plog("w", f"{kind} {it['id']}: failed to tag: {e}")

            if done % 25 == 0 or done == total:
                _plog("i", f"{done}/{total} scanned, {matches} matches so far")
            _progress(done / total)

    return {"scanned": total, "matches": matches}


def action_task_apply(args):
    if not _SERVER_CONNECTION:
        raise SwdError("no server_connection (run inside Stash)")
    sc = _SERVER_CONNECTION
    _plog("i", "Applying detected sources still tagged 'Detected Source: ...'...")

    data = _gql_data(sc,
        "query($p:String!){findTags(tag_filter:{name:{value:$p,modifier:MATCHES_REGEX}}){tags{id name}}}",
        {"p": "^" + re.escape(DETECTED_PREFIX)})
    tags = (data.get("findTags") or {}).get("tags") or []
    if not tags:
        _plog("i", "No pending 'Detected Source: ...' tags — nothing to apply.")
        return {"studios": 0, "scenes": 0, "images": 0}

    studios_done, scenes_done, images_done = 0, 0, 0
    for i, tag in enumerate(tags):
        studio_name = tag["name"][len(DETECTED_PREFIX):]
        studio_id = _find_or_create_studio(sc, studio_name)
        studios_done += 1

        for kind, query_name, field, update_mut, itype in (
            ("scene", "findScenes", "scenes", "sceneUpdate", "SceneUpdateInput"),
            ("image", "findImages", "images", "imageUpdate", "ImageUpdateInput"),
        ):
            ftype = "SceneFilterType" if kind == "scene" else "ImageFilterType"
            fkey = "scene_filter" if kind == "scene" else "image_filter"
            q = (f'query($t:ID!){{{query_name}(filter:{{per_page:-1}}, {fkey}:'
                 f'{{tags:{{value:[$t],modifier:INCLUDES}}, studios:{{value:[],modifier:IS_NULL}}}}) '
                 f'{{{field} {{id}}}}}}')
            block = _gql_data(sc, q, {"t": str(tag["id"])}).get(query_name) or {}
            items = block.get(field) or []
            for it in items:
                _gql_data(sc,
                    f"mutation($i:{itype}!){{{update_mut}(input:$i){{id}}}}",
                    {"i": {"id": it["id"], "studio_id": studio_id}})
                if kind == "scene":
                    scenes_done += 1
                else:
                    images_done += 1

        _gql_data(sc, "mutation($i:ID!){tagDestroy(input:{id:$i})}", {"i": tag["id"]})
        _plog("i", f'applied "{studio_name}" ({scenes_done + images_done} items so far)')
        _progress((i + 1) / len(tags))

    return {"studios": studios_done, "scenes": scenes_done, "images": images_done}


ACTIONS = {
    "task_scan": action_task_scan,
    "task_apply": action_task_apply,
}


def main():
    try:
        raw = sys.stdin.buffer.read().decode("utf-8")
    except Exception:
        raw = sys.stdin.read()
    if not raw.strip():
        _write(None, "empty stdin")
        return
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        _write(None, f"invalid JSON: {e}")
        return

    args = payload.get("args") if isinstance(payload, dict) and "args" in payload else payload
    if not isinstance(args, dict):
        _write(None, "args must be an object")
        return

    global _SERVER_CONNECTION
    if isinstance(payload, dict) and isinstance(payload.get("server_connection"), dict):
        _SERVER_CONNECTION = payload["server_connection"]

    action = args.get("action")
    if not action:
        _write(None, "missing 'action'")
        return
    handler = ACTIONS.get(action)
    if not handler:
        _write(None, f"unknown action '{action}'. valid: {sorted(ACTIONS)}")
        return

    try:
        result = handler(args)
        _write(result, None)
    except SwdError as e:
        _write(None, str(e))
    except Exception as e:
        _write(None, f"unhandled error: {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
