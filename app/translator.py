"""Translation engine: extract/OCR a source subtitle and translate it to the
target language with Gemini, writing a sidecar ``<video>.<code>.srt``.

Ported from the original translAItarr pipeline and adapted to translAItarr2's
nested config. Track selection and skip rules come from :mod:`media`. The Gemini
call uses ``requests`` (API key in a header, not the URL) and the proven
adaptive-batch loop: shrink the batch on truncation/quality failure, fall back
through the configured model list on rate limits, and never discard entries that
already translated cleanly.
"""
import difflib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import requests

import media

log = logging.getLogger("translaitarr2")

# OCR step language keyed by the source stream's ffprobe lang code:
#   [0] tesseract traineddata name (pgsrip --language)
#   [1] alpha-2 code that MUST be in the .sup filename or pgsrip filters it out.
OCR_LANG_MAP = {
    "eng": ("eng", "en"), "en": ("eng", "en"),
    "fra": ("fra", "fr"), "fre": ("fra", "fr"), "fr": ("fra", "fr"),
    "deu": ("deu", "de"), "ger": ("deu", "de"), "de": ("deu", "de"),
    "spa": ("spa", "es"), "es": ("spa", "es"),
}
LANG_NAMES = {
    "eng": "English", "fra": "French", "deu": "German", "spa": "Spanish",
    "pol": "Polish", "ita": "Italian", "por": "Portuguese", "cze": "Czech",
}

DEFAULT_MODELS = ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]


class GeminiError(Exception):
    def __init__(self, http_code, message):
        super().__init__(message)
        self.http_code = http_code


class AllModelsExhaustedError(Exception):
    """Every configured model returned 429/5xx — likely all daily limits hit."""


# ── SRT helpers ───────────────────────────────────────────────────────────────

def parse_srt(path):
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        content = f.read()
    entries = []
    for block in re.split(r"\n\s*\n", content.strip()):
        lines = block.strip().splitlines()
        if len(lines) < 2 or not re.match(r"^\d+$", lines[0].strip()) or "-->" not in lines[1]:
            continue
        entries.append((int(lines[0].strip()), lines[1], lines[2:] if len(lines) > 2 else [""]))
    return entries


def count_entries(path):
    # Count real cues, not digit-only lines — stray cue numbers inside the text would inflate it.
    try:
        return len(parse_srt(path))
    except OSError:
        return 0


def strip_stray_indices(path):
    """Some badly muxed SRT tracks carry the original cue number as the first text
    line ("473\\nI never made a turn…"). The model then translates it as a line of
    its own and shifts the rest of the batch. Strip them only when the pattern is
    unmistakable: first line of a multi-line cue, at least 5 of them, strictly
    increasing through the file — a real line like "64" never looks like that."""
    entries = parse_srt(path)
    hits = [i for i, (_, _, text) in enumerate(entries)
            if len(text) >= 2 and re.fullmatch(r"\d{1,5}", text[0].strip())]
    nums = [int(entries[i][2][0]) for i in hits]
    if len(hits) < 5 or any(b <= a for a, b in zip(nums, nums[1:])):
        return 0
    for i in hits:
        n, tc, text = entries[i]
        entries[i] = (n, tc, text[1:])
    with open(path, "w", encoding="utf-8") as f:
        for n, tc, text in entries:
            f.write(f"{n}\n{tc}\n" + "\n".join(text) + "\n\n")
    log.info("Stray cue numbers: stripped %s", len(hits))
    return len(hits)


# ── Extraction / OCR ──────────────────────────────────────────────────────────

def extract_subtitle(file_path, stream_idx, out_path):
    log.info("ffmpeg: extracting stream %s from '%s'", stream_idx, Path(file_path).name)
    r = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", file_path,
         "-map", f"0:{stream_idx}", "-c:s", "srt", out_path, "-y"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()}")
    log.info("Extracted %s entries (%s B)", count_entries(out_path), os.path.getsize(out_path))


def _mkvextract_pgs(file_path, stream_idx, sup_path):
    """Extract a PGS track from an MKV with mkvextract. Some releases store a "clear"
    segment out of timestamp order; ffmpeg's .sup muxer then bumps the following display
    sets up to that time, so several lines get the same start and a 1 ms duration and are
    dropped as junk. mkvextract writes the original timestamps. Returns False when the
    file is not an MKV or the track can't be matched, so the caller falls back to ffmpeg."""
    if Path(file_path).suffix.lower() not in (".mkv", ".mka", ".mks"):
        return False
    try:
        r = subprocess.run(["mkvmerge", "-J", file_path], capture_output=True, text=True)
        tracks = json.loads(r.stdout).get("tracks", []) if r.returncode in (0, 1) else []
    except (OSError, ValueError):
        return False
    # mkvmerge numbers tracks in file order, like ffmpeg's stream index for MKV.
    track = next((t for t in tracks if t.get("id") == int(stream_idx)), None)
    if not track or "PGS" not in str(track.get("codec", "")):
        return False
    log.info("mkvextract: extracting PGS track %s -> %s", stream_idx, Path(sup_path).name)
    r = subprocess.run(["mkvextract", "tracks", file_path, f"{stream_idx}:{sup_path}"],
                       capture_output=True, text=True)
    if r.returncode not in (0, 1) or not os.path.exists(sup_path):
        log.warning("mkvextract failed, falling back to ffmpeg: %s", (r.stdout or r.stderr).strip()[-200:])
        return False
    return True


def _sort_sup(sup_path):
    """Reorder the display sets of a .sup file by timestamp. Some releases store a few
    of them out of order, and pgsrip pairs each one with whatever follows it in the file,
    giving lines a 1 ms or 20 s duration. Returns how many sets were out of order."""
    with open(sup_path, "rb") as f:
        data = f.read()
    sets, cur, i = [], [], 0
    while i + 13 <= len(data):
        if data[i:i + 2] != b"PG":
            return 0  # not a plain PGS stream — leave it alone
        seg_type, size = data[i + 10], int.from_bytes(data[i + 11:i + 13], "big")
        cur.append(data[i:i + 13 + size])
        i += 13 + size
        if seg_type == 0x80:  # END segment closes a display set
            sets.append(cur)
            cur = []
    if cur:
        sets.append(cur)
    pts = [int.from_bytes(s[0][2:6], "big") for s in sets]
    moved = sum(1 for a, b in zip(pts, pts[1:]) if b < a)
    if moved:
        order = sorted(range(len(sets)), key=lambda k: pts[k])
        with open(sup_path, "wb") as f:
            f.write(b"".join(seg for k in order for seg in sets[k]))
    return moved


# Characters Tesseract returns for a "♪" glyph. A leading "J" only counts as a note when
# the subtitle also ends with one ("J Money" is a name); a lone lowercase "f", "~" or "¢"
# never starts real dialogue, so an opening note is enough for those.
_OCR_NOTE_ALONE = {"A", "i", "f", "J", "¢", "~", "#", "Jf", "fJ", "f J", "J f", "♫"}
_OCR_NOTE_OPEN = re.compile(r"^(?P<dash>-\s*)?(?P<note>[f¢J~#♪])\s+(?=\S)")
_OCR_NOTE_CLOSE = re.compile(r"(?<=\S)\s+[f¢J~#♪S]$")


def _restore_ocr_music_notes(srt_path):
    """Turn music notes that OCR read as letters back into "♪", so SDH removal can
    drop lone notes and song lines keep their markers. Returns how many were fixed."""
    with open(srt_path, encoding="utf-8") as f:
        blocks = re.split(r"\n\s*\n", f.read().replace("\r", "").strip())
    fixed, out = 0, []
    for block in blocks:
        lines = block.split("\n")
        if len(lines) >= 3 and "-->" in lines[1]:
            body = [ln.strip() for ln in lines[2:]]
            if len(body) == 1 and body[0] in _OCR_NOTE_ALONE:
                body, fixed = ["♪"], fixed + 1
            else:
                for i, line in enumerate(body):  # a note on both ends of one line
                    o, c = _OCR_NOTE_OPEN.match(line), _OCR_NOTE_CLOSE.search(line)
                    if o and c and o.end() < c.start():
                        body[i] = (o.group("dash") or "") + "♪ " + line[o.end():c.start()] + " ♪"
                        fixed += 1
                opens = _OCR_NOTE_OPEN.match(body[0])
                closes = _OCR_NOTE_CLOSE.search(body[-1])
                dialogue = any(ln.startswith("-") for ln in body[1:])
                if opens and not dialogue and (closes or opens.group("note") in "f¢~"):
                    # a song line that runs over the whole subtitle
                    body[0] = (opens.group("dash") or "") + "♪ " + body[0][opens.end():]
                    body[-1] = _OCR_NOTE_CLOSE.sub("", body[-1]) + " ♪"
                    fixed += 1
                for i, line in enumerate(body):  # closing note of a verse begun earlier
                    if re.search(r"\w\W?\s+[fJ¢~]$", line):
                        body[i] = line[:-1].rstrip() + " ♪"
                        fixed += 1
            lines = lines[:2] + body
        out.append("\n".join(lines))
    if fixed:
        with open(srt_path, "w", encoding="utf-8") as f:
            f.write("\n\n".join(out) + "\n\n")
    return fixed


