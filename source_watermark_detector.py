#!/usr/bin/env python3
"""Source Watermark Detector — Stash plugin backend.

OCR-scans images and scene video frames for a bottom-right watermark/caption
(OnlyFans, ManyVids, Fansly, ...) and attributes the Studio — and, when the
handle behind the slash can be resolved, the Performer — for files Stash has
no Studio for. Runs entirely inside the Stash environment: OCR is tesseract
driven by pytesseract, video frames come from the ffmpeg Stash already ships,
and all reads/writes go through Stash's GraphQL API. No external services
except the stash-box endpoints you have already configured in Stash.

Two-step, non-destructive by design:
    task_scan   Read-only OCR pass. Tags matches "Detected Source: <Studio>"
                (and "Detected Performer: <Name>" when the handle resolves
                against your local performers or a configured stash-box) and
                every scanned item "Source Scan: Checked" (so reruns skip
                already-scanned files). Never touches Studio or Performer.
    task_apply  For every pending detection tag: find/create the Studio or
                Performer, assign it to the tagged items, delete the tag.

Review happens natively in Stash: filter by a detection tag, rename/delete
the tag to correct or discard it, before running Apply.

--- Stash plugin contract (interface: raw) -------------------------------
Stash invokes `python source_watermark_detector.py` and writes a JSON
payload on stdin: {"args": {"action": "...", ...}, "server_connection": {...}}
We dispatch on args["action"] and print {"output": ..., "error": ...} to
stdout, always exiting 0 (errors surface through runPluginOperation's
GraphQL error channel).
"""

import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

VERSION = "0.3.1"
PLUGIN_ID = "source_watermark_detector"
LOG_PREFIX = "[srcwm]"
CHECKED_TAG = "Source Scan: Checked"
DETECTED_PREFIX = "Detected Source: "
DETECTED_PERF_PREFIX = "Detected Performer: "
USER_AGENT = f"stash-plugin-{PLUGIN_ID}/{VERSION}"

_SERVER_CONNECTION = None


# --------------------------------------------------------------------------- #
# Result encoding + logging
# --------------------------------------------------------------------------- #
def _log(msg):
    print(f"{LOG_PREFIX} {msg}", file=sys.stderr, flush=True)


def _plog(level, msg):
    """Stash plugin-log protocol on stderr: SOH<level>STX<message>.
    Drives the Tasks log + progress bar (level 'p' = progress 0..1)."""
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
# GraphQL bridge to Stash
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
    "detect_performers": True,  # resolve handles to performers (local + stash-box)
    "performer_confidence": 0.85,  # fuzzy ratio for handle -> performer matching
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
    "ManyVids": ["manyvids", "many vids", "mvids", "manyvid", "manyvidspremium"],
    "Fansly": ["fansly", "fans1y"],
    "JustForFans": ["justforfans", "just for fans"],
    "LoyalFans": ["loyalfans", "loyal fans"],
    "Fanhouse": ["fanhouse", "fan house"],
    "Patreon": ["patreon"],
    "Chaturbate": ["chaturbate"],
}

# Variants shorter than this are ignored entirely — trigram-sized variants
# fire on OCR letter salad ("jff" matched random noise at confidence 1.0).
_MIN_VARIANT_LEN = 5


def _match_source(text, min_confidence):
    """Best (source_name, confidence, matched_variant) in OCR text, or None.

    Dense-substring pass runs longest-variant-first across ALL sources so a
    more specific variant always beats a shorter one it contains.
    """
    if not text:
        return None
    dense = re.sub(r"\s+", "", text)
    tokens = [t.strip(".,:;|•·-_") for t in text.split() if len(t.strip(".,:;|•·-_")) >= 4]

    pairs = [(name, v) for name, variants in KNOWN_SOURCES.items() for v in variants
             if len(v.replace(" ", "")) >= _MIN_VARIANT_LEN]
    pairs.sort(key=lambda p: len(p[1].replace(" ", "")), reverse=True)

    best = None
    for name, variant in pairs:
        v_dense = variant.replace(" ", "")
        if v_dense in dense:
            return (name, 1.0, variant)
        for tok in tokens:
            ratio = difflib.SequenceMatcher(None, v_dense, tok).ratio()
            if ratio >= min_confidence and (best is None or ratio > best[1]):
                best = (name, ratio, variant)
    return best


