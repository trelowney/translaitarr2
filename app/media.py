"""Media inspection: ffprobe-based subtitle/audio detection and source selection.

Pure helpers (no DB, no network) shared by the scanner (compute status) and,
later, the translator (extract the chosen track). Mirrors the skip rules of the
original translAItarr: a file is "done" if it already carries the target language as
audio, an embedded subtitle, or a sidecar; otherwise we pick the best source subtitle by
the configured language priority, preferring text over image (PGS/VOBSUB).
"""
import json
import logging
import os
import stat
import subprocess
import time

log = logging.getLogger("translaitarr2")

IMAGE_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle"}

# Normalise the many ISO-639 spellings (2-letter, 639-2/B, 639-2/T) to one
# canonical code per language, so target/source comparisons are robust.
LANG_ALIASES = {
    "en": "eng", "eng": "eng",
    "cs": "cze", "cze": "cze", "ces": "cze",
    "sk": "slk", "slk": "slk", "slo": "slk",
    "de": "deu", "deu": "deu", "ger": "deu",
    "fr": "fra", "fra": "fra", "fre": "fra",
    "es": "spa", "spa": "spa",
    "it": "ita", "ita": "ita",
    "pt": "por", "por": "por",
    "pl": "pol", "pol": "pol",
    "nl": "nld", "nld": "nld", "dut": "nld",
    "ru": "rus", "rus": "rus",
    "uk": "ukr", "ukr": "ukr",
    "hu": "hun", "hun": "hun",
    "ro": "ron", "ron": "ron", "rum": "ron",
    "hr": "hrv", "hrv": "hrv",
    "sr": "srp", "srp": "srp",
    "bg": "bul", "bul": "bul",
    "el": "ell", "ell": "ell", "gre": "ell",
    "tr": "tur", "tur": "tur",
    "sv": "swe", "swe": "swe",
    "da": "dan", "dan": "dan",
    "fi": "fin", "fin": "fin",
    "no": "nor", "nor": "nor",
    "ja": "jpn", "jpn": "jpn",
    "ko": "kor", "kor": "kor",
    "zh": "zho", "zho": "zho", "chi": "zho",
    "ar": "ara", "ara": "ara",
}


def _norm(lang):
    lang = (lang or "").lower()
    return LANG_ALIASES.get(lang, lang)


def ffprobe_streams(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", path],
            capture_output=True, text=True, timeout=60,
        )
        if out.returncode != 0:
            return []
        return json.loads(out.stdout or "{}").get("streams", [])
    except (subprocess.SubprocessError, ValueError, OSError) as e:
        log.warning("ffprobe failed for %s: %s", path, e)
        return []


# ── Is the video completely there? ────────────────────────────────────────────
# Sonarr/Radarr copy a big release into the library for minutes, and the file is
# visible under its final name the whole time. Its header already states the full
# duration and ffmpeg reads the part that exists without an error, so translating
# at that moment silently gives subtitles that stop halfway.

COPY_QUIET = 60             # s without a write before a file of unknown size counts as done
COPY_GIVE_UP = 6 * 3600     # s without a write before a short file counts as broken
_MAX_BOXES = 4096


class VideoNotReady(Exception):
    """The video is still being written; try again later."""


class VideoIncomplete(RuntimeError):
    """The video is cut short and nothing is writing to it any more."""


def _ebml_int(buf, pos, keep_marker):
    """Read one EBML variable-length integer. Returns (value, length)."""
    first = buf[pos]
    length = 9 - first.bit_length()
    if length > 8 or pos + length > len(buf):
        raise ValueError("bad EBML integer")
    value = first if keep_marker else first & ((1 << (8 - length)) - 1)
    for b in buf[pos + 1:pos + length]:
        value = (value << 8) | b
    return value, length


def _mkv_size(f):
    """Size a Matroska/WebM file says it has, or None if it doesn't say."""
    f.seek(0)
    buf, pos = f.read(65536), 0
    try:
        while True:
            elem, n = _ebml_int(buf, pos, True)
            size, m = _ebml_int(buf, pos + n, False)
            if elem == 0x18538067:  # Segment
                return None if size == (1 << (7 * m)) - 1 else pos + n + m + size
            pos += n + m + size
    except (IndexError, ValueError):
        return None