def ocr_pgs_to_srt(file_path, stream_idx, src_lang_code, out_path, tmp_dir):
    """Extract a PGS (Blu-ray bitmap) subtitle stream and OCR it to text SRT via
    pgsrip + Tesseract, so the rest of the pipeline is unchanged."""
    ocr_lang, fname_lang = OCR_LANG_MAP.get(src_lang_code, ("eng", "en"))
    # pgsrip reads the track language from the filename — the alpha-2 code must be
    # in it (e.g. track.en.sup) or it filters the track out.
    sup_path = os.path.join(tmp_dir, f"track.{fname_lang}.sup")
    if not _mkvextract_pgs(file_path, stream_idx, sup_path):
        log.info("ffmpeg: extracting PGS stream %s -> %s", stream_idx, Path(sup_path).name)
        r = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", file_path,
             "-map", f"0:{stream_idx}", "-c:s", "copy", sup_path, "-y"],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg PGS extract failed: {r.stderr.strip()}")
    moved = _sort_sup(sup_path)
    if moved:
        log.info("PGS: reordered %s out-of-order display sets", moved)

    log.info("OCR: pgsrip + Tesseract (lang=%s)…", ocr_lang)
    r = subprocess.run(
        ["pgsrip", "--language", ocr_lang, "--force", sup_path],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"pgsrip OCR failed: {(r.stderr or r.stdout).strip()}")

    produced = sorted(Path(tmp_dir).glob("track*.srt"))
    if not produced:
        raise RuntimeError("pgsrip produced no SRT output")
    shutil.move(str(produced[0]), out_path)
    n = count_entries(out_path)
    log.info("OCR done: %s entries recognized (%s B)", n, os.path.getsize(out_path))
    fixed = _restore_ocr_music_notes(out_path)
    if fixed:
        log.info("OCR: restored %s music note(s) misread as letters", fixed)
    if n == 0:
        raise RuntimeError("OCR produced an empty SRT")
    return n


# ── SDH removal ───────────────────────────────────────────────────────────────

def _drop_tag_only_lines(lines):
    """After SDH removal a line can be left with nothing but formatting ("<i></i>" from a
    stripped song, a lone "<i>" from "<i>- [giggling]"). Drop such lines and hand their
    tags to the neighbouring text line, so the cue reads the same and a cue with no text
    at all is removed instead of being sent for translation as an empty line."""
    def tags_only(s):
        return not re.sub(r"</?[a-zA-Z][^>]*>|[\s,\-\.]", "", s)
    out, carry = [], ""
    for line in lines:
        if tags_only(line):
            opening = "".join(re.findall(r"<[a-zA-Z][^>]*>", line))
            closing = "".join(re.findall(r"</[a-zA-Z][^>]*>", line))
            if opening and closing:
                continue  # self-contained "<i></i>" — nothing to carry
            if closing and out:
                out[-1] += closing
            else:
                carry += opening
            continue
        out.append(carry + line)
        carry = ""
    return out


def remove_sdh(src_path, dst_path, sdh):
    do_brackets = sdh.get("brackets", True)
    do_parens = sdh.get("parens", True)
    do_music = sdh.get("music", True)
    do_speaker = sdh.get("speaker", True)
    do_uppercase = sdh.get("uppercase", False)

    def clean_block(text_lines):
        block = "\n".join(text_lines)
        if do_brackets:
            block = re.sub(r"\[.*?\]", "", block, flags=re.DOTALL)
            block = re.sub(r"\{.*?\}", "", block, flags=re.DOTALL)
            block = re.sub(r"\[[^\]]*$", "", block, flags=re.MULTILINE)
            block = re.sub(r"^[^\[]*\]", "", block, flags=re.MULTILINE)
        if do_parens:
            block = re.sub(r"\(.*?\)", "", block, flags=re.DOTALL)
            block = re.sub(r"\([^\)]*$", "", block, flags=re.MULTILINE)
            block = re.sub(r"^[^\(]*\)", "", block, flags=re.MULTILINE)
        if do_music:
            block = re.sub(r"^[♪♫\s\-]+$", "", block, flags=re.MULTILINE)
            block = re.sub(r"♪.*?♪", "", block, flags=re.DOTALL)

        out = []
        for line in block.splitlines():
            line = line.strip()
            if not line:
                continue
            if do_music and re.match(r"^[♪♫\s\-]+$", line):
                continue
            if do_speaker:
                line = re.sub(r"^[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ\s\-\'\.]{1,30}:\s*", "", line)
            if do_uppercase and re.match(r"^[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ\s\.\!\?]+$", line) and len(line) > 1:
                continue
            line = re.sub(r"^[\s,\-\.]+|[\s,\-\.]+$", "", line)
            if line:
                out.append(line)
        return _drop_tag_only_lines(out)

    kept, removed = [], 0
    for _, tc, text in parse_srt(src_path):
        new_text = clean_block(text)
        if new_text:
            kept.append((tc, new_text))
        else:
            removed += 1

    with open(dst_path, "w", encoding="utf-8") as f:
        for new_num, (tc, text) in enumerate(kept, start=1):
            f.write(f"{new_num}\n{tc}\n" + "\n".join(text) + "\n\n")
    log.info("SDH: removed %s, kept %s", removed, len(kept))
    return removed


def validate_srt(src_path, dst_path, v):
    """Drop cues that fail sanity bounds (text length / duration) — usually OCR
    junk or non-dialogue. Returns how many were dropped."""
    min_c = v.get("min_chars", 1)
    max_c = v.get("max_chars", 200)
    min_d = v.get("min_duration_ms", 100)
    max_d = v.get("max_duration_s", 15) * 1000
    kept, dropped = [], 0
    for _, tc, text in parse_srt(src_path):
        m = re.search(r"(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})", tc)
        dur = (_tc_to_ms(m.group(2)) - _tc_to_ms(m.group(1))) if m else 0
        chars = len(" ".join(text).strip())
        if chars < min_c or chars > max_c or dur < min_d or dur > max_d:
            dropped += 1
            continue
        kept.append((tc, text))
    with open(dst_path, "w", encoding="utf-8") as f:
        for n, (tc, text) in enumerate(kept, start=1):
            f.write(f"{n}\n{tc}\n" + "\n".join(text) + "\n\n")
    log.info("Validation: dropped %s, kept %s", dropped, len(kept))
    return dropped


# ── Gemini ────────────────────────────────────────────────────────────────────

# Gemini lists these under generateContent, but they don't do text -> text.
_NON_TEXT_MODEL = re.compile(
    r"tts|image|banana|lyria|transcribe|robotics|computer-use|deep-research|antigravity|customtools")


def list_available_models(api_key):
    """Query the Gemini API for models that support generateContent.

    Returns a list of bare model ids (e.g. 'gemini-3.1-flash-lite'). Flash-family
    models are listed first (the ones this app actually uses), then the rest.
    Models that can't translate text (TTS, image, music, robotics, agents…)
    advertise generateContent too and are filtered out.
    """
    r = requests.get(
        "https://generativelanguage.googleapis.com/v1beta/models",
        headers={"x-goog-api-key": api_key}, timeout=10,
    )
    r.raise_for_status()
    names = []
    for m in r.json().get("models", []):
        if "generateContent" in m.get("supportedGenerationMethods", []):
            name = m.get("name", "").split("/")[-1]
            if name and not _NON_TEXT_MODEL.search(name):
                names.append(name)
    flash = [n for n in names if "flash" in n]
    rest = [n for n in names if "flash" not in n]
    return flash + rest