_HANDLE_RE = re.compile(r"@([a-z0-9_.]{3,30})")
_MIN_HANDLE_LEN = 4
# Tokens that are never a creator handle — domain/platform noise the OCR grabs
# out of "onlyfans.com/..." (or reads the platform name itself as the handle).
_JUNK_HANDLES = {
    "com", "www", "net", "org", "http", "https", "the", "vip", "free",
    "fans", "onlyfans", "official", "real", "content", "page", "link",
}


def _clean_handle(handle, source_name):
    """Sanitize an OCR'd handle; return a clean handle or None if it's junk.

    Junk (drop -> the detection becomes the generic source, not a poubelle
    studio): too short, a domain/platform token, or itself a misread of the
    platform name (0nlvfans, onlyfanb, ewdvfans, 4onlyfa.ns.com...)."""
    if not handle:
        return None
    variants = KNOWN_SOURCES.get(source_name, [])
    h = handle.strip("._-").lower()
    # If it still embeds the platform name (misread "onlyfans.com/NAME"), keep
    # the chunk after the last platform-ish run.
    for v in variants:
        vd = v.replace(" ", "")
        if len(vd) >= 5 and vd in h:
            tail = h.split(vd)[-1].strip("._-")
            if len(tail) >= _MIN_HANDLE_LEN:
                h = tail
            break
    h = re.sub(r"^(?:com|www|https?|ns)[._]*", "", h).strip("._-")
    if len(h) < _MIN_HANDLE_LEN or h in _JUNK_HANDLES:
        return None
    if not re.search(r"[a-z]", h):        # must contain at least one letter
        return None
    for v in variants:                    # a misread of the platform name itself
        vd = v.replace(" ", "")
        if len(vd) >= 5 and difflib.SequenceMatcher(None, vd, h).ratio() >= 0.7:
            return None
    return h