def _mp4_size(f, actual):
    """Size an MP4/MOV file needs for all its top-level boxes, or None if it can't be told."""
    pos, seen = 0, set()
    for _ in range(_MAX_BOXES):
        f.seek(pos)
        head = f.read(16)
        if len(head) < 8:
            break
        size, kind = int.from_bytes(head[:4], "big"), head[4:8]
        if not all(32 <= c < 127 for c in kind):
            break  # padding after the last box
        if size == 1 and len(head) == 16:
            size = int.from_bytes(head[8:16], "big")
        if size < 8:
            return None  # 0 = "runs to the end of the file"
        seen.add(kind)
        pos += size
        if pos > actual:
            return pos
    else:
        return None
    # Ends cleanly between two boxes, but the index or the data is still to come.
    return actual if {b"moov", b"mdat"} <= seen else actual + 1


def _expected_size(f, actual):
    f.seek(0)
    head = f.read(8)
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return _mkv_size(f)
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip"):
        return _mp4_size(f, actual)
    return None


def _human(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"


def file_state(path):
    """(size, mtime): changes whenever something writes to or replaces the file."""
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns


def check_complete(path):
    """Return quietly when the whole video is on disk.

    Raises VideoNotReady while it is still being copied, and VideoIncomplete when it
    is cut short and hasn't been written to for hours. Reads a few kB only."""
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        return  # a folder, or a pipe that would block on open
    actual = st.st_size
    idle = time.time() - st.st_mtime
    if idle < -3600:
        idle = COPY_GIVE_UP  # date far in the future: it says nothing about activity
    with open(path, "rb") as f:
        expected = _expected_size(f, actual)
        f.seek(max(0, actual - 4096))
        # Some copy tools reserve the full size first and fill it in afterwards.
        hollow = not any(f.read(4096))

    if expected is not None and actual < expected:
        have = f"{_human(actual)} of {_human(expected)}" if expected > actual + 1 else _human(actual)
        if idle < COPY_GIVE_UP:
            raise VideoNotReady(f"video is still being copied ({have})")
        if actual < expected * 0.99:
            raise VideoIncomplete(f"video is incomplete ({have})")
        log.warning("%s is slightly cut short (%s), using it as it is", os.path.basename(path), have)
    elif hollow and idle < COPY_GIVE_UP:
        raise VideoNotReady("video is still being copied (its end is empty so far)")
    elif expected is None and idle < COPY_QUIET:
        raise VideoNotReady("making sure the video is fully copied (it was written to a moment ago)")


def uses_sidecar_source(path, cfg):
    """True when the translation is made from an external .srt, not from the video."""
    return (cfg["translation"].get("source_preference", "video") == "sidecar"
            and find_source_sidecar(path, cfg["languages"]["source_priority"],
                                    cfg["languages"]["target"]["code"]) is not None)


def _lang(stream):
    return _norm(stream.get("tags", {}).get("language", ""))


def _is_forced(stream):
    title = (stream.get("tags", {}).get("title", "") or "").lower()
    return bool(stream.get("disposition", {}).get("forced")) or "forced" in title


def _is_sdh(stream):
    title = (stream.get("tags", {}).get("title", "") or "").lower()
    return (bool(stream.get("disposition", {}).get("hearing_impaired"))
            or any(w in title for w in ("sdh", "hearing", "commentary")))


def has_target_audio(streams, target_code):
    t = _norm(target_code)
    return any(s.get("codec_type") == "audio" and _lang(s) == t for s in streams)


def has_target_subtitle(streams, target_code):
    """True for an embedded target-language subtitle — text OR image (PGS/VOBSUB)."""
    t = _norm(target_code)
    return any(s.get("codec_type") == "subtitle" and _lang(s) == t for s in streams)


def target_sidecar_path(path, target_code):
    return f"{os.path.splitext(path)[0]}.{target_code}.srt"


def has_target_sidecar(path, target_code):
    return os.path.exists(target_sidecar_path(path, target_code))


def best_source_subtitle(streams, source_priority, target_code):
    """Return (kind, index, lang) for the best translatable source subtitle, or
    None. ``kind`` is 'text' or 'image'. Prefers text over image, honours the
    priority order, excludes the target language, deprioritises forced/SDH;
    non-prioritised languages rank last.
    """
    target = _norm(target_code)
    subs = [s for s in streams
            if s.get("codec_type") == "subtitle" and _lang(s) != target]
    if not subs:
        return None
    prio = [_norm(code) for code in source_priority]

    def rank(s):
        lang = _lang(s)
        lang_score = prio.index(lang) if lang in prio else len(prio)
        is_image = 1 if s.get("codec_name") in IMAGE_CODECS else 0
        # Prefer text over image, then language priority, then non-forced, non-SDH.
        # Forced/SDH are deprioritised, not excluded — a deaf/forced track is still
        # a usable source if it's the only one (SDH artefacts get stripped later).
        return (is_image, lang_score, _is_forced(s), _is_sdh(s), s.get("index", 0))

    best = min(subs, key=rank)
    kind = "image" if best.get("codec_name") in IMAGE_CODECS else "text"
    return (kind, best.get("index"), _lang(best))


def _code_variants(canon):
    """All spelling variants (2-letter, 639-2/B, 639-2/T) for a canonical code."""
    return [k for k, v in LANG_ALIASES.items() if v == canon] or [canon]


def find_source_sidecar(path, source_priority, target_code):
    """Look for an external source-language sidecar next to the video, e.g.
    'Movie.en.srt' / 'Movie.eng.srt', in source-priority order. Returns
    (srt_path, canonical_lang) or None. The target language is excluded; a bare
    'Movie.srt' with no language tag is ignored (ambiguous)."""
    stem = os.path.splitext(path)[0]
    target = _norm(target_code)
    for code in source_priority:
        canon = _norm(code)
        if canon == target:
            continue
        for variant in _code_variants(canon):
            cand = f"{stem}.{variant}.srt"
            if os.path.exists(cand):
                return cand, canon
    return None


def select_source(path, cfg, streams=None):
    """Pick the best source for translation, honouring source_preference:
    'sidecar' = prefer an external .srt then fall back to the video; 'video' =
    only the video's embedded/PGS subtitles. Returns a dict
    {kind: 'sidecar'|'text'|'image', index, lang, path} or None."""
    target = cfg["languages"]["target"]["code"]
    source_priority = cfg["languages"]["source_priority"]
    if cfg["translation"].get("source_preference", "video") == "sidecar":
        sc = find_source_sidecar(path, source_priority, target)
        if sc:
            return {"kind": "sidecar", "index": None, "lang": sc[1], "path": sc[0]}
    if streams is None:
        streams = ffprobe_streams(path)
    vid = best_source_subtitle(streams, source_priority, target)
    if vid:
        kind, index, lang = vid
        return {"kind": kind, "index": index, "lang": lang, "path": None}
    return None


def classify(path, cfg):
    """Compute subtitle status for one video file.

    Returns a dict: status (display), chip (colour), translatable (bool),
    reason, and for translatable files the chosen source track.
    """
    target = cfg["languages"]["target"]["code"]
    target_name = cfg["languages"]["target"].get("name") or target.upper()
    if not os.path.exists(path):
        return {"status": "File not found", "chip": "gray", "translatable": False, "reason": "missing"}

    # A fresh sidecar = done. If the video is newer than our sidecar, the release
    # was upgraded and the old translation is stale → re-translate.
    sidecar = target_sidecar_path(path, target)
    sidecar_stale = False
    if os.path.exists(sidecar):
        try:
            if os.path.getmtime(sidecar) >= os.path.getmtime(path):
                return {"status": "Translated", "chip": "blue", "translatable": False, "reason": "sidecar"}
            sidecar_stale = True
        except OSError:
            return {"status": "Translated", "chip": "blue", "translatable": False, "reason": "sidecar"}

    streams = ffprobe_streams(path)
    has_aud = has_target_audio(streams, target)
    has_sub = has_target_subtitle(streams, target)
    if has_aud or has_sub:
        kinds = " + ".join(p for p, ok in (("audio", has_aud), ("subtitles", has_sub)) if ok)
        return {"status": f"Has {target_name} {kinds}", "chip": "green", "translatable": False, "reason": "embedded"}

    src = select_source(path, cfg, streams)
    if src is None:
        return {"status": "No source subtitle", "chip": "red", "translatable": False, "reason": "no_source"}

    kind = src["kind"]
    if sidecar_stale:
        status = "Needs re-translation (upgrade)"
    else:
        extra = " (OCR)" if kind == "image" else (" (sidecar)" if kind == "sidecar" else "")
        status = "Needs translation" + extra
    return {
        "status": status,
        "chip": "amber",
        "translatable": True,
        "reason": "upgrade" if sidecar_stale else "translatable",
        "src_kind": kind,
        "src_index": src["index"],
        "src_lang": src["lang"],
        "src_path": src["path"],
    }