def list_openrouter_models(api_key=""):
    """OpenRouter's catalogue (public endpoint, no credit used). Returns
    [{id, name, free}] — free = a $0 (':free') model."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    r = requests.get("https://openrouter.ai/api/v1/models", headers=headers, timeout=12)
    r.raise_for_status()
    out = []
    for m in r.json().get("data", []):
        mid = m.get("id", "")
        if not mid:
            continue
        pr = m.get("pricing", {}) or {}
        free = mid.endswith(":free") or (
            str(pr.get("prompt", "")) in ("0", "0.0") and str(pr.get("completion", "")) in ("0", "0.0"))
        out.append({"id": mid, "name": m.get("name", mid), "free": free})
    return out


def openrouter_key_info(api_key):
    """Validate an OpenRouter key; returns its info (limit/usage). Raises on error."""
    r = requests.get("https://openrouter.ai/api/v1/key",
                     headers={"Authorization": f"Bearer {api_key}"}, timeout=10)
    r.raise_for_status()
    return r.json().get("data", {})


def openrouter_credits(api_key):
    """Account credit balance (not the per-key limit, which is usually unset).
    Returns {total, usage}; remaining = total - usage. Raises on error."""
    r = requests.get("https://openrouter.ai/api/v1/credits",
                     headers={"Authorization": f"Bearer {api_key}"}, timeout=10)
    r.raise_for_status()
    d = r.json().get("data", {})
    return {"total": float(d.get("total_credits", 0)), "usage": float(d.get("total_usage", 0))}


def normalize_openai_base(url):
    """Be lenient about what the user pastes: accept either the `/v1` base or the
    full `/v1/chat/completions` URL (Lingarr-style), returning the bare base."""
    base = (url or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    return base


def list_openai_models(base_url, api_key=""):
    """Model ids from any OpenAI-compatible endpoint (Ollama, LM Studio, vLLM,
    Groq, DeepSeek…). GET {base_url}/models. Returns a flat list of ids."""
    base = normalize_openai_base(base_url)
    if not base:
        raise ValueError("base URL is required")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    r = requests.get(f"{base}/models", headers=headers, timeout=12)
    r.raise_for_status()
    payload = r.json()
    data = payload.get("data") or payload.get("models") or []
    ids = []
    for m in data:
        mid = (m.get("id") or m.get("name")) if isinstance(m, dict) else m
        if mid:
            ids.append(mid)
    return ids


def cloudflare_base(account_id):
    return f"https://api.cloudflare.com/client/v4/accounts/{(account_id or '').strip()}/ai/v1"


def list_cloudflare_models(account_id, api_key):
    """Workers AI text-generation models via Cloudflare's native catalogue
    (GET /accounts/{id}/ai/models/search) — CF's OpenAI `/v1/models` path 405s.
    Returns @cf/ ids."""
    acct = (account_id or "").strip()
    r = requests.get(f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/models/search",
                     headers={"Authorization": f"Bearer {api_key}"},
                     params={"per_page": 200, "task": "Text Generation"}, timeout=12)
    r.raise_for_status()
    out = []
    for m in r.json().get("result", []):
        name = m.get("name")
        task = (m.get("task") or {}).get("name", "")
        if name and task == "Text Generation":
            out.append(name)
    return out


def list_anthropic_models(api_key, base_url=""):
    """Claude models via the native Anthropic Models API (GET /v1/models). Free,
    no tokens spent. Returns a flat list of ids."""
    base = (base_url or "https://api.anthropic.com").rstrip("/")
    r = requests.get(f"{base}/v1/models",
                     headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"}, timeout=12)
    r.raise_for_status()
    return [m.get("id") for m in r.json().get("data", []) if m.get("id")]


# ── DeepL (dedicated machine translation, not an LLM) ─────────────────────────
# DeepL uses uppercase codes; the target sometimes needs a regional variant.
DEEPL_TARGET = {
    "cs": "CS", "sk": "SK", "en": "EN-US", "de": "DE", "fr": "FR", "es": "ES",
    "it": "IT", "pt": "PT-PT", "pl": "PL", "nl": "NL", "ru": "RU", "uk": "UK",
    "ja": "JA", "ko": "KO", "zh": "ZH", "ro": "RO", "el": "EL", "tr": "TR",
    "sv": "SV", "da": "DA", "fi": "FI", "no": "NB", "hu": "HU", "bg": "BG",
}
DEEPL_SOURCE = {
    "english": "EN", "czech": "CS", "french": "FR", "german": "DE", "spanish": "ES",
    "italian": "IT", "portuguese": "PT", "polish": "PL", "dutch": "NL", "russian": "RU",
}


def _deepl_base(api_key):
    # Free-tier keys end in ':fx' and use a different host.
    return "https://api-free.deepl.com" if api_key.strip().endswith(":fx") else "https://api.deepl.com"


def deepl_usage(api_key):
    """DeepL character usage/limit for the current period (also validates the key)."""
    r = requests.get(f"{_deepl_base(api_key)}/v2/usage",
                     headers={"Authorization": f"DeepL-Auth-Key {api_key.strip()}"}, timeout=10)
    r.raise_for_status()
    d = r.json()
    return {"count": int(d.get("character_count", 0)), "limit": int(d.get("character_limit", 0))}


def _deepl_translate(texts, target_code, source_name, cfg):
    """Translate a list of strings via DeepL; returns a same-length, same-order list."""
    key = cfg["deepl"]["api_key"].strip()
    if not key:
        raise GeminiError("000", "DeepL API key is not set")
    body = {"text": texts, "target_lang": DEEPL_TARGET.get(target_code, target_code.upper())}
    src = DEEPL_SOURCE.get((source_name or "").lower())
    if src:
        body["source_lang"] = src
    # Global formality (vykání/tykání). 'prefer_*' is ignored by DeepL for languages
    # that don't support formality, so it never errors.
    _f = (cfg.get("translation") or {}).get("formality", "auto")
    if _f == "formal":
        body["formality"] = "prefer_more"
    elif _f == "informal":
        body["formality"] = "prefer_less"
    try:
        r = requests.post(f"{_deepl_base(key)}/v2/translate", json=body,
                          timeout=cfg["translation"].get("api_timeout", 1200),
                          headers={"Authorization": f"DeepL-Auth-Key {key}",
                                   "Content-Type": "application/json"})
    except requests.RequestException as e:
        raise GeminiError("000", f"network error: {e}") from e
    if r.status_code != 200:
        try:
            err = r.json().get("message", r.text[:300])
        except ValueError:
            err = r.text[:300]
        raise GeminiError(str(r.status_code), f"HTTP {r.status_code}: {err}")
    return [t.get("text", "") for t in r.json().get("translations", [])]


# ── LibreTranslate (open-source / self-hostable MT) ──────────────────────────
LIBRE_SOURCE = {
    "english": "en", "czech": "cs", "french": "fr", "german": "de", "spanish": "es",
    "italian": "it", "portuguese": "pt", "polish": "pl", "dutch": "nl", "russian": "ru",
}


def libretranslate_languages(base_url, api_key=""):
    """Languages a LibreTranslate server supports (also validates the URL/key)."""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("base URL is required")
    params = {"api_key": api_key.strip()} if api_key and api_key.strip() else {}
    r = requests.get(f"{base}/languages", params=params, timeout=10)
    r.raise_for_status()
    return [m.get("code") for m in r.json() if isinstance(m, dict) and m.get("code")]


def _libretranslate_translate(texts, target_code, source_name, cfg):
    """Translate a list of strings via LibreTranslate; same-length, same-order list."""
    base = (cfg["libretranslate"].get("base_url") or "").strip().rstrip("/")
    if not base:
        raise GeminiError("000", "LibreTranslate base URL is not set")
    body = {"q": texts, "source": LIBRE_SOURCE.get((source_name or "").lower(), "auto"),
            "target": target_code, "format": "text"}
    key = (cfg["libretranslate"].get("api_key") or "").strip()
    if key:
        body["api_key"] = key
    try:
        r = requests.post(f"{base}/translate", json=body,
                          timeout=cfg["translation"].get("api_timeout", 1200),
                          headers={"Content-Type": "application/json"})
    except requests.RequestException as e:
        raise GeminiError("000", f"network error: {e}") from e
    if r.status_code != 200:
        try:
            err = r.json().get("error", r.text[:300])
        except ValueError:
            err = r.text[:300]
        raise GeminiError(str(r.status_code), f"HTTP {r.status_code}: {err}")
    tr = r.json().get("translatedText", [])
    return [tr] if isinstance(tr, str) else tr


# ── More MT engines (Google, Azure, Yandex, Cloudflare m2m100, keyless GTranslate) ──
def _mt_lang(name):
    """Source language name -> ISO-639-1 code, or None to let the engine auto-detect."""
    return LIBRE_SOURCE.get((name or "").lower())


def _http_err(r):
    try:
        j = r.json()
        e = j.get("error")
        msg = (e.get("message") if isinstance(e, dict) else e) or j.get("message") or r.text[:300]
    except ValueError:
        msg = r.text[:300]
    return f"HTTP {r.status_code}: {msg}"


def _google_translate(texts, target_code, source_name, cfg):
    """Google Cloud Translation v2 (official, API key)."""
    key = (cfg["google"].get("api_key") or "").strip()
    if not key:
        raise GeminiError("000", "Google API key is not set")
    body = {"q": texts, "target": target_code, "format": "text"}
    src = _mt_lang(source_name)
    if src:
        body["source"] = src
    try:
        r = requests.post("https://translation.googleapis.com/language/translate/v2",
                          params={"key": key}, json=body,
                          timeout=cfg["translation"].get("api_timeout", 1200))
    except requests.RequestException as e:
        raise GeminiError("000", f"network error: {e}") from e
    if r.status_code != 200:
        raise GeminiError(str(r.status_code), _http_err(r))
    return [t.get("translatedText", "") for t in r.json().get("data", {}).get("translations", [])]


def _azure_translate(texts, target_code, source_name, cfg):
    """Microsoft / Azure Translator (key + resource region)."""
    key = (cfg["azure"].get("api_key") or "").strip()
    if not key:
        raise GeminiError("000", "Azure Translator key is not set")
    params = {"api-version": "3.0", "to": target_code}
    src = _mt_lang(source_name)
    if src:
        params["from"] = src
    headers = {"Ocp-Apim-Subscription-Key": key, "Content-Type": "application/json"}
    region = (cfg["azure"].get("region") or "").strip()
    if region:
        headers["Ocp-Apim-Subscription-Region"] = region
    try:
        r = requests.post("https://api.cognitive.microsofttranslator.com/translate",
                          params=params, json=[{"Text": t} for t in texts], headers=headers,
                          timeout=cfg["translation"].get("api_timeout", 1200))
    except requests.RequestException as e:
        raise GeminiError("000", f"network error: {e}") from e
    if r.status_code != 200:
        raise GeminiError(str(r.status_code), _http_err(r))
    return ["".join(x.get("text", "") for x in item.get("translations", [])) for item in r.json()]


def _yandex_translate(texts, target_code, source_name, cfg):
    """Yandex Translate (API key + cloud folder id)."""
    key = (cfg["yandex"].get("api_key") or "").strip()
    if not key:
        raise GeminiError("000", "Yandex API key is not set")
    body = {"texts": texts, "targetLanguageCode": target_code}
    folder = (cfg["yandex"].get("folder_id") or "").strip()
    if folder:
        body["folderId"] = folder
    src = _mt_lang(source_name)
    if src:
        body["sourceLanguageCode"] = src
    try:
        r = requests.post("https://translate.api.cloud.yandex.net/translate/v2/translate",
                          json=body, headers={"Authorization": f"Api-Key {key}",
                                              "Content-Type": "application/json"},
                          timeout=cfg["translation"].get("api_timeout", 1200))
    except requests.RequestException as e:
        raise GeminiError("000", f"network error: {e}") from e
    if r.status_code != 200:
        raise GeminiError(str(r.status_code), _http_err(r))
    return [t.get("text", "") for t in r.json().get("translations", [])]


def _cf_m2m100_translate(texts, target_code, source_name, cfg):
    """Cloudflare Workers AI m2m100 — reuses the 'cloudflare' block's credentials.
    Takes one text per call (no batch array), so it issues one request per cue."""
    acct = (cfg["cloudflare"].get("account_id") or "").strip()
    key = (cfg["cloudflare"].get("api_key") or "").strip()
    if not (acct and key):
        raise GeminiError("000", "Set your Cloudflare account ID + token in the Cloudflare tab first")
    src = _mt_lang(source_name) or "en"
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/@cf/meta/m2m100-1.2b"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    out = []
    for t in texts:
        try:
            r = requests.post(url, json={"text": t, "source_lang": src, "target_lang": target_code},
                              headers=headers, timeout=cfg["translation"].get("api_timeout", 1200))
        except requests.RequestException as e:
            raise GeminiError("000", f"network error: {e}") from e
        if r.status_code != 200:
            raise GeminiError(str(r.status_code), _http_err(r))
        out.append(r.json().get("result", {}).get("translated_text", ""))
        _throttle("cf_m2m100", cfg)
    return out


def _gtranslate_free(texts, target_code, source_name, cfg):
    """Unofficial keyless Google endpoint (no auth). Low quality and may rate-limit —
    a best-effort 'works without signing up' option. One request per cue."""
    src = _mt_lang(source_name) or "auto"
    out = []
    for t in texts:
        try:
            r = requests.get("https://translate.googleapis.com/translate_a/single",
                             params={"client": "gtx", "sl": src, "tl": target_code, "dt": "t", "q": t},
                             timeout=cfg["translation"].get("api_timeout", 1200))
        except requests.RequestException as e:
            raise GeminiError("000", f"network error: {e}") from e
        if r.status_code != 200:
            raise GeminiError(str(r.status_code), _http_err(r))
        seg = r.json()[0] or []
        out.append("".join(s[0] for s in seg if s and s[0]))
        _throttle("gtranslate_free", cfg)
    return out


def _throttle(provider, cfg):
    """Optional self-throttle for rate-limited engines. Sleeps the configured
    milliseconds between requests; 0/missing = no delay (the default)."""
    ms = (cfg.get("provider_throttle") or {}).get(provider, 0)
    try:
        ms = int(ms)
    except (TypeError, ValueError):
        ms = 0
    if ms > 0:
        time.sleep(ms / 1000.0)


def _mymemory_translate(texts, target_code, source_name, cfg):
    """MyMemory — free, keyless translation API with broad language coverage
    (optional email raises the daily quota). One request per cue; modest quality —
    a no-signup option alongside Google-free."""
    src = _mt_lang(source_name) or "en"
    email = (cfg.get("mymemory", {}).get("email") or "").strip()
    out = []
    for t in texts:
        if not t.strip():
            out.append(t)
            continue
        params = {"q": t, "langpair": f"{src}|{target_code}"}
        if email:
            params["de"] = email
        try:
            r = requests.get("https://api.mymemory.translated.net/get", params=params,
                             timeout=cfg["translation"].get("api_timeout", 1200))
        except requests.RequestException as e:
            raise GeminiError("000", f"network error: {e}") from e
        if r.status_code != 200:
            raise GeminiError(str(r.status_code), _http_err(r))
        d = r.json()
        txt = (d.get("responseData") or {}).get("translatedText", "") or ""
        if str(d.get("responseStatus")) != "200" or txt.upper().startswith(
                ("MYMEMORY WARNING", "PLEASE SELECT", "INVALID")):
            raise GeminiError("429", (txt[:200] or "MyMemory quota/request error"))
        out.append(txt)
        _throttle("mymemory", cfg)
    return out


# Per-engine batch size + translate fn for the MT path.
_MT_ENGINES = {
    "deepl": (50, _deepl_translate),
    "libretranslate": (25, _libretranslate_translate),
    "google": (100, _google_translate),
    "azure": (50, _azure_translate),
    "yandex": (50, _yandex_translate),
    "cf_m2m100": (50, _cf_m2m100_translate),
    "gtranslate_free": (20, _gtranslate_free),
    "mymemory": (20, _mymemory_translate),
}


def mt_probe(provider, cfg):
    """Translate a one-word probe ('OK') to validate an MT engine's credentials.
    Returns the translated string."""
    _, fn = _MT_ENGINES[provider]
    out = fn(["OK"], cfg["languages"]["target"]["code"], "English", cfg)
    return out[0] if out else ""


def mt_translate_chunk(provider, srt_path, src_lang, tgt_lang, cfg):
    """Translate an SRT chunk with a dedicated MT engine (DeepL, LibreTranslate…).
    Parses the cues, sends their text as batches, and rebuilds an SRT with the same
    numbers/timecodes — so _translate_all's count-matching accept logic is unchanged."""
    batch, translate_fn = _MT_ENGINES[provider]
    entries = parse_srt(srt_path)
    texts = ["\n".join(t) for _, _, t in entries]
    target_code = cfg["languages"]["target"]["code"]
    log.info("%s -> %s entries (target %s)", provider, len(entries), target_code)
    out = []
    for i in range(0, len(texts), batch):
        out.extend(translate_fn(texts[i:i + batch], target_code, src_lang, cfg))
    if len(out) != len(entries):
        raise GeminiError("000", f"{provider} returned {len(out)} of {len(entries)} translations")
    parts = [f"{num}\n{tc}\n{(tr or '').strip()}\n" for (num, tc, _), tr in zip(entries, out)]
    return "\n".join(parts), "stop"