def _extract_handle(text, matched_variant, source_name):
    """Best-effort creator handle near the matched source keyword, sanitized."""
    candidates = []
    m = _HANDLE_RE.search(text)
    if m:
        candidates.append(m.group(1))
    v = re.escape(matched_variant.replace(" ", ""))
    m = re.search(v + r"\.?(?:com)?[/\s]+([a-z0-9_.]{3,30})", text)
    if m:
        candidates.append(m.group(1))
    dense_variant = matched_variant.replace(" ", "")
    for part in re.split(r"[|\-•·]", text):
        p = re.sub(r"[^a-z0-9_.]", "", part.strip())
        if p and dense_variant not in p and 3 <= len(p) <= 30:
            candidates.append(p)
    for c in candidates:
        cleaned = _clean_handle(c, source_name)
        if cleaned:
            return cleaned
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
# Performer resolution: handle -> performer name
# (local performers first, then the stash-boxes configured in Stash)
# --------------------------------------------------------------------------- #
def _norm_key(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# Hosts whose URL path ends in a creator handle worth comparing against.
_SOCIAL_HOSTS = (
    "onlyfans.com", "fansly.com", "manyvids.com", "justfor.fans",
    "instagram.com", "twitter.com", "x.com", "tiktok.com", "snapchat.com",
    "threads.com", "linktr.ee", "youtube.com", "facebook.com", "patreon.com",
    "chaturbate.com", "loyalfans.com",
)


def _url_handle(url):
    """Normalized handle from a social URL's last path segment, or None."""
    m = re.match(r"https?://(?:www\.)?([^/?#]+)/+([^?#]+)", (url or "").strip().lower())
    if not m:
        return None
    host, path = m.groups()
    if not any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
        return None
    segs = [s for s in path.split("/") if s]
    if not segs:
        return None
    return _norm_key(segs[-1].lstrip("@")) or None


def _performer_keys(name, aliases, urls):
    """Set of normalized match keys for one performer."""
    keys = {_norm_key(name)}
    for a in aliases or []:
        keys.add(_norm_key(a))
    for u in urls or []:
        h = _url_handle(u)
        if h:
            keys.add(h)
    keys.discard("")
    return keys


def _load_local_performers(sc):
    """[{name, keys}] for every performer in the local Stash."""
    try:
        data = _gql_data(sc, "query{findPerformers(filter:{per_page:-1})"
                             "{performers{name alias_list urls}}}")
    except Exception as e:
        _plog("w", f"could not load local performers: {e}")
        return []
    out = []
    for p in (data.get("findPerformers") or {}).get("performers") or []:
        out.append({"name": p["name"],
                    "keys": _performer_keys(p["name"], p.get("alias_list"), p.get("urls"))})
    return out


def _load_stash_boxes(sc):
    """The stash-box endpoints (StashDB, TPDB, ...) configured in Stash."""
    try:
        data = _gql_data(sc, "query{configuration{general{stashBoxes{endpoint api_key name}}}}")
        return ((data.get("configuration") or {}).get("general") or {}).get("stashBoxes") or []
    except Exception as e:
        _plog("w", f"could not read stash-box config: {e}")
        return []


# Below this handle length, only an EXACT key hit counts. For a 3-4 char key a
# single spurious character is identity-changing yet still clears a 0.85 ratio
# ('ava'/'java', 'kat'/'kate', 'joe'/'joey' all score 0.857), so fuzzy matching
# on an OCR-derived short handle would auto-attribute an unrelated performer.
_MIN_FUZZY_HANDLE_LEN = 5


def _match_keys(handle_key, keys, min_ratio):
    """(matched, ratio): exact key hit, or best fuzzy ratio above threshold for
    handles long enough that one stray character can't clear it."""
    if handle_key in keys:
        return True, 1.0
    if len(handle_key) < _MIN_FUZZY_HANDLE_LEN:
        return False, 0.0
    best = 0.0
    for k in keys:
        r = difflib.SequenceMatcher(None, handle_key, k).ratio()
        if r > best:
            best = r
    return best >= min_ratio, best


# Creator-page URL patterns per source — an exact URL hit on a stash-box is
# the most reliable identification there is. (ManyVids profile URLs are
# numeric ids, so no template for it.)
_SOURCE_URL_TEMPLATES = {
    "OnlyFans": "https://onlyfans.com/{h}",
    "Fansly": "https://fansly.com/{h}",
    "JustForFans": "https://justfor.fans/{h}",
    "LoyalFans": "https://www.loyalfans.com/{h}",
    "Patreon": "https://www.patreon.com/{h}",
    "Chaturbate": "https://chaturbate.com/{h}",
}


def _box_gql(box, query, variables):
    """One GraphQL call to a stash-box; parsed dict or None on any failure."""
    import requests

    try:
        r = requests.post(
            box["endpoint"],
            json={"query": query, "variables": variables},
            headers={"Content-Type": "application/json",
                     "ApiKey": box.get("api_key") or "",
                     "User-Agent": USER_AGENT},
            timeout=20,
        )
        data = r.json()
    except Exception as e:
        _plog("w", f"stash-box {box.get('name') or box.get('endpoint')}: {type(e).__name__}: {e}")
        return None
    if not isinstance(data, dict) or data.get("errors"):
        return None
    return data.get("data") or {}


def _stashbox_by_url(box, url):
    """Performer name whose stash-box record carries exactly this URL, or None."""
    # page is Int! on TPDB's stash-box implementation — always send it.
    data = _box_gql(box,
        "query($u:String!){queryPerformers(input:{url:$u, page:1, per_page:5})"
        "{performers{name}}}", {"u": url})
    perfs = ((data or {}).get("queryPerformers") or {}).get("performers") or []
    return perfs[0]["name"] if perfs else None


def _stashbox_search(box, term):
    """searchPerformer on one stash-box; [{name, keys}] or [] on any failure."""
    data = _box_gql(box,
        "query($t:String!){searchPerformer(term:$t,limit:10){name aliases urls{url}}}",
        {"t": term})
    out = []
    for p in (data or {}).get("searchPerformer") or []:
        urls = [u.get("url") for u in p.get("urls") or []]
        out.append({"name": p["name"],
                    "keys": _performer_keys(p["name"], p.get("aliases"), urls)})
    return out


def _resolve_performer(source, handle, local_performers, boxes, min_ratio, cache):
    """Performer display name for a creator handle, or None.

    Cascade: local performers (name/alias/social-URL keys) -> stash-boxes,
    where an exact creator-page URL hit wins outright and a name search over
    the handle (dense + spaced variants) is the fallback.
    """
    key = _norm_key(handle)
    if not key or len(key) < 3:
        return None
    # Cache per (source, handle): resolution depends on the source's URL
    # template, so a None cached under one source must not suppress an exact
    # creator-URL hit under another source that shares the same handle.
    ckey = (_SOURCE_URL_TEMPLATES.get(source), key)
    if ckey in cache:
        return cache[ckey]

    result, best = None, 0.0
    for p in local_performers:
        ok, ratio = _match_keys(key, p["keys"], min_ratio)
        if ok and ratio > best:
            result, best = p["name"], ratio

    if result is None and boxes:
        template = _SOURCE_URL_TEMPLATES.get(source)
        terms = [handle]
        spaced = re.sub(r"[._]+", " ", handle).strip()
        if spaced and spaced != handle:
            terms.append(spaced)
        for box in boxes:
            if template:
                name = _stashbox_by_url(box, template.format(h=handle))
                if name:
                    result = name
                    break
            for term in terms:
                for p in _stashbox_search(box, term):
                    ok, ratio = _match_keys(key, p["keys"], min_ratio)
                    if ok and ratio > best:
                        result, best = p["name"], ratio
            if result:
                break  # first box with a hit wins (StashDB before TPDB)

    cache[ckey] = result
    return result


# --------------------------------------------------------------------------- #
# OCR (tesseract via pytesseract)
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
                    handle = _extract_handle(text, variant, name)
                    return {"source": name, "confidence": conf, "handle": handle,
                            "text": text.strip()}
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
    positions = [duration * f for f in (0.4, 0.8)] if duration else [3.0, 8.0]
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


def _find_or_create_performer(sc, name):
    """Performer id by exact name, then exact alias, else create."""
    data = _gql_data(sc,
        "query($n:String!){findPerformers(performer_filter:{name:{value:$n,modifier:EQUALS}})"
        "{performers{id}}}", {"n": name})
    perfs = (data.get("findPerformers") or {}).get("performers") or []
    if perfs:
        return perfs[0]["id"]
    data = _gql_data(sc,
        "query($n:String!){findPerformers(performer_filter:{aliases:{value:$n,modifier:EQUALS}})"
        "{performers{id}}}", {"n": name})
    perfs = (data.get("findPerformers") or {}).get("performers") or []
    if perfs:
        return perfs[0]["id"]
    data = _gql_data(sc, "mutation($n:String!){performerCreate(input:{name:$n}){id}}", {"n": name})
    return (data.get("performerCreate") or {}).get("id")


def _bulk_update_ids(sc, kind, item_ids, field, ids, mode="ADD"):
    """bulk{Scene,Image}Update with a BulkUpdateIds field (tag_ids/performer_ids)."""
    mut = "bulkSceneUpdate" if kind == "scene" else "bulkImageUpdate"
    itype = "BulkSceneUpdateInput" if kind == "scene" else "BulkImageUpdateInput"
    _gql_data(sc,
        f"mutation($i:{itype}!){{{mut}(input:$i){{id}}}}",
        {"i": {"ids": [str(i) for i in item_ids],
               field: {"mode": mode, "ids": [str(x) for x in ids]}}})


def _enumerate_targets(sc, kind, checked_tag_id, force_rescan, limit):
    """Page findScenes/findImages: no Studio, (optionally) not yet Checked.

    Images may be video clips (Stash image clips are .mp4/.webm files whose
    visual file is a VideoFile) — those get is_video=True and are scanned via
    frame extraction like scenes.
    """
    query_name = "findScenes" if kind == "scene" else "findImages"
    file_field = ("files { path }" if kind == "scene"
                  else "visual_files { __typename ... on ImageFile { path } "
                       "... on VideoFile { path } }")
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
            f0 = (files or [{}])[0]
            is_video = kind == "scene" or f0.get("__typename") == "VideoFile"
            out.append({"id": it["id"], "path": f0.get("path"), "is_video": is_video})
            if limit and len(out) >= limit:
                return out
        if len(items) < 200:
            break
        page += 1
    return out


def _load_canonical_handles(sc):
    """{'OnlyFans': ['examplecreator', ...], ...} from existing detection/studio names."""
    canonical = {}
    data = _gql_data(sc,
        "query($p:String!){findTags(filter:{per_page:-1},"
        "tag_filter:{name:{value:$p,modifier:MATCHES_REGEX}}){tags{name}}}",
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


def _find_pending_tags(sc, prefix):
    data = _gql_data(sc,
        "query($p:String!){findTags(filter:{per_page:-1},"
        "tag_filter:{name:{value:$p,modifier:MATCHES_REGEX}}){tags{id name}}}",
        {"p": "^" + re.escape(prefix)})
    return (data.get("findTags") or {}).get("tags") or []


def _items_with_tag(sc, kind, tag_id, only_studioless):
    query_name = "findScenes" if kind == "scene" else "findImages"
    field = "scenes" if kind == "scene" else "images"
    fkey = "scene_filter" if kind == "scene" else "image_filter"
    flt = "{tags:{value:[$t],modifier:INCLUDES}"
    if only_studioless:
        flt += ", studios:{value:[],modifier:IS_NULL}"
    flt += "}"
    q = (f'query($t:ID!){{{query_name}(filter:{{per_page:-1}}, {fkey}:{flt}) '
         f'{{{field} {{id}}}}}}')
    block = _gql_data(sc, q, {"t": str(tag_id)}).get(query_name) or {}
    return [it["id"] for it in block.get(field) or []]


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #
def action_task_scan(args):
    if not _SERVER_CONNECTION:
        raise SwdError("no server_connection (run inside Stash)")
    if not _tesseract_available():
        raise SwdError(
            "tesseract binary not found. Install it next to Stash (e.g. on the "
            "official Docker image: `apk add tesseract-ocr tesseract-ocr-data-eng` "
            "and `pip install pytesseract`)."
        )
    sc = _SERVER_CONNECTION
    cfg = _get_config()
    _plog("i", "Scanning library for source watermarks (images + video frames)...")

    checked_tag_id = _find_or_create_tag(sc, CHECKED_TAG)
    canonical = _load_canonical_handles(sc)
    local_performers = _load_local_performers(sc) if cfg["detect_performers"] else []
    boxes = _load_stash_boxes(sc) if cfg["detect_performers"] else []
    perf_cache = {}

    limit = cfg["max_items_per_run"] or None
    scenes = _enumerate_targets(sc, "scene", checked_tag_id, cfg["force_rescan"], limit)
    # Remaining image budget; 0 must mean "skip images", not "unlimited".
    img_limit = max(0, limit - len(scenes)) if limit else None
    images = ([] if img_limit == 0 else
              _enumerate_targets(sc, "image", checked_tag_id, cfg["force_rescan"], img_limit))
    total = len(scenes) + len(images)
    if total == 0:
        _plog("i", "Nothing to scan (no Studio-less, unchecked items).")
        return {"scanned": 0, "matches": 0, "performers": 0}

    done, matches, perf_matches = 0, 0, 0
    for kind, items in (("scene", scenes), ("image", images)):
        for it in items:
            done += 1
            # Per-item isolation: one corrupt file, OCR crash or transient
            # GraphQL/transport error must never abort a multi-hour run.
            try:
                path = it["path"]
                det = None
                if path and os.path.exists(path):
                    det = _scan_video(path, cfg) if it["is_video"] else _scan_image(path, cfg)
                elif path:
                    _plog("w", f"{kind} {it['id']}: file not found on disk: {path}")

                tag_ids = [checked_tag_id]
                if det:
                    handle = _consolidate_handle(canonical, det["source"], det["handle"])
                    studio_name = f'{det["source"]} ({handle})' if handle else det["source"]
                    tag_ids.append(_find_or_create_tag(sc, DETECTED_PREFIX + studio_name))
                    matches += 1
                    log_line = f'{kind} {it["id"]}: {studio_name} (conf {det["confidence"]:.2f})'
                    if handle and cfg["detect_performers"]:
                        perf = _resolve_performer(det["source"], handle,
                                                  local_performers, boxes,
                                                  cfg["performer_confidence"], perf_cache)
                        if perf:
                            tag_ids.append(_find_or_create_tag(
                                sc, DETECTED_PERF_PREFIX + perf))
                            perf_matches += 1
                            log_line += f" — performer: {perf}"
                    _plog("i", log_line)
                _bulk_update_ids(sc, kind, [it["id"]], "tag_ids", tag_ids, mode="ADD")
            except Exception as e:
                _plog("w", f"{kind} {it['id']}: failed: {type(e).__name__}: {e}")

            if done % 25 == 0 or done == total:
                _plog("i", f"{done}/{total} scanned, {matches} source / "
                           f"{perf_matches} performer matches")
            _progress(done / total)

    return {"scanned": total, "matches": matches, "performers": perf_matches}


def _apply_studio_tag(sc, tag):
    """Assign the tag's Studio to its still-Studio-less items, delete the tag.
    Returns (scenes_done, images_done)."""
    studio_name = tag["name"][len(DETECTED_PREFIX):]
    studio_id = _find_or_create_studio(sc, studio_name)
    scenes_done = images_done = 0
    for kind in ("scene", "image"):
        # Studio is exclusive: only set it where none exists yet. One bulk
        # mutation per kind (scalar studio_id) — not N per-item updates.
        ids = _items_with_tag(sc, kind, tag["id"], only_studioless=True)
        if ids:
            mut = "bulkSceneUpdate" if kind == "scene" else "bulkImageUpdate"
            itype = "BulkSceneUpdateInput" if kind == "scene" else "BulkImageUpdateInput"
            _gql_data(sc, f"mutation($i:{itype}!){{{mut}(input:$i){{id}}}}",
                      {"i": {"ids": [str(i) for i in ids], "studio_id": str(studio_id)}})
        if kind == "scene":
            scenes_done += len(ids)
        else:
            images_done += len(ids)
    _gql_data(sc, "mutation($i:ID!){tagDestroy(input:{id:$i})}", {"i": tag["id"]})
    return scenes_done, images_done


def _apply_performer_tag(sc, tag):
    """Add the tag's Performer to its items (never replacing), delete the tag.
    Returns (scenes_done, images_done)."""
    perf_name = tag["name"][len(DETECTED_PERF_PREFIX):]
    perf_id = _find_or_create_performer(sc, perf_name)
    scenes_done = images_done = 0
    for kind in ("scene", "image"):
        ids = _items_with_tag(sc, kind, tag["id"], only_studioless=False)
        if ids:
            _bulk_update_ids(sc, kind, ids, "performer_ids", [perf_id], mode="ADD")
        if kind == "scene":
            scenes_done += len(ids)
        else:
            images_done += len(ids)
    _gql_data(sc, "mutation($i:ID!){tagDestroy(input:{id:$i})}", {"i": tag["id"]})
    return scenes_done, images_done


def action_task_apply(args):
    if not _SERVER_CONNECTION:
        raise SwdError("no server_connection (run inside Stash)")
    sc = _SERVER_CONNECTION
    _plog("i", "Applying pending detections...")

    studio_tags = _find_pending_tags(sc, DETECTED_PREFIX)
    perf_tags = _find_pending_tags(sc, DETECTED_PERF_PREFIX)
    if not studio_tags and not perf_tags:
        _plog("i", "No pending detection tags — nothing to apply.")
        return {"studios": 0, "performers": 0, "scenes": 0, "images": 0}

    total = len(studio_tags) + len(perf_tags)
    studios_done = perfs_done = scenes_done = images_done = step = 0

    for tag in studio_tags:
        step += 1
        try:
            s, i = _apply_studio_tag(sc, tag)
            scenes_done += s
            images_done += i
            studios_done += 1
            _plog("i", f'applied studio "{tag["name"][len(DETECTED_PREFIX):]}"')
        except Exception as e:
            _plog("w", f'tag "{tag["name"]}": failed: {type(e).__name__}: {e}')
        _progress(step / total)

    for tag in perf_tags:
        step += 1
        try:
            s, i = _apply_performer_tag(sc, tag)
            scenes_done += s
            images_done += i
            perfs_done += 1
            _plog("i", f'applied performer "{tag["name"][len(DETECTED_PERF_PREFIX):]}"')
        except Exception as e:
            _plog("w", f'tag "{tag["name"]}": failed: {type(e).__name__}: {e}')
        _progress(step / total)

    return {"studios": studios_done, "performers": perfs_done,
            "scenes": scenes_done, "images": images_done}


# --------------------------------------------------------------------------- #
# Interactive operations (called synchronously from the plugin UI page via
# runPluginOperation — they return data, they don't run in the Job Queue)
# --------------------------------------------------------------------------- #
def _find_tag_id(sc, name):
    data = _gql_data(sc,
        "query($n:String!){findTags(tag_filter:{name:{value:$n,modifier:EQUALS}}){tags{id}}}",
        {"n": name})
    tags = (data.get("findTags") or {}).get("tags") or []
    return tags[0]["id"] if tags else None


def _tag_items_summary(sc, kind, tag_id, sample=4):
    """(count, [sample ids]) for items carrying the tag."""
    query_name = "findScenes" if kind == "scene" else "findImages"
    field = "scenes" if kind == "scene" else "images"
    fkey = "scene_filter" if kind == "scene" else "image_filter"
    q = (f"query($t:ID!,$n:Int!){{{query_name}(filter:{{per_page:$n}}, "
         f"{fkey}:{{tags:{{value:[$t],modifier:INCLUDES}}}}){{count {field}{{id}}}}}}")
    block = _gql_data(sc, q, {"t": str(tag_id), "n": sample}).get(query_name) or {}
    return block.get("count", 0), [it["id"] for it in block.get(field) or []]


def _studioless_count(sc, kind, checked_tag_id, unscanned_only):
    query_name = "findScenes" if kind == "scene" else "findImages"
    fkey = "scene_filter" if kind == "scene" else "image_filter"
    flt = '{studios:{value:[],modifier:IS_NULL}'
    if unscanned_only and checked_tag_id:
        flt += f', tags:{{value:["{checked_tag_id}"],modifier:EXCLUDES}}'
    flt += "}"
    q = f"query{{{query_name}(filter:{{per_page:1}}, {fkey}:{flt}){{count}}}}"
    return (_gql_data(sc, q).get(query_name) or {}).get("count", 0)


def op_stats(args):
    sc = _SERVER_CONNECTION
    checked_id = _find_tag_id(sc, CHECKED_TAG)
    checked = 0
    if checked_id:
        cs, _ = _tag_items_summary(sc, "scene", checked_id, 1)
        ci, _ = _tag_items_summary(sc, "image", checked_id, 1)
        checked = cs + ci
    return {
        "studioless_scenes": _studioless_count(sc, "scene", checked_id, False),
        "studioless_images": _studioless_count(sc, "image", checked_id, False),
        "unscanned_scenes": _studioless_count(sc, "scene", checked_id, True),
        "unscanned_images": _studioless_count(sc, "image", checked_id, True),
        "checked": checked,
        "pending_sources": len(_find_pending_tags(sc, DETECTED_PREFIX)),
        "pending_performers": len(_find_pending_tags(sc, DETECTED_PERF_PREFIX)),
        "tesseract": _tesseract_available(),
    }


def op_pending(args):
    """Every pending detection tag with counts + a few sample item ids for
    thumbnails, so the UI can render a review card per detection."""
    sc = _SERVER_CONNECTION
    limit = int(args.get("limit") or 300)
    out = []
    for kind_tag, prefix in (("source", DETECTED_PREFIX),
                             ("performer", DETECTED_PERF_PREFIX)):
        for tag in _find_pending_tags(sc, prefix):
            sc_count, sc_ids = _tag_items_summary(sc, "scene", tag["id"])
            im_count, im_ids = _tag_items_summary(sc, "image", tag["id"])
            out.append({
                "tag_id": tag["id"], "kind": kind_tag,
                "label": tag["name"][len(prefix):],
                "scene_count": sc_count, "image_count": im_count,
                "scene_ids": sc_ids, "image_ids": im_ids,
            })
            if len(out) >= limit:
                break
    out.sort(key=lambda d: (d["kind"] != "source",
                            -(d["scene_count"] + d["image_count"])))
    return {"pending": out, "count": len(out)}


def op_reject(args):
    sc = _SERVER_CONNECTION
    tid = args.get("tag_id")
    if not tid:
        raise SwdError("reject: missing tag_id")
    _gql_data(sc, "mutation($i:ID!){tagDestroy(input:{id:$i})}", {"i": str(tid)})
    return {"ok": True}


def op_reject_below(args):
    """Bulk-reject every pending detection carrying fewer than `min_items`
    items — a fast way to clear OCR-noise (mostly 1-item junk handles).
    Optional `kinds` restricts to ['source'] and/or ['performer']."""
    sc = _SERVER_CONNECTION
    threshold = int(args.get("min_items") or 2)
    kinds = args.get("kinds")
    rejected = 0
    for kind_tag, prefix in (("source", DETECTED_PREFIX),
                             ("performer", DETECTED_PERF_PREFIX)):
        if kinds and kind_tag not in kinds:
            continue
        for tag in _find_pending_tags(sc, prefix):
            sc_c, _ = _tag_items_summary(sc, "scene", tag["id"], 1)
            im_c, _ = _tag_items_summary(sc, "image", tag["id"], 1)
            if sc_c + im_c < threshold:
                _gql_data(sc, "mutation($i:ID!){tagDestroy(input:{id:$i})}", {"i": tag["id"]})
                rejected += 1
    return {"rejected": rejected, "min_items": threshold}


def op_rename(args):
    """Rename a detection tag, preserving its 'Detected Source/Performer: ' prefix."""
    sc = _SERVER_CONNECTION
    tid = args.get("tag_id")
    label = (args.get("label") or "").strip()
    if not tid or not label:
        raise SwdError("rename: need tag_id and label")
    data = _gql_data(sc, "query($i:ID!){findTag(id:$i){id name}}", {"i": str(tid)})
    cur = ((data.get("findTag") or {}).get("name")) or ""
    prefix = (DETECTED_PREFIX if cur.startswith(DETECTED_PREFIX)
              else DETECTED_PERF_PREFIX if cur.startswith(DETECTED_PERF_PREFIX) else "")
    if not prefix:
        raise SwdError("rename: not a detection tag")
    new_name = prefix + label
    _gql_data(sc,
        "mutation($i:ID!,$n:String!){tagUpdate(input:{id:$i,name:$n}){id name}}",
        {"i": str(tid), "n": new_name})
    return {"ok": True, "name": new_name}


def op_apply_one(args):
    sc = _SERVER_CONNECTION
    tid = str(args.get("tag_id") or "")
    if not tid:
        raise SwdError("apply_one: missing tag_id")
    data = _gql_data(sc, "query($i:ID!){findTag(id:$i){id name}}", {"i": tid})
    name = ((data.get("findTag") or {}).get("name")) or ""
    if name.startswith(DETECTED_PREFIX):
        s, i = _apply_studio_tag(sc, {"id": tid, "name": name})
        return {"ok": True, "kind": "studio", "scenes": s, "images": i}
    if name.startswith(DETECTED_PERF_PREFIX):
        s, i = _apply_performer_tag(sc, {"id": tid, "name": name})
        return {"ok": True, "kind": "performer", "scenes": s, "images": i}
    raise SwdError("apply_one: not a detection tag")


def _require_conn(fn):
    def wrapped(args):
        if not _SERVER_CONNECTION:
            raise SwdError("no server_connection (run inside Stash)")
        return fn(args)
    return wrapped


ACTIONS = {
    "task_scan": action_task_scan,
    "task_apply": action_task_apply,
    "stats": _require_conn(op_stats),
    "pending": _require_conn(op_pending),
    "reject": _require_conn(op_reject),
    "reject_below": _require_conn(op_reject_below),
    "rename": _require_conn(op_rename),
    "apply_one": _require_conn(op_apply_one),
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