# Editable per-LLM-provider style/instruction template (Settings → each provider).
# Variables {source_language} {target_language} {formality} {glossary} are filled in
# at translation time. The CRITICAL FORMATTING RULES below are always appended and
# are NOT user-editable, so a custom prompt can never corrupt the SRT structure.
DEFAULT_LLM_PROMPT = (
    "Translate subtitles from {source_language} to {target_language}.\n"
    "Use natural, conversational language as spoken in movies and TV shows.\n"
    "Preserve character personality, emotions, and informal speech.\n"
    "Adapt idioms and slang naturally for the target language.\n"
    "{formality}\n"
    "{glossary}"
)
_LOCKED_RULES = (
    "\n\nCRITICAL FORMATTING RULES - never violate:\n"
    "- Return ONLY raw SRT. No explanation, no markdown, no code fences.\n"
    "- NEVER skip, merge, split or reorder any subtitle entry.\n"
    "- Each entry's text must translate only that entry's source text. When a sentence\n"
    "  continues into the next entry, keep each part in its own entry, even if the word\n"
    "  order becomes slightly less natural. Never move words into a neighbouring entry.\n"
    "- Keep every NUMBER line unchanged.\n"
    "- Keep every TIMECODE line unchanged, character for character.\n"
    "- Keep every blank separator line unchanged.\n"
    "- Translate ONLY the text/dialogue lines.\n"
    "- Output must have EXACTLY the same number of entries as input.\n\n"
)
_FORMALITY_LLM = {
    "auto": ("Use informal address between characters by default; switch to formal only "
             "when clearly required by social context, hierarchy, or narrative intent."),
    "formal": "Use formal, polite address (e.g. Czech vykání) consistently throughout.",
    "informal": "Use informal, familiar address (e.g. Czech tykání) consistently throughout.",
}


def _render_glossary(text):
    """Turn a 'term = translation' (one per line; '=', '->' or '=>' accepted) block
    into a single instruction line, or '' if empty."""
    pairs = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        sep = next((s for s in ("=>", "->", "=") if s in line), None)
        if not sep:
            continue
        a, b = (x.strip() for x in line.split(sep, 1))
        if a and b:
            pairs.append(f"{a} → {b}")
    if not pairs:
        return ""
    return "Always use these exact, consistent translations for these terms: " + "; ".join(pairs) + "."


def _translation_prompt(srt_content, src_lang, tgt_lang, cfg=None, provider=""):
    cfg = cfg or {}
    pcfg = cfg.get(provider) or {}
    tmpl = (pcfg.get("prompt") or "").strip() or DEFAULT_LLM_PROMPT
    formality = (cfg.get("translation") or {}).get("formality", "auto")
    repl = {
        "{source_language}": src_lang,
        "{target_language}": tgt_lang,
        "{formality}": _FORMALITY_LLM.get(formality, _FORMALITY_LLM["auto"]),
        "{glossary}": _render_glossary(pcfg.get("glossary")),
    }
    body = tmpl
    for k, v in repl.items():
        body = body.replace(k, v)
    # Drop blank lines a removed {glossary}/{formality} may have left, then lock + SRT.
    body = "\n".join(ln for ln in body.splitlines() if ln.strip() != "").rstrip()
    return body + _LOCKED_RULES + f"SRT to translate:\n\n{srt_content}"


def _complete(provider, model, prompt, cfg, max_tokens=None):
    """Raw text generation for a provider. Returns (text, finish_reason). Raises
    GeminiError (the fallback reacts to its http_code)."""
    if provider in MT_PROVIDERS:
        raise GeminiError("000", f"{provider} is a translation engine, not a text model")
    timeout = cfg["translation"].get("api_timeout", 1200)
    if max_tokens is None:
        max_tokens = cfg["translation"].get("max_output_tokens", 65536)

    if provider in ("openrouter", "openai_compat", "cloudflare"):
        # All speak the OpenAI /chat/completions shape; only base_url + headers differ.
        if provider == "openrouter":
            base = "https://openrouter.ai/api/v1"
            key = cfg["openrouter"]["api_key"]
            extra = {"HTTP-Referer": "https://github.com/trelowney/translaitarr2",
                     "X-Title": "translAItarr2"}
        elif provider == "cloudflare":
            acct = (cfg["cloudflare"].get("account_id") or "").strip()
            if not acct:
                raise GeminiError("000", "Cloudflare account ID is not set")
            base = cloudflare_base(acct)
            key = cfg["cloudflare"].get("api_key", "")
            extra = {}
        else:
            base = normalize_openai_base(cfg["openai_compat"].get("base_url"))
            key = cfg["openai_compat"].get("api_key", "")
            extra = {}
            if not base:
                raise GeminiError("000", "OpenAI-compatible base URL is not set")
        # Unlike Gemini (where maxOutputTokens is separate from the context window),
        # many OpenAI-style endpoints share one context budget for input+output, so
        # asking for the full 65536-token output overflows the window. Cap the output
        # to comfortably hold a subtitle batch; truncation is handled by the
        # MAX_TOKENS retry path, the same as Gemini.
        max_tokens = min(max_tokens, 16384)
        body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.25, "max_tokens": max_tokens}
        headers = {"Content-Type": "application/json", **extra}
        if key:  # local servers (Ollama/LM Studio) usually need no auth
            headers["Authorization"] = f"Bearer {key}"
        try:
            r = requests.post(f"{base}/chat/completions", json=body, timeout=timeout, headers=headers)
        except requests.RequestException as e:
            raise GeminiError("000", f"network error: {e}") from e
        if r.status_code != 200:
            try:
                err = r.json().get("error", {}).get("message", r.text[:300])
            except ValueError:
                err = r.text[:300]
            raise GeminiError(str(r.status_code), f"HTTP {r.status_code}: {err}")
        ch = (r.json().get("choices") or [{}])[0]
        finish = "MAX_TOKENS" if ch.get("finish_reason") == "length" else ch.get("finish_reason", "?")
        return (ch.get("message") or {}).get("content", ""), finish

    if provider == "anthropic":
        # Native Anthropic Messages API — its own request shape, not OpenAI.
        base = (cfg["anthropic"].get("base_url") or "https://api.anthropic.com").rstrip("/")
        key = cfg["anthropic"].get("api_key", "")
        max_tokens = min(max_tokens, 16384)  # also keeps non-streaming under the timeout
        # No temperature: Opus 4.7/4.8 reject sampling params; the default is fine for subtitles.
        body = {"model": model, "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}]}
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01",
                   "Content-Type": "application/json"}
        try:
            r = requests.post(f"{base}/v1/messages", json=body, timeout=timeout, headers=headers)
        except requests.RequestException as e:
            raise GeminiError("000", f"network error: {e}") from e
        if r.status_code != 200:
            try:
                err = r.json().get("error", {}).get("message", r.text[:300])
            except ValueError:
                err = r.text[:300]
            raise GeminiError(str(r.status_code), f"HTTP {r.status_code}: {err}")
        data = r.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        finish = "MAX_TOKENS" if data.get("stop_reason") == "max_tokens" else data.get("stop_reason", "?")
        return text, finish

    # gemini (default)
    key = cfg["gemini"]["api_key"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.25, "maxOutputTokens": max_tokens}}
    try:
        r = requests.post(url, json=body, timeout=timeout,
                          headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    except requests.RequestException as e:
        raise GeminiError("000", f"network error: {e}") from e
    if r.status_code != 200:
        try:
            err = r.json().get("error", {}).get("message", r.text[:300])
        except ValueError:
            err = r.text[:300]
        raise GeminiError(str(r.status_code), f"HTTP {r.status_code}: {err}")
    cand = (r.json().get("candidates") or [{}])[0]
    finish = cand.get("finishReason", "?")
    return (cand.get("content", {}).get("parts") or [{}])[0].get("text", ""), finish


def call_model_once(provider, model, srt_path, src_lang, tgt_lang, cfg):
    """Translate one SRT chunk with provider+model. Returns (clean_srt, finish)."""
    with open(srt_path, encoding="utf-8") as f:
        srt_content = f.read()
    prompt = _translation_prompt(srt_content, src_lang, tgt_lang, cfg, provider)
    log.info("%s -> %s: %s entries", provider, model, count_entries(srt_path))
    t0 = time.time()
    text, finish = _complete(provider, model, prompt, cfg)
    log.info("%s <- finish=%s in %.1fs", provider, finish, time.time() - t0)
    if finish == "MAX_TOKENS":
        log.warning("MAX_TOKENS — output truncated, will retry missing entries")
    if not text:
        raise GeminiError("000", "empty response")
    clean = re.sub(r"^```[^\n]*\n?|```$", "", text, flags=re.MULTILINE)
    m = re.search(r"^\d+\r?\n\d{2}:\d{2}:\d{2},\d{3}", clean, re.MULTILINE)
    if m:
        clean = clean[m.start():]
    return clean, finish


PROVIDERS = ("gemini", "openrouter", "openai_compat", "anthropic", "cloudflare",
             "deepl", "libretranslate", "google", "azure", "yandex",
             "cf_m2m100", "gtranslate_free", "mymemory")
# Dedicated machine-translation engines (not LLMs): translate text segments, no
# prompt/model list. Routed through mt_translate_chunk instead of _complete.
MT_PROVIDERS = ("deepl", "libretranslate", "google", "azure", "yandex",
                "cf_m2m100", "gtranslate_free", "mymemory")
RETRIABLE = ("500", "502", "503", "504", "429", "000", "401", "402")


def provider_configured(cfg, p):
    """True if provider p has enough credentials/config to actually translate."""
    g = cfg.get(p, {})
    if p in ("gtranslate_free", "mymemory"):
        return True
    if p == "cf_m2m100":
        return bool(cfg["cloudflare"].get("account_id") and cfg["cloudflare"].get("api_key"))
    if p in ("deepl", "google", "azure", "yandex"):
        return bool(g.get("api_key"))
    if p == "libretranslate":
        return bool(g.get("base_url"))
    if p == "openai_compat":
        return bool(g.get("base_url") and g.get("models"))
    if p == "cloudflare":
        return bool(g.get("account_id") and g.get("api_key") and g.get("models"))
    # gemini, openrouter, anthropic — need an API key and at least one model
    return bool(g.get("api_key") and g.get("models"))


def provider_is_enabled(cfg, p):
    """Whether provider p is offered in the per-job picker / shown in Settings.
    Missing entry defaults to True, so unconfigured/older setups are unchanged."""
    return cfg.get("provider_enabled", {}).get(p, True)


def configured_providers(cfg):
    """Providers ready to translate AND enabled (for the per-job picker)."""
    return [p for p in PROVIDERS if provider_configured(cfg, p) and provider_is_enabled(cfg, p)]


def provider_chain(cfg):
    """Ordered [(provider, models, default_limit, per_model_limits)] from the ai
    priority slots. Falls back to gemini if nothing is configured (back-compat)."""
    ai = cfg.get("ai", {})
    chain, seen = [], set()
    for slot in ("primary", "secondary", "tertiary"):
        p = ai.get(slot, "none")
        if p in seen:
            continue
        if p in MT_PROVIDERS:  # MT engines have no model list — configured by key/URL
            if p == "cf_m2m100":  # reuses the cloudflare block's credentials
                configured = cfg["cloudflare"].get("account_id") and cfg["cloudflare"].get("api_key")
            elif p in ("gtranslate_free", "mymemory"):  # keyless — always available once selected
                configured = True
            else:
                configured = cfg.get(p, {}).get("api_key") or cfg.get(p, {}).get("base_url")
            if configured:
                chain.append((p, [p], 10 ** 9, {}))  # char-limited, not request-limited
                seen.add(p)
        elif p in PROVIDERS and cfg.get(p, {}).get("models"):
            chain.append((p, cfg[p]["models"], cfg["limits"].get("max_daily_per_model", 18),
                          cfg[p].get("model_daily_limit", {})))
            seen.add(p)
    if not chain and cfg.get("gemini", {}).get("models"):
        chain.append(("gemini", cfg["gemini"]["models"], cfg["limits"].get("max_daily_per_model", 18),
                      cfg["gemini"].get("model_daily_limit", {})))
    return chain


def call_with_fallback(srt_path, src_lang, tgt_lang, cfg, usage, fails):
    """Try providers in priority order, each model in turn; skip models at their
    daily limit, fall back on 5xx/429/auth errors. Mutates usage and fails."""
    chain = provider_chain(cfg)
    first = chain[0][1][0] if chain and chain[0][1] else None
    last_err = None
    for provider, models, default_limit, per_model in chain:
        for model in models:
            limit = per_model.get(model, default_limit)
            if usage.get(model, 0) >= limit:
                log.info("Model %s at daily limit (%s) — skipping", model, limit)
                continue
            try:
                if provider in MT_PROVIDERS:
                    text, finish = mt_translate_chunk(provider, srt_path, src_lang, tgt_lang, cfg)
                else:
                    text, finish = call_model_once(provider, model, srt_path, src_lang, tgt_lang, cfg)
                usage[model] = usage.get(model, 0) + 1
                if model != first:
                    log.info("Fallback to %s/%s", provider, model)
                return text, model, finish
            except GeminiError as e:
                last_err = e
                if e.http_code in RETRIABLE:
                    fails[model] = fails.get(model, 0) + 1
                    log.warning("%s/%s unavailable (%s), trying next", provider, model, e.http_code)
                    continue
                raise
    raise AllModelsExhaustedError(f"All providers/models unavailable. Last error: {last_err}")


# ── Adaptive batch translation ────────────────────────────────────────────────

def _batch_cap(provider, model, cfg):
    overrides = cfg.get(provider, {}).get("model_batch", {})
    return overrides.get(model) or cfg["translation"].get("batch_size", 250)


def _dedup_echoed_lines(lines):
    """Some models echo a whole wrapped sentence onto each display line of a
    multi-line source cue, producing N byte-identical lines (e.g. the full
    Czech sentence repeated on both lines of a two-line cue). Collapse that to
    a single copy.

    Fires ONLY when every non-empty line is byte-for-byte identical, so an
    intentional near-repeat in dialogue ('Forgot it? / Forgot it') — which
    differs by punctuation or case — is deliberately left untouched."""
    stripped = [ln for ln in lines if ln.strip()]
    if len(stripped) > 1 and len(set(stripped)) == 1:
        return [stripped[0]]
    return lines


def _quality_ok(batch, returned):
    """False when >40% of long (>15 char) entries came back identical to source."""
    long_total = sum(1 for _, _, t in batch if len(" ".join(t)) > 15)
    if long_total == 0:
        return True
    long_same = sum(
        1 for (_, _, s_txt), (_, _, r_txt) in zip(batch, returned)
        if len(" ".join(s_txt)) > 15
        and " ".join(s_txt).strip().lower() == " ".join(r_txt).strip().lower()
    )
    if long_same / long_total > 0.4:
        log.warning("Quality check: %.0f%% of long entries untranslated — smaller batch",
                    100 * long_same / long_total)
        return False
    return True


def _translate_all(srt_path, src_lang, tgt_lang, cfg, tmp, usage, fails):
    """Translate in adaptive chunks. Returns (trl_map, last_model, src_entries, model_calls)."""
    src_entries = parse_srt(srt_path)
    trl_map, model_calls = {}, {}
    used_model = None
    remaining = list(src_entries)
    chain = provider_chain(cfg)
    if chain and chain[0][1]:
        batch_cap = _batch_cap(chain[0][0], chain[0][1][0], cfg)
        preferred = chain[0][1][0]
    else:
        preferred, batch_cap = None, cfg["translation"].get("batch_size", 250)
    log.info("Batch cap: %s (preferred: %s)", batch_cap, preferred)
    send_count = min(len(remaining), batch_cap)
    max_attempts = max(30, len(src_entries) // 50 * 2)
    attempt = 0

    while remaining:
        attempt += 1
        if attempt > max_attempts:
            log.warning("%s entries untranslated after %s attempts, giving up", len(remaining), max_attempts)
            break

        batch = remaining[:send_count]
        chunk_path = os.path.join(tmp, f"attempt_{attempt}.srt")
        with open(chunk_path, "w", encoding="utf-8") as f:
            for num, tc, text in batch:
                f.write(f"{num}\n{tc}\n" + "\n".join(text) + "\n\n")
        if attempt > 1:
            log.info("Retry %s: %s entries", attempt, len(batch))

        try:
            translated_text, model, finish = call_with_fallback(chunk_path, src_lang, tgt_lang, cfg, usage, fails)
        except (GeminiError, AllModelsExhaustedError) as e:
            log.warning("Attempt %s: all models failed (%s) — halving batch", attempt, e)
            send_count = max(50, len(batch) // 2)
            time.sleep(35)  # respect free-tier RPM cooldown
            continue
        used_model = model
        model_calls[model] = model_calls.get(model, 0) + 1

        trl_path = os.path.join(tmp, f"trl_{attempt}.srt")
        with open(trl_path, "w", encoding="utf-8") as f:
            f.write(translated_text)

        prev_remaining = len(remaining)
        returned = parse_srt(trl_path)
        accepted = False

        if len(returned) == len(batch):
            if _quality_ok(batch, returned):
                for (src_num, _, _), (_, _, r_text) in zip(batch, returned):
                    if r_text:
                        trl_map[src_num] = _dedup_echoed_lines(r_text)
                accepted = True
        elif finish == "MAX_TOKENS":
            log.info("MAX_TOKENS: %s/%s entries via number matching", len(returned), len(batch))
            for r_num, _, r_text in returned:
                if r_text:
                    trl_map[r_num] = _dedup_echoed_lines(r_text)
            accepted = True
        else:
            log.warning("Attempt %s: count mismatch (sent %s, got %s) finish=%s — discarding",
                        attempt, len(batch), len(returned), finish)

        remaining = [(num, tc, text) for num, tc, text in remaining if num not in trl_map]
        newly_done = prev_remaining - len(remaining)
        if remaining:
            if not accepted or newly_done < len(batch) * 0.8:
                send_count = max(50, min(len(batch) // 2, batch_cap))
            else:
                send_count = min(len(remaining), batch_cap)
            log.info("After attempt %s: %s entries still missing", attempt, len(remaining))

    return trl_map, used_model, src_entries, model_calls


# ── Shift repair ──────────────────────────────────────────────────────────────
# An LLM sometimes moves the end of a sentence into the next entry (word order differs
# between languages) and then splits a later entry to keep the count right. The count
# check passes, but every line in between shows one subtitle early or late. These
# helpers find such runs by comparing each translated line with its own source line and
# with the neighbouring ones, and translate just that stretch again.

_NAME_STOP = {"Okay", "Yeah", "What", "This", "That", "There", "They", "Then", "When",
              "Well", "Just", "Look", "Come", "Please", "Sorry", "Thank", "Thanks", "Wait"}


def _plain(text):
    return re.sub(r"<[^>]+>|\{[^}]*\}|\[[^\]]*\]|\([^)]*\)|♪", "", text).strip()


def _ends_punctuated(texts):
    """Share of lines that end with punctuation (some replies come back without it)."""
    return sum(bool(re.search(r"[.!?…,:;\"“”'-]\W*$", t)) for t in texts) / len(texts)


def _cue_features(text):
    s = _plain(text)
    return {
        "n": len(re.sub(r"\W", "", s)),
        "q": any(c in s for c in "?？؟"),
        "end": s.rstrip().endswith(("...", "…")),
        "start": s.lstrip("- ").startswith(("...", "…")),
        "names": [w for w in re.findall(r"(?<![.!?\n-]\s)(?<!^)\b([^\W\d_]{4,})", s)
                  if w[0].isupper() and w[1:].islower() and w not in _NAME_STOP],
        "words": re.findall(r"\w+", s),
    }


def _align_cost(src, trl):
    """How badly a translated line fits a source line (0 = plausible match)."""
    a, b = _cue_features(src), _cue_features(trl)
    cost = abs(math.log((b["n"] + 4) / (a["n"] + 4)))
    cost += 1.0 * (a["q"] != b["q"]) + 0.6 * (a["end"] != b["end"]) + 0.6 * (a["start"] != b["start"])
    if any(not any(w.startswith(nm[:4]) for w in b["words"]) for nm in a["names"]):
        cost += 0.5
    return cost


def _scan_shifts(src_texts, trl_texts, width, ratio, floor):
    n = len(trl_texts)
    bad = set()
    for i in range(1, n - width):
        here = sum(_align_cost(src_texts[j], trl_texts[j]) for j in range(i, i + width))
        if here / width < floor:
            continue
        ahead = sum(_align_cost(src_texts[j + 1], trl_texts[j]) for j in range(i, min(i + width, n - 1)))
        behind = sum(_align_cost(src_texts[j - 1], trl_texts[j]) for j in range(i, i + width))
        if min(ahead, behind) < ratio * here:
            bad.update(range(i, i + width))
    return bad


def find_shifted_windows(src_texts, trl_texts):
    """Index ranges [(start, end)] where the translation reads like the source one
    line earlier or later. Three signals: a longer run that fits the neighbouring
    lines better, a short run that fits them much better, and the same (non-trivial)
    translated line twice in a row where the source lines differ — the model filling
    the gap it made by merging. Tuned on real shifted films with no hits on clean ones."""
    bad = _scan_shifts(src_texts, trl_texts, 5, 0.55, 0.7)
    bad |= _scan_shifts(src_texts, trl_texts, 3, 0.4, 0.9)
    for j in range(len(trl_texts) - 1):
        a, b = _plain(trl_texts[j]), _plain(trl_texts[j + 1])
        if len(a) >= 12 and a == b and difflib.SequenceMatcher(
                None, _plain(src_texts[j]).lower(), _plain(src_texts[j + 1]).lower()).ratio() < 0.6:
            bad.update((j, j + 1))
    return _ranges(bad)


# Back-translation ("meaning check"): the surface signals above miss a shift when the
# moved lines have similar length and no question marks or names. Translating the result
# back to the source language shows which source line each translated line really says.
# Engine per setting: the keyless Google endpoint or the AI providers. Translation quality
# barely matters here, only shared words count.
_ISO2 = {"eng": "en", "cze": "cs", "ces": "cs", "slo": "sk", "slk": "sk", "fre": "fr", "fra": "fr",
         "ger": "de", "deu": "de", "spa": "es", "ita": "it", "por": "pt", "pol": "pl", "dut": "nl",
         "nld": "nl", "rus": "ru", "ukr": "uk", "hun": "hu", "rum": "ro", "ron": "ro", "bul": "bg",
         "hrv": "hr", "srp": "sr", "slv": "sl", "gre": "el", "ell": "el", "tur": "tr", "swe": "sv",
         "dan": "da", "nor": "no", "nob": "no", "fin": "fi", "est": "et", "lav": "lv", "lit": "lt",
         "heb": "iw", "ara": "ar", "per": "fa", "fas": "fa", "hin": "hi", "tha": "th", "vie": "vi",
         "ind": "id", "may": "ms", "msa": "ms", "fil": "tl", "tgl": "tl", "jpn": "ja", "kor": "ko",
         "chi": "zh-CN", "zho": "zh-CN"}
_NO_SPACES = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\u0e00-\u0e7f]")
_bt_blocked_until = 0.0


def _google_code(code):
    """Language code (ISO 639-1/2, optionally with a region) -> Google code, or None."""
    c = (code or "").strip()
    c = _ISO2.get(c.lower(), c)
    if c.lower().startswith("zh"):
        return "zh-TW" if c.lower() in ("zh-tw", "zh-hant", "zh-hk") else "zh-CN"
    c = re.split(r"[-_]", c)[0].lower()
    return c if c.isalpha() and 2 <= len(c) <= 3 else None


def _one_line(text):
    return re.sub(r"\s+", " ", _plain(text)).strip()


def _backtranslate(texts, from_code, to_code, cfg):
    """Translate texts with the free Google endpoint, many lines per request. Returns
    the list, or None when the check has to be skipped (unknown language, network
    error, rate limit). After a rate limit Google is left alone for an hour."""
    global _bt_blocked_until
    sl, tl = _google_code(from_code), _google_code(to_code)
    if not sl or not tl or sl == tl or time.time() < _bt_blocked_until:
        return None
    done, todo = {}, [t for t in dict.fromkeys(texts) if t]
    i = 0
    while i < len(todo):
        batch, size = [], 0
        while i + len(batch) < len(todo) and size + len(todo[i + len(batch)]) < 3500:
            size += len(todo[i + len(batch)]) + 1
            batch.append(todo[i + len(batch)])
        batch = batch or [todo[i][:3500]]
        try:
            r = requests.post("https://translate.googleapis.com/translate_a/single",
                              params={"client": "gtx", "sl": sl, "tl": tl, "dt": "t"},
                              data={"q": "\n".join(batch)}, timeout=30)
        except requests.RequestException as e:
            log.info("Meaning check: skipped — Google unreachable (%s)", e.__class__.__name__)
            return None
        if r.status_code == 429:
            _bt_blocked_until = time.time() + 3600
            log.info("Meaning check: skipped — Google is rate-limiting, next try in an hour")
            return None
        if r.status_code != 200:
            log.info("Meaning check: skipped — Google returned HTTP %s", r.status_code)
            return None
        try:
            lines = "".join(seg[0] for seg in (r.json()[0] or []) if seg and seg[0]).split("\n")
        except (ValueError, IndexError, TypeError):
            log.info("Meaning check: skipped — unexpected reply from Google")
            return None
        if len(lines) == len(batch):  # otherwise the lines can't be paired; leave them out
            done.update(zip(batch, lines))
        i += len(batch)
        time.sleep(1)
    return [done.get(t, "") for t in texts]


def _backtranslate_ai(texts, from_lang, to_lang, cfg, tmp, usage, fails, model_calls):
    """Translate texts back with the configured AI providers, a batch per request, using
    the same path (and daily limits) as translation. Lines of a batch that comes back
    with the wrong count are left empty. Returns None when nothing could be done."""
    if not provider_chain(cfg):
        return None
    out, ok = [""] * len(texts), False
    for k in range(0, len(texts), 250):
        part = texts[k:k + 250]
        path = os.path.join(tmp, f"back_{k}.srt")
        with open(path, "w", encoding="utf-8") as f:
            for i, t in enumerate(part, start=1):
                f.write(f"{i}\n{_ms_to_tc(i * 2000)} --> {_ms_to_tc(i * 2000 + 1500)}\n{t or '...'}\n\n")
        try:
            text, model, _ = call_with_fallback(path, from_lang, to_lang, cfg, usage, fails)
        except (GeminiError, AllModelsExhaustedError) as e:
            log.info("Meaning check: back-translation failed (%s)", e)
            continue
        model_calls[model] = model_calls.get(model, 0) + 1
        with open(path + ".out", "w", encoding="utf-8") as f:
            f.write(text)
        returned = parse_srt(path + ".out")
        if len(returned) == len(part):
            out[k:k + len(part)] = [_one_line("\n".join(t)) for _, _, t in returned]
            ok = True
    return out if ok else None


def _back(lines, mode, langs, cfg, tmp, usage, fails, model_calls):
    """Back-translate translated lines to the source language with the chosen engine."""
    src_code, tgt_code, src_lang, tgt_lang = langs
    if mode == "google":
        return _backtranslate(lines, tgt_code, src_code, cfg)
    if mode == "ai":
        return _backtranslate_ai(lines, tgt_lang, src_lang, cfg, tmp, usage, fails, model_calls)
    return None


def _meaning_tokens(text):
    s = text.casefold()
    if _NO_SPACES.search(s):  # no word spaces: compare character pairs
        chars = re.sub(r"\W", "", s)
        return {chars[k:k + 2] for k in range(len(chars) - 1)}
    return {w[:5] for w in re.findall(r"\w+", s) if len(w) >= 3 and not w.isdigit()}


def find_meaning_shifts(src_texts, back_texts, width=4, margin=0.6, min_lines=3, hits=2):
    """Ranges where back-translated lines match the neighbouring source line instead of
    their own. Words are weighted by how rare they are in this film's source lines, so
    no per-language stop-word list is needed."""
    src_tok = [_meaning_tokens(t) for t in src_texts]
    df = {}
    for toks in src_tok:
        for t in toks:
            df[t] = df.get(t, 0) + 1
    n = len(src_texts)
    idf = {t: math.log((n + 1) / (c + 1)) for t, c in df.items()}
    back_tok = [_meaning_tokens(t) for t in back_texts]

    def sim(a, b):
        if not a or not b:
            return None
        w = lambda toks: sum(idf.get(t, 5.0) for t in toks)
        d = min(w(a), w(b))
        return w(a & b) / d if d > 0 else None

    bad = set()
    for i in range(1, n - width):
        own = ahead = behind = 0.0
        counted = hit_a = hit_b = 0
        for j in range(i, i + width):
            o = sim(back_tok[j], src_tok[j])
            if o is None:
                continue
            a = (sim(back_tok[j], src_tok[j + 1]) if j + 1 < n else None) or 0
            b = sim(back_tok[j], src_tok[j - 1]) or 0
            own, ahead, behind, counted = own + o, ahead + a, behind + b, counted + 1
            hit_a += a >= 0.5 and a > o
            hit_b += b >= 0.5 and b > o
        if counted >= min_lines and max(ahead, behind) > own + margin and max(hit_a, hit_b) >= hits:
            bad.update(range(i, i + width))
    return _ranges(bad)


def _ranges(indices):
    out = []
    for j in sorted(indices):
        if out and j <= out[-1][1] + 2:
            out[-1][1] = j
        else:
            out.append([j, j])
    return [tuple(w) for w in out]


def _repair_shifts(src_entries, trl_map, src_lang, tgt_lang, cfg, tmp, usage, fails, model_calls,
                   src_code="", tgt_code=""):
    """Re-translate stretches that came back shifted by one line. A new version is
    kept only when it has the right count and no longer looks shifted."""
    nums = [num for num, _, _ in src_entries if num in trl_map]
    by_num = {num: (num, tc, text) for num, tc, text in src_entries}
    src_texts = ["\n".join(by_num[n][2]) for n in nums]
    trl_texts = ["\n".join(trl_map[n]) for n in nums]
    found = {j for a, b in find_shifted_windows(src_texts, trl_texts) for j in range(a, b + 1)}
    mode = cfg.get("translation", {}).get("meaning_check", "off")
    langs = (src_code, tgt_code, src_lang, tgt_lang)
    meaning = mode in ("google", "ai")
    if meaning:
        log.info("Meaning check: back-translating %s lines to compare with the source", len(trl_texts))
        back = _back([_one_line(t) for t in trl_texts], mode, langs, cfg, tmp, usage, fails, model_calls)
        meaning = back is not None
        if meaning:
            extra = find_meaning_shifts([_one_line(t) for t in src_texts], back)
            log.info("Meaning check: %s stretch(es) read like a neighbouring line", len(extra))
            found |= {j for a, b in extra for j in range(a, b + 1)}
    windows = _ranges(found)
    if not windows:
        return
    # Each stretch is sent with context on both sides: a short chunk loses who is
    # speaking (gender etc.). Stretches close together go as one chunk, up to a size
    # where the model starts drifting again. Retries use less context.
    cores = []
    for a, b in windows:
        if cores and a - 25 <= cores[-1][1] + 25 and b - cores[-1][0] + 50 <= 120:
            cores[-1][1] = b
        else:
            cores.append([a, b])
    log.info("Shift check: %s stretch(es) look shifted by a line — re-translating", len(cores))
    for k, (ca, cb) in enumerate(cores[:10]):
        fixed = False
        why = []  # one reason per rejected attempt, logged when the stretch is left as is
        for attempt, pad in enumerate((25, 12, 5), start=1):
            a, b = max(0, ca - pad), min(len(nums) - 1, cb + pad)
            part = [by_num[n] for n in nums[a:b + 1]]
            part_src = src_texts[a:b + 1]
            log.info("Shift check: re-translating lines %s–%s (%s), attempt %s/3", part[0][0], part[-1][0],
                     part[0][1].split(" --> ")[0], attempt)
            old_texts = ["\n".join(trl_map[n]) for n in nums[a:b + 1]]  # earlier fixes may overlap
            chunk_path = os.path.join(tmp, f"shift_{k}_{attempt}.srt")
            with open(chunk_path, "w", encoding="utf-8") as f:
                for num, tc, text in part:
                    f.write(f"{num}\n{tc}\n" + "\n".join(text) + "\n\n")
            try:
                text, model, _ = call_with_fallback(chunk_path, src_lang, tgt_lang, cfg, usage, fails)
            except (GeminiError, AllModelsExhaustedError) as e:
                log.warning("Shift check: re-translation failed (%s)", e)
                why.append(f"{attempt}: request failed")
                break
            model_calls[model] = model_calls.get(model, 0) + 1
            out_path = chunk_path.replace(".srt", ".out.srt")
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(text)
            returned = parse_srt(out_path)
            if len(returned) != len(part):
                why.append(f"{attempt}: got {len(returned)} of {len(part)} lines")
                continue
            new_texts = ["\n".join(t) for _, _, t in returned]
            old_cost = sum(_align_cost(s, t) for s, t in zip(part_src, old_texts))
            new_cost = sum(_align_cost(s, t) for s, t in zip(part_src, new_texts))
            # Don't trade a shift for a reply that dropped the end punctuation.
            ok = False
            if find_shifted_windows(part_src, new_texts):
                why.append(f"{attempt}: still shifted")
            elif _ends_punctuated(new_texts) < _ends_punctuated(old_texts) - 0.1:
                why.append(f"{attempt}: lost end punctuation")
            else:
                if meaning:
                    log.info("Shift check: back-translating the new version to check its meaning")
                back = (_back([_one_line(t) for t in new_texts], mode, langs, cfg, tmp, usage, fails, model_calls)
                        if meaning else None)
                if back is not None:  # judge by meaning when we can …
                    ok = not find_meaning_shifts([_one_line(t) for t in part_src], back)
                    if not ok:
                        why.append(f"{attempt}: still reads like a neighbouring line")
                else:                 # … otherwise the new lines must at least fit better
                    ok = new_cost < old_cost
                    if not ok:
                        why.append(f"{attempt}: fits no better than before")
            if ok:
                for (num, _, _), (_, _, r_text) in zip(part, returned):
                    if r_text:
                        trl_map[num] = _dedup_echoed_lines(r_text)
                fixed = True
                break
        log.info("Shift check: lines %s–%s (%s) %s", part[0][0], part[-1][0],
                 part[0][1].split(" --> ")[0],
                 "fixed" if fixed else "left as is" + (f" ({'; '.join(why)})" if why else ""))


# ── Credit line ───────────────────────────────────────────────────────────────

def _tc_to_ms(tc):
    h, m, s_ms = tc.split(":")
    s, ms = s_ms.split(",")
    return int(h) * 3600000 + int(m) * 60000 + int(s) * 1000 + int(ms)


def _ms_to_tc(ms):
    h = ms // 3600000; ms %= 3600000
    m = ms // 60000; ms %= 60000
    s = ms // 1000; ms %= 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def prepend_credit(srt_path, model):
    with open(srt_path, encoding="utf-8") as f:
        content = f.read()
    tcs = re.findall(r"^(\d{2}:\d{2}:\d{2},\d{3})\s+-->\s+(\d{2}:\d{2}:\d{2},\d{3})", content, re.MULTILINE)
    if not tcs:
        return
    pairs = [(_tc_to_ms(s), _tc_to_ms(e)) for s, e in tcs]
    slot = None
    first_start = pairs[0][0]
    if first_start >= 2500:
        cs, ce = max(200, first_start - 4000), first_start - 300
        if ce - cs >= 1500:
            slot = (cs, ce)
    if slot is None:
        for i in range(len(pairs) - 1):
            gs, ge = pairs[i][1], pairs[i + 1][0]
            if gs > 600000:
                break
            if ge - gs >= 3000:
                cs = gs + 200
                ce = min(ge - 300, cs + 4000)
                if ce - cs >= 1500:
                    slot = (cs, ce)
                    break
    if slot is None:
        return
    credit = (f"0\n{_ms_to_tc(slot[0])} --> {_ms_to_tc(slot[1])}\n"
              f"Translated by translAItarr2\n{model}\n\n")
    with open(srt_path, "w", encoding="utf-8") as f:
        f.write(credit + content)


# ── Main entry point ──────────────────────────────────────────────────────────

def translate_file(file_path, cfg, force=False, usage=None, fails=None):
    """Translate one video file's best source subtitle to the target language.

    Returns (outcome, model_calls). outcome is 'translated' or 'skipped:<reason>'.
    Raises RuntimeError on unrecoverable problems (no source, extraction failure) and
    media.VideoNotReady if the video was written to while its subtitles were being read.
    """
    usage = usage if usage is not None else {}
    fails = fails if fails is not None else {}
    target_code = cfg["languages"]["target"]["code"]
    target_lang = cfg["languages"]["target"]["name"]

    log.info("=" * 60)
    log.info("Processing: %s%s", file_path, " [FORCE]" if force else "")

    if force:
        # Re-translate regardless of skip rules; pick the best source directly.
        src = media.select_source(file_path, cfg)
        if src is None:
            raise RuntimeError("No source subtitle to translate from")
        src_kind, stream_idx, src_lang_code, src_path = src["kind"], src["index"], src["lang"], src["path"]
    else:
        info = media.classify(file_path, cfg)
        if not info["translatable"]:
            log.info("Skip: %s", info["reason"])
            return f"skipped:{info['reason']}", {}
        src_kind, stream_idx, src_lang_code, src_path = (
            info["src_kind"], info["src_index"], info["src_lang"], info.get("src_path"))

    ocr_needed = src_kind == "image"
    src_lang = LANG_NAMES.get(src_lang_code, src_lang_code.upper())
    where = " [PGS -> OCR]" if ocr_needed else (" [sidecar .srt]" if src_kind == "sidecar" else "")
    log.info("Source: %s, lang=%s (%s)%s",
             "external sidecar" if src_kind == "sidecar" else f"stream {stream_idx}",
             src_lang, src_lang_code, where)

    before = media.file_state(file_path) if src_kind != "sidecar" else None

    out_srt = Path(file_path).with_suffix("")  # strip extension
    out_srt = out_srt.parent / f"{Path(file_path).stem}.{target_code}.srt"

    with tempfile.TemporaryDirectory(prefix="translaitarr2_") as tmp:
        raw_srt = os.path.join(tmp, "raw.srt")
        if src_kind == "sidecar":
            shutil.copy2(src_path, raw_srt)
            log.info("Source sidecar: %s (%s entries)", os.path.basename(src_path), count_entries(raw_srt))
        elif ocr_needed:
            ocr_pgs_to_srt(file_path, stream_idx, src_lang_code, raw_srt, tmp)
        else:
            extract_subtitle(file_path, stream_idx, raw_srt)
        if before and media.file_state(file_path) != before:
            raise media.VideoNotReady("video changed while its subtitles were being read")
        strip_stray_indices(raw_srt)

        sdh = cfg.get("sdh", {})
        if any(sdh.get(k) for k in ("brackets", "parens", "music", "speaker", "uppercase")):
            clean_srt = os.path.join(tmp, "clean.srt")
            remove_sdh(raw_srt, clean_srt, sdh)
            srt_to_send = clean_srt
        else:
            srt_to_send = raw_srt

        val = cfg.get("validation", {})
        if val.get("enabled"):
            valid_srt = os.path.join(tmp, "valid.srt")
            validate_srt(srt_to_send, valid_srt, val)
            srt_to_send = valid_srt

        trl_map, used_model, src_entries, model_calls = _translate_all(
            srt_to_send, src_lang, target_lang, cfg, tmp, usage, fails)
        if used_model and used_model not in MT_PROVIDERS:
            _repair_shifts(src_entries, trl_map, src_lang, target_lang, cfg, tmp, usage, fails, model_calls,
                           src_code=src_lang_code, tgt_code=target_code)

        merged_srt = os.path.join(tmp, "merged.srt")
        missing = 0
        with open(merged_srt, "w", encoding="utf-8") as f:
            for num, tc, src_text in src_entries:
                text = trl_map.get(num)
                if not text:
                    text, missing = src_text, missing + 1
                f.write(f"{num}\n{tc}\n" + "\n".join(text) + "\n\n")
        total = len(src_entries)
        log.info("Merge: %s/%s fell back to source", missing, total)

        # Credit line is always added: "Translated by translAItarr2" + the model.
        prepend_credit(merged_srt, used_model or "AI")

        shutil.copy2(merged_srt, str(out_srt))

    log.info("Saved: %s (%s B)", out_srt, os.path.getsize(str(out_srt)))
    log.info("Done: %s/%s fell back, model=%s", missing, total, used_model)
    log.info("=" * 60)
    return "translated", model_calls


# ── Translation verification (semantic, model-judged) ────────────────────────

def _start_ms(tc):
    m = re.search(r"(\d{2}:\d{2}:\d{2},\d{3})", tc)
    return _tc_to_ms(m.group(1)) if m else -1


def _judge(prompt, cfg, usage):
    """One small completion over the provider chain (honouring daily limits) for the
    verification QA pass. Returns (text, model_calls)."""
    last = None
    for provider, models, default_limit, per_model in provider_chain(cfg):
        if provider in MT_PROVIDERS:  # MT engines can't act as an LLM judge
            continue
        for model in models:
            if usage.get(model, 0) >= per_model.get(model, default_limit):
                continue
            try:
                text, _ = _complete(provider, model, prompt, cfg, max_tokens=2048)
            except GeminiError as e:
                last = e
                if e.http_code in RETRIABLE:
                    continue
                raise
            usage[model] = usage.get(model, 0) + 1
            return text, {model: 1}
    raise AllModelsExhaustedError(f"verify: no model available ({last})")


def verify_translation(video_path, cfg, usage=None):
    """Check a finished translation by having the model judge meaning — it tolerates
    paraphrase (a round-trip is never word-for-word), flagging only genuinely wrong,
    untranslated or garbled lines. Returns (result, model_calls). result keys: ok,
    checked, leftover (untranslated source left in), bad (mistranslated samples),
    samples, note."""
    import media
    usage = usage if usage is not None else {}
    target_code = cfg["languages"]["target"]["code"]
    target_lang = cfg["languages"]["target"]["name"]

    cs_path = media.target_sidecar_path(video_path, target_code)
    if not os.path.exists(cs_path):
        return {"ok": False, "note": "no translation to verify"}, {}
    src = media.select_source(video_path, cfg)
    if src is None:
        return {"ok": False, "note": "no source to compare against"}, {}
    src_lang = LANG_NAMES.get(src["lang"], src["lang"].upper())
    log.info("Verify: checking the %s translation against the %s source", target_lang, src_lang)

    with tempfile.TemporaryDirectory(prefix="verify_") as tmp:
        src_srt = os.path.join(tmp, "src.srt")
        if src["kind"] == "sidecar":
            shutil.copy2(src["path"], src_srt)
        elif src["kind"] == "image":
            ocr_pgs_to_srt(video_path, src["index"], src["lang"], src_srt, tmp)
        else:
            extract_subtitle(video_path, src["index"], src_srt)

        src_map = {_start_ms(tc): " ".join(t).strip() for _, tc, t in parse_srt(src_srt)}
        aligned = []
        for _, tc, t in parse_srt(cs_path):
            en = src_map.get(_start_ms(tc))
            if en:
                aligned.append((en, " ".join(t).strip()))
        if not aligned:
            return {"ok": False, "note": "could not align subtitles by timecode"}, {}

        # Lines whose "translation" is identical to the source are prime suspects for
        # untranslated text — but also legitimately identical proper names ("Karl
        # Allen Gibbs"), so don't count them outright: feed them to the judge first
        # and let it decide. The rest of the sample is spread across the file.
        identical = [a for a in aligned if len(a[0]) > 15 and a[1].lower() == a[0].lower()]
        long_pairs = [a for a in aligned if len(a[0]) > 15]
        n = min(int(cfg["translation"].get("verify_samples", 8)), len(long_pairs))
        sample = list(identical[:n])
        rest = [a for a in long_pairs if a not in identical]
        need = n - len(sample)
        if need > 0 and rest:
            sample += [rest[i * len(rest) // need] for i in range(need)]

        model_calls, bad, flagged = {}, 0, []
        if sample:
            lines = "\n".join(f"{i}. SOURCE: {en}\n   TRANSLATION: {cs}"
                              for i, (en, cs) in enumerate(sample, 1))
            prompt = (
                f"You are a subtitle-translation QA reviewer. Each numbered pair has a "
                f"{src_lang} SOURCE line and its {target_lang} TRANSLATION.\n"
                f"Mark a translation BAD only if it is wrong in meaning, left untranslated "
                f"(still {src_lang}), empty, or garbled. Natural paraphrase, different word "
                f"order and style are GOOD — never flag those.\n"
                f"Reply with ONLY a JSON array of the numbers of the BAD ones, e.g. [2,5]. "
                f"If all are fine, reply [].\n\n{lines}"
            )
            try:
                text, model_calls = _judge(prompt, cfg, usage)
            except (GeminiError, AllModelsExhaustedError) as e:
                return {"ok": False, "checked": len(aligned),
                        "note": f"verification call failed: {e}"}, model_calls
            m = re.search(r"\[[\d,\s]*\]", text)
            try:
                bad_nums = set(json.loads(m.group(0))) if m else set()
            except ValueError:
                bad_nums = set()
            # Keep the actual flagged pairs so the UI can show *what* was dubious,
            # not just a count.
            flagged = [{"source": sample[i - 1][0], "translation": sample[i - 1][1]}
                       for i in sorted(bad_nums) if 1 <= i <= len(sample)]
            bad = len(flagged)

        ok = bad == 0
        log.info("Verify: %s aligned · %s identical-to-source · %s flagged of %s sampled -> %s",
                 len(aligned), len(identical), bad, len(sample), "OK" if ok else f"{bad} ISSUE(S)")
        for f in flagged:
            log.info("  flagged: %r -> %r", f["source"], f["translation"])
        return {"ok": ok, "checked": len(aligned), "identical": len(identical),
                "bad": bad, "samples": len(sample), "flagged": flagged}, model_calls
