"""Recover My Uploads (increments 1 & 2): authorized FETCH, STREAM DIAGNOSTICS,
STAGE, VERIFY, BEETS IMPORT, RETRY, and PLAYLIST COVERAGE REFRESH for a user's
own YouTube / SoundCloud uploads.

This reuses the guarded yt-dlp path (``ytdlp_guard.ytdlp_guarded_options`` with
its allowlist + public-IP/SSRF checks, unchanged) and adds a direct-URL /
creator entry point that the search-only album downloader does not have. It
stages authorized audio under ``DOWNLOADS_ROOT``, verifies audio integrity and
identity (AcoustID + MusicBrainz with safe singleton fallback for original
uploads), imports into Beets via ``beets_adapter.run_import`` without
overwriting existing library items, persists run state for retries, and updates
playlist coverage. It performs NO DRM circumvention and never treats ClearKey
laboratory observations as proof that Widevine streams can be decrypted.

Key decisions:

* Authorized access = the operator's ``YTDLP_COOKIE_FILE`` (Netscape format),
  referenced only by variable name / signature. Cookie *contents* are never
  read, logged, echoed or stored here.
* YouTube audio is kept in its ORIGINAL lossy container UNCHANGED (no transcode
  to FLAC); provenance records it as ``quality="lossy"`` / not-lossless.
* SoundCloud fetches the ORIGINAL uploaded file when the owner enabled
  downloads for that track, otherwise the best available stream. No netrc / no
  stored SoundCloud credentials for this feature.
* Diagnostic reports from external/lab stream probes are sanitized via
  ``sanitize_diagnostic_report`` so secret keys, cookies, and license payloads
  can never enter logs, sidecars, or persisted state.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat as _stat
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from backend.app_runtime import (
    AUDIO_EXT,
    MUSIC_ROOT,
    PLAYLIST_MANIFESTS_DIR,
    _norm,
    _redact_security_text,
    _s,
    validated_downloads_root,
)
from backend.audio_preferences import ffmpeg_file_input, inspect_audio_file
from backend.auth_service import _yt_auth_source_failed_message, _yt_bot_check_message
from backend.acquisition_service import _download_dest_under, _download_folder_segment
from backend.slskd import make_app_download_dir
from backend.beets_adapter import beets_adapter
from backend.ytdlp_guard import YtdlpTargetRejected, check_ytdlp_target, ytdlp_guarded_options
from backend.ytdlp_service import (
    _YtdlpJobLogger,
    _apply_ytdlp_cookie_auth,
    _configured_ytdlp_cookie_auths,
    _require_ytdlp_js_runtime,
    _usable_ytdlp_cookie_auths,
    _ytdlp_apply_source_network_options,
    _ytdlp_auth_smoke_check,
    _ytdlp_cookie_auth_rejection_key,
    _ytdlp_cookie_rejection_state,
    _ytdlp_cookie_signature,
    _ytdlp_js_runtime_options,
    _ytdlp_outtmpl,
    _ytdlp_remote_components,
)

# A staged file whose decoded duration is within this fraction of the probed
# metadata duration is accepted; outside it, it is treated as truncated/corrupt.
_RECOVER_DURATION_TOLERANCE = 0.15
# Small absolute slack for container-vs-stream rounding only. Kept well under a
# second so a sub-2s truncation of a short item cannot pass the gate (F9).
_RECOVER_DURATION_ABS_EPSILON = 0.5

# yt-dlp bestaudio / SoundCloud original can land in containers AUDIO_EXT does
# not list (notably bare .aac, .oga). Gate output discovery on this superset so
# a healthy original is never reported "no audio produced" (F10).
_RECOVER_AUDIO_EXT = frozenset(AUDIO_EXT) | {".aac", ".oga"}

# Codecs/containers that carry lossless audio. Anything else (mp3, aac, opus,
# vorbis, ...) is lossy even when it is the owner's "original" upload (F4).
_LOSSLESS_CODECS = frozenset({
    "flac", "alac", "wav", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le",
    "aiff", "ape", "wavpack", "wv", "tak", "tta", "dsd", "dsf", "dff",
})
_LOSSLESS_EXTS = frozenset({
    ".flac", ".alac", ".wav", ".aiff", ".aif", ".ape", ".wv", ".tak", ".tta",
    ".dsf", ".dff",
})
# Known lossy codecs. A known-lossy codec stays lossy even inside a
# lossless-looking container, so the DETECTED codec takes precedence over the
# extension in ``_codec_is_lossless`` (F-467-2).
_LOSSY_CODECS = frozenset({
    "mp3", "aac", "mp4a", "opus", "vorbis", "ac3", "eac3", "ac-3",
    "wma", "wmav1", "wmav2", "amr", "amr_nb", "amr_wb", "speex", "mp2",
    "gsm", "cook", "ra", "sipr", "atrac3", "qdm2",
})

# Containers Beets/MediaFile adds NO item from, even when the audio codec is
# itself importable. yt-dlp bestaudio commonly stages opus/vorbis inside a
# .webm (matroska) container; MediaFile skips it so the Beets import "completes
# without adding an item". Detected by the ACTUAL ffprobe container, not the
# extension, so a mislabeled .webm is still caught. The identical audio remuxed
# to its native container (.opus/.ogg/.m4a) imports fine.
_BEETS_UNIMPORTABLE_CONTAINERS = frozenset({"webm", "matroska"})
# Lossless-remux target container per audio codec (ffmpeg -c:a copy, no
# re-encode). Opus/Vorbis -> Ogg, AAC/ALAC -> MP4/M4A, etc.
_REMUX_TARGET_EXT = {
    "opus": ".opus",
    "vorbis": ".ogg",
    "aac": ".m4a",
    "alac": ".m4a",
    "mp3": ".mp3",
    "flac": ".flac",
}
# Marker in a converted copy's stem so it is distinguishable from the preserved
# original that shares its staged dir.
_RECOVER_CONVERTED_MARKER = ".beetsfix"
# A remux copies packets verbatim, so the converted duration must match the
# original almost exactly — a tighter band than the fetch integrity gate.
_RECOVER_CONVERT_DURATION_TOLERANCE = 0.05

# Provenance status vocabulary shared across probe, fetch, import, and Phase 3
# diagnostic report sanitization.
RECOVER_PROVENANCE_STATES = frozenset({
    "accessible",
    "auth-needed",
    "unsupported-format",
    "genuinely-DRM",
    "unavailable",
    "recovered",
    "imported",
})

# Allowed EME MediaKeyStatus values (W3C EME spec); never includes key IDs or key bytes.
_ALLOWED_EME_KEY_STATUSES = frozenset({
    "usable",
    "expired",
    "released",
    "output-restricted",
    "output-downscaled",
    "status-pending",
    "internal-error",
})

# Forbidden secret / cryptographic / credential field names stripped by
# sanitize_diagnostic_report (Phase 3 research compatibility).
_FORBIDDEN_DIAGNOSTIC_KEYS = frozenset({
    "key",
    "keys",
    "k",
    "kid",
    "kids",
    "kid_key_pair",
    "kid_key_pairs",
    "content_key",
    "content_keys",
    "session_key",
    "session_keys",
    "private_key",
    "device_private_key",
    "client_id_blob",
    "license",
    "license_payload",
    "license_request",
    "license_response",
    "raw_license",
    "pssh",
    "pssh_raw",
    "pssh_box",
    "init_data",
    "initdata",
    "cookie",
    "cookies",
    "set_cookie",
    "set-cookie",
    "authorization",
    "bearer",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "password",
    "recovered_keys",
    "decrypted_keys",
    "clearkeys",
})

# Finding F: depth + total-node budget for the recursive secret stripper. A
# deeply nested or very wide report must truncate safely instead of raising
# RecursionError (a per-request 500 / mild DoS). Both caps sit far above any
# real diagnostic/provenance report yet well under Python's recursion limit.
_MAX_STRIP_DEPTH = 48
_MAX_STRIP_NODES = 50000

# Finding C: only canonical values are ever echoed into the structured
# diagnostic summary. An attacker-supplied source_platform/protocol never
# reaches the summary as raw text.
_CANONICAL_SOURCE_PLATFORMS = frozenset({"youtube", "soundcloud", "other"})
_CANONICAL_STREAM_PROTOCOLS = frozenset({
    "http", "https", "m3u8", "m3u8_native", "http_dash_segments", "dash",
    "rtmp", "rtmpe", "rtmpt", "rtmps", "rtmp_ffmpeg", "rtsp", "mms", "f4m",
    "ism", "ftp", "ftps", "data", "websocket", "websocket_frag",
    "niconico_dmc", "sabr", "progressive",
})


def _canonical_source_platform(claimed: Any, host: str) -> str:
    """Allowlist the echoed ``source_platform`` to a canonical set (Finding C).
    A non-canonical attacker value is replaced by the platform derived from the
    already-sanitized host, never echoed raw."""
    val = _s(claimed).strip().lower()
    if val in _CANONICAL_SOURCE_PLATFORMS:
        return val
    return _platform_for_host(host)


def _canonical_protocols(protocols: Any) -> List[str]:
    """Map stream protocols to a canonical allowlist (Finding C); any unknown or
    attacker-supplied value collapses to ``other`` so no raw text is echoed."""
    out = set()
    for proto in _as_list(protocols):
        tok = _s(proto).strip().lower()
        if not tok:
            continue
        out.add(tok if tok in _CANONICAL_STREAM_PROTOCOLS else "other")
    return sorted(out)


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte of ``data`` (os.write may short-write); callers unlink
    the temp on any failure so a partial write never becomes the final file."""
    view = memoryview(data)
    off = 0
    while off < len(view):
        off += os.write(fd, view[off:])


def _as_list(value):
    """F-9: tolerate malformed diagnostic fields — only real lists/tuples iterate."""
    return list(value) if isinstance(value, (list, tuple)) else []


def _codec_is_lossless(codec: Any, ext: Any) -> bool:
    c = _s(codec).strip().lower()
    base = c.split(".", 1)[0]  # normalize "mp4a.40.2" -> "mp4a"
    e = _s(ext).strip().lower()
    if e and not e.startswith("."):
        e = "." + e
    # The detected codec wins whenever it is a KNOWN codec: a known-lossy codec
    # is lossy even inside a lossless-looking container (codec=mp3 / ext=.wav is
    # lossy, not lossless), and a known-lossless codec is lossless regardless of
    # ext. Only when the codec is unknown/absent do we fall back to the container
    # extension (F-467-2).
    if c in _LOSSLESS_CODECS or base in _LOSSLESS_CODECS:
        return True
    if c in _LOSSY_CODECS or base in _LOSSY_CODECS:
        return False
    return e in _LOSSLESS_EXTS


# ── yt-dlp module seam (so tests can inject a fake without a network) ──
def _yt_dlp_module(ydl_module: Any = None) -> Any:
    if ydl_module is not None:
        return ydl_module
    import yt_dlp  # lazy: not imported until a recovery call actually runs
    return yt_dlp


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(_s(url)).hostname or "").lower()
    except ValueError:
        return ""


def _host_matches(host: str, *domains: str) -> bool:
    # Exact host or a real dot-boundary subdomain only (mirrors
    # ytdlp_guard.ytdlp_host_allowed). A bare ``endswith("youtube.com")`` would
    # also match ``evilyoutube.com`` (py/incomplete-url-substring-sanitization).
    clean = (host or "").strip().rstrip(".").lower()
    return bool(clean) and any(clean == d or clean.endswith("." + d) for d in domains)


def _is_youtube_host(host: str) -> bool:
    return _host_matches(host, "youtube.com", "youtu.be", "youtube-nocookie.com")


def _is_soundcloud_host(host: str) -> bool:
    return _host_matches(host, "soundcloud.com")


def _platform_for_host(host: str) -> str:
    if _is_youtube_host(host):
        return "youtube"
    if _is_soundcloud_host(host):
        return "soundcloud"
    return "other"


# ── streaming-format, HLS/DASH/SABR manifest, and DRM/EME diagnostics ──
def _format_has_drm(fmt: Dict[str, Any]) -> bool:
    if not isinstance(fmt, dict):
        return False
    drm_val = fmt.get("has_drm") or fmt.get("drm") or fmt.get("_has_drm")
    if drm_val is True:
        return True
    if isinstance(drm_val, str) and drm_val.strip().lower() not in ("", "no", "false", "none", "0"):
        return True
    note = _s(fmt.get("format_note") or "").lower()
    proto = _s(fmt.get("protocol") or "").lower()
    combined = f"{note} {proto}"
    return bool(
        "drm" in combined
        or "widevine" in combined
        or "playready" in combined
        or "fairplay" in combined
        or "cenc" in combined
        or re.search(r"\beme\b", combined)
    )


def _detect_key_systems_from_text(text: str) -> List[str]:
    low = _s(text).lower()
    found = set()
    if "widevine" in low or "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed" in low:
        found.add("widevine")
    if "playready" in low or "9a04f079-9840-4286-ab92-e65be0885f95" in low:
        found.add("playready")
    if "fairplay" in low or "94ce86fb-07ff-4f43-adb8-93d2fa968ca2" in low:
        found.add("fairplay")
    if "clearkey" in low or "org.w3.clearkey" in low or "1077efec-c0b2-4d02-ace3-3c1e52e2fb4b" in low:
        found.add("clearkey")
    if "cenc" in low or "cbcs" in low:
        found.add("cenc")
    return sorted(found)


def _format_has_audio(fmt: Dict[str, Any]) -> bool:
    if not isinstance(fmt, dict):
        return False
    acodec = _s(fmt.get("acodec") or "").strip().lower()
    if acodec == "none":
        return False
    if acodec:
        return True
    ext = _s(fmt.get("ext") or "").strip().lower()
    if ext and not ext.startswith("."):
        ext = "." + ext
    vcodec = _s(fmt.get("vcodec") or "").strip().lower()
    if ext in _RECOVER_AUDIO_EXT and vcodec in ("", "none"):
        return True
    if _s(fmt.get("format_id") or "").strip().lower() == "download":
        return True
    return False


def _transport_category(fmt: Dict[str, Any]) -> str:
    proto = _s(fmt.get("protocol") or "").strip().lower()
    manifest_url = _s(fmt.get("manifest_url") or "").strip().lower()
    note = _s(fmt.get("format_note") or "").strip().lower()
    if "sabr" in proto or "sabr" in note:
        return "sabr"
    if "m3u8" in proto or "hls" in proto or manifest_url.endswith(".m3u8") or ".m3u8?" in manifest_url:
        return "hls"
    if "dash" in proto or manifest_url.endswith(".mpd") or ".mpd?" in manifest_url or "dash" in note:
        return "dash"
    if proto in ("https", "http", ""):
        return "progressive"
    return proto


def select_best_audio_format(
    formats: Iterable[Dict[str, Any]],
    *,
    platform: str = "",
) -> Optional[Dict[str, Any]]:
    """Select the highest-quality accessible (non-DRM) audio format from a
    probed format list without transcoding."""
    candidates: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []
    plat = _s(platform).strip().lower()
    for raw in formats or []:
        if not isinstance(raw, dict):
            continue
        if _format_has_drm(raw) or not _format_has_audio(raw):
            continue
        fmt_id = _s(raw.get("format_id"))
        ext = _s(raw.get("ext")).lower()
        acodec = _s(raw.get("acodec")).lower()
        vcodec = _s(raw.get("vcodec")).lower()
        proto = _s(raw.get("protocol")).lower()
        note = _s(raw.get("format_note"))
        transport = _transport_category(raw)
        lossless = _codec_is_lossless(acodec, ext)
        is_owner_orig = 1 if (plat == "soundcloud" and (fmt_id.lower() == "download" or "original" in note.lower())) else 0
        is_audio_only = 1 if vcodec in ("", "none") else 0
        transport_rank = {"progressive": 3, "hls": 2, "dash": 2, "sabr": 1}.get(transport, 0)
        if lossless:
            codec_rank = 4
        elif "opus" in acodec:
            codec_rank = 3
        elif any(k in acodec for k in ("aac", "mp4a", "vorbis")):
            codec_rank = 2
        elif "mp3" in acodec or ext == "mp3":
            codec_rank = 1
        else:
            codec_rank = 0
        try:
            abr = float(raw.get("abr") or raw.get("tbr") or 0.0)
        except (TypeError, ValueError):
            abr = 0.0
        try:
            asr = int(raw.get("asr") or 0)
        except (TypeError, ValueError):
            asr = 0
        # Rank quality (owner original, lossless, audio-only, codec, bitrate,
        # sample rate) ahead of transport preference so a low-bitrate
        # progressive stream never outranks a higher-quality DASH/HLS stream.
        rank_key = (
            is_owner_orig,
            1 if lossless else 0,
            is_audio_only,
            codec_rank,
            abr,
            asr,
            transport_rank,
        )
        summary = {
            "format_id": fmt_id,
            "ext": ext,
            "acodec": acodec,
            "vcodec": vcodec or "none",
            "protocol": proto or "https",
            "transport": transport,
            "abr": abr if abr > 0 else raw.get("abr"),
            "asr": asr if asr > 0 else raw.get("asr"),
            "lossless": lossless,
            "format_note": note,
        }
        candidates.append((rank_key, summary))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def inspect_stream_diagnostics(
    info: Optional[Dict[str, Any]],
    *,
    platform: str = "",
) -> Dict[str, Any]:
    """Inspect a yt-dlp info dictionary for streaming protocols, HLS/DASH/SABR
    manifest usage, DRM/EME protection flags, and accessible audio formats.

    Strictly metadata-level: never extracts keys, license payloads, or PSSH
    binary blobs.
    """
    data = info if isinstance(info, dict) else {}
    raw_formats = [f for f in _as_list(data.get("formats")) if isinstance(f, dict)]
    plat = _s(platform or _platform_for_host(_host_of(_s(data.get("webpage_url") or "")))).lower()

    protocols = set()
    manifest_types = set()
    key_systems = set()
    fragmented_count = 0
    audio_count = 0
    accessible_audio_count = 0
    drm_format_count = 0
    lossless_available = False

    top_drm = data.get("drm") or data.get("_has_drm")
    top_drm_bool = bool(
        top_drm is True
        or (isinstance(top_drm, str) and top_drm.strip().lower() not in ("", "no", "false", "none", "0"))
    )
    if isinstance(top_drm, str):
        key_systems.update(_detect_key_systems_from_text(top_drm))
    for fam in _as_list(data.get("drm_families")):
        key_systems.update(_detect_key_systems_from_text(_s(fam)))

    for fmt in raw_formats:
        proto = _s(fmt.get("protocol") or "").strip().lower()
        if proto:
            protocols.add(proto)
        transport = _transport_category(fmt)
        if transport in ("hls", "dash", "sabr", "progressive"):
            manifest_types.add(transport)
        if fmt.get("fragments") or transport in ("hls", "dash", "sabr"):
            fragmented_count += 1
        has_drm = _format_has_drm(fmt)
        if has_drm:
            drm_format_count += 1
            key_systems.update(
                _detect_key_systems_from_text(
                    f"{_s(fmt.get('drm'))} {_s(fmt.get('format_note'))} {_s(fmt.get('protocol'))}"
                )
            )
        if _format_has_audio(fmt):
            audio_count += 1
            if not has_drm:
                accessible_audio_count += 1
                if _codec_is_lossless(fmt.get("acodec"), fmt.get("ext")):
                    lossless_available = True

    if (top_drm_bool or drm_format_count > 0) and not key_systems:
        key_systems.add("unknown_drm")

    if (top_drm_bool and accessible_audio_count == 0) or (drm_format_count > 0 and accessible_audio_count == 0):
        drm_status = "protected"
    elif drm_format_count > 0 and accessible_audio_count > 0:
        drm_status = "partial"
    else:
        drm_status = "none"

    best_audio = select_best_audio_format(raw_formats, platform=plat)
    return {
        "protocols": sorted(protocols),
        "manifest_types": sorted(manifest_types),
        "has_hls": "hls" in manifest_types,
        "has_dash": "dash" in manifest_types,
        "has_sabr": "sabr" in manifest_types,
        "has_progressive": "progressive" in manifest_types,
        "fragmented_format_count": fragmented_count,
        "total_format_count": len(raw_formats),
        "audio_format_count": audio_count,
        "accessible_audio_format_count": accessible_audio_count,
        "drm_format_count": drm_format_count,
        "lossless_available": lossless_available,
        "drm_status": drm_status,
        "eme_detected": bool(drm_status != "none" or key_systems),
        "key_systems": sorted(key_systems),
        "best_audio_format": best_audio,
    }


# ── format / quality plan per the increment-1 & increment-2 decisions ──
_SAFE_FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _recover_format_plan(host: str, probe: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Pick the highest *authorized* audio format and record its quality.

    YouTube: keep the original lossy container unchanged (``quality="lossy"``,
    not lossless). SoundCloud: prefer the owner-enabled original download
    (format_id ``download``), else best stream. We never transcode here, so no
    audio postprocessor is attached and the file is staged as downloaded.
    """
    formats = (probe or {}).get("formats") or []
    platform = _platform_for_host(host)
    best_audio = select_best_audio_format(formats, platform=platform)
    best_id = _s((best_audio or {}).get("format_id")).strip()
    if best_id and not _SAFE_FORMAT_ID_RE.match(best_id):
        best_id = ""
    if _is_youtube_host(host):
        base_yt = "bestaudio[acodec!=none][vcodec=none]/bestaudio[acodec!=none]/bestaudio/best"
        fmt_sel = f"{best_id}/{base_yt}" if best_id else base_yt
        return {
            "format": fmt_sel,
            "quality": "lossy",
            "lossless": False,
            "recommended_format": best_audio,
            "note": "YouTube audio kept in its original lossy container (not transcoded)",
        }
    if _is_soundcloud_host(host):
        original_fmt: Optional[Dict[str, Any]] = None
        for fmt in formats:
            if _s(fmt.get("format_id")).lower() == "download" or "original" in _s(fmt.get("format_note")).lower():
                original_fmt = fmt
                break
        # An owner-enabled original is only lossless when its codec/ext is
        # lossless (an original MP3/AAC is still lossy) (F4). Best-effort from
        # the probe; the fetch re-derives from the actual staged file.
        lossless = bool(original_fmt) and _codec_is_lossless(
            (original_fmt or {}).get("acodec"), (original_fmt or {}).get("ext"))
        sc_sel = (
            f"download/{best_id}/bestaudio/best"
            if (best_id and best_id.lower() != "download")
            else "download/bestaudio/best"
        )
        return {
            # "download" is SoundCloud's owner-enabled original file.
            "format": sc_sel,
            "quality": "original" if original_fmt else "stream",
            "lossless": lossless,
            "recommended_format": best_audio,
            "note": (
                "SoundCloud original upload"
                if original_fmt
                else "SoundCloud best available stream (owner download not enabled)"
            ),
        }
    return {
        "format": f"{best_id}/bestaudio/best" if best_id else "bestaudio/best",
        "quality": "original",
        "lossless": bool(best_audio and best_audio.get("lossless")),
        "recommended_format": best_audio,
        "note": "best available audio",
    }


# ── cookie-state reporting (never exposes cookie contents) ──
def recover_cookie_state() -> Dict[str, Any]:
    """Report the recoverable cookie state for owner-only recovery, by variable
    name and signature only. One of: ``none`` / ``invalid`` / ``rejected`` /
    ``ok``. Cookie *contents* are never read here."""
    file_auth: Dict[str, Any] = {}
    for auth in _configured_ytdlp_cookie_auths():
        if auth.get("mode") == "file":
            file_auth = auth
            break

    cookie_file = _s(file_auth.get("cookie_file"))
    if not cookie_file:
        # Either YTDLP_COOKIE_FILE is unset, or the configured path is missing /
        # not a readable Netscape file (_configured_ytdlp_cookie_file rejected it).
        if _env_cookie_path():
            return {
                "state": "invalid",
                "configured": True,
                "signature": None,
                "message": "YTDLP_COOKIE_FILE is set but is missing or not a Netscape-format cookie file.",
                "action": "Re-export cookies in Netscape format to the path in YTDLP_COOKIE_FILE.",
            }
        return {
            "state": "none",
            "configured": False,
            "signature": None,
            "message": "No yt-dlp cookies are configured; private/unlisted own uploads will be skipped.",
            "action": "Place a Netscape cookies file and set YTDLP_COOKIE_FILE to recover owner-only content.",
        }

    key = _ytdlp_cookie_auth_rejection_key(file_auth)
    signature = _ytdlp_cookie_signature(cookie_file)  # path/size/mtime only — never contents
    rejection = _ytdlp_cookie_rejection_state(key) if key else None
    if rejection:
        return {
            "state": "rejected",
            "configured": True,
            "signature": signature,
            "message": "The configured yt-dlp cookies were rejected or have expired.",
            "action": "Refresh YTDLP_COOKIE_FILE with freshly exported cookies for the owning account.",
        }

    smoke = _ytdlp_auth_smoke_check(file_auth)
    if smoke.get("ok"):
        return {
            "state": "ok",
            "configured": True,
            "signature": signature,
            "message": "yt-dlp cookies are present and loaded.",
            "action": "",
        }
    if smoke.get("rejected"):
        return {
            "state": "rejected",
            "configured": True,
            "signature": signature,
            "message": "The configured yt-dlp cookies were rejected or have expired.",
            "action": "Refresh YTDLP_COOKIE_FILE with freshly exported cookies for the owning account.",
        }
    return {
        "state": "invalid",
        "configured": True,
        "signature": signature,
        "message": "The configured yt-dlp cookie file loaded no usable cookies.",
        "action": "Re-export a complete Netscape cookies file for the owning account into YTDLP_COOKIE_FILE.",
    }


def _env_cookie_path() -> str:
    # The raw configured path (not its contents), used only to tell "unset" from
    # "set but unusable" in cookie-state reporting.
    from backend.app_runtime import YTDLP_COOKIE_FILE
    return _s(YTDLP_COOKIE_FILE)


def recover_auth_diagnostics(
    info: Optional[Dict[str, Any]] = None,
    error_text: str = "",
    *,
    cookie_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Provider authentication and session diagnostics for YouTube/SoundCloud
    recovery. Never reads, echoes, or logs cookie contents."""
    cstate = dict(cookie_info) if isinstance(cookie_info, dict) else recover_cookie_state()
    state = _s(cstate.get("state") or "none")
    data = info if isinstance(info, dict) else {}
    availability = _s(data.get("availability") or "").strip().lower()
    err_cat = classify_recover_error(error_text).get("category", "") if error_text else ""
    auth_required = bool(
        err_cat in ("auth-needed", "access-restricted")
        or availability in ("private", "needs_auth", "subscriber_only", "premium_only", "unlisted")
    )
    session_status_map = {
        "ok": "ready",
        "rejected": "expired_or_rejected_cookie",
        "invalid": "invalid_cookie",
        "none": "missing_cookie",
    }
    session_status = session_status_map.get(state, "missing_cookie")
    if auth_required and state == "ok" and err_cat in ("auth-needed", "access-restricted"):
        session_status = "access_denied"
        remediation = (
            "Cookies are loaded, but the provider still denied access; verify the cookie file "
            "belongs to the account that owns this upload."
        )
    else:
        remediation = _s(cstate.get("action") or "")
    return {
        "cookie_state": state,
        "configured": bool(cstate.get("configured")),
        "signature": cstate.get("signature"),
        "authenticated_session_likely": state == "ok",
        "auth_required_by_target": auth_required,
        "availability": availability or "public",
        "session_status": session_status,
        "message": _s(cstate.get("message") or ""),
        "remediation": remediation,
    }


def classify_media_provenance(
    *,
    probe: Optional[Dict[str, Any]] = None,
    error_category: str = "",
    staged: bool = False,
    imported: bool = False,
) -> str:
    """Classify a media item's recovery provenance into a canonical state:
    ``accessible``, ``auth-needed``, ``unsupported-format``, ``genuinely-DRM``,
    ``unavailable``, ``recovered``, or ``imported``."""
    if imported:
        return "imported"
    if staged:
        return "recovered"

    cat = _s(error_category or (probe or {}).get("category") or "").strip()
    diag = (probe or {}).get("stream_diagnostics") if isinstance(probe, dict) else None
    if not isinstance(diag, dict) and isinstance(probe, dict) and isinstance(probe.get("formats"), list):
        diag = inspect_stream_diagnostics(probe)
    drm_status = _s((diag or {}).get("drm_status") or "none")

    if cat == "genuinely-DRM" or drm_status == "protected":
        return "genuinely-DRM"
    if cat == "auth-needed":
        return "auth-needed"
    if cat in ("expired-url", "access-restricted"):
        return "unavailable"
    if cat in ("format", "hls-assembly"):
        return "unsupported-format"

    if isinstance(probe, dict) and probe.get("ok"):
        if probe.get("is_collection"):
            return "accessible"
        total_formats = int((diag or {}).get("total_format_count") or 0)
        accessible_audio = int((diag or {}).get("accessible_audio_format_count") or 0)
        if total_formats > 0 and accessible_audio == 0:
            return "genuinely-DRM" if drm_status != "none" else "unsupported-format"
        return "accessible"

    if cat:
        return "unavailable"
    return "accessible"


# ── Phase 3: Research compatibility & sanitized diagnostic report format ──
_PEM_OR_SECRET_VALUE_RE = re.compile(
    r"(-----BEGIN [A-Z0-9 ]+-----|"
    r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"^\s*#?HttpOnly_)",
    re.IGNORECASE,
)


def _redaction_category(key_low: str) -> str:
    """F3a: a fixed label for redacted_fields so an attacker-chosen field
    NAME is never echoed back in the sanitized output."""
    if "cookie" in key_low:
        return "cookie"
    if "license" in key_low:
        return "license"
    if "token" in key_low or "bearer" in key_low or "authorization" in key_low or "password" in key_low:
        return "credential"
    if "secret" in key_low:
        return "secret"
    return "key_material"


def _strip_secret_fields_recursive(
    obj: Any,
    redacted: set,
    *,
    parent_key: str = "",
    _depth: int = 0,
    _budget: Optional[List[int]] = None,
) -> Any:
    # Finding F: bound recursion DEPTH and total NODE count, not just list
    # breadth. A deeply nested or very wide report truncates to a sentinel
    # instead of raising RecursionError or scanning unbounded work.
    if _budget is None:
        _budget = [_MAX_STRIP_NODES]
    if _depth > _MAX_STRIP_DEPTH or _budget[0] <= 0:
        return "[TRUNCATED]"
    _budget[0] -= 1
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            # Charge the budget for EVERY entry, including discarded secret-named
            # keys, so a very wide dict of forbidden keys cannot do unbounded
            # redaction work (Finding F / Codex review).
            if _budget[0] <= 0:
                break
            _budget[0] -= 1
            key_str = _s(k).strip()
            key_low = key_str.lower()
            if (
                key_low in _FORBIDDEN_DIAGNOSTIC_KEYS
                or "secret" in key_low
                or "private_key" in key_low
                or "content_key" in key_low
                or "session_key" in key_low
                or ("cookie" in key_low and key_low != "cookie_state")
                or "license_payload" in key_low
                or "license_response" in key_low
                or "license_request" in key_low
            ):
                redacted.add(_redaction_category(key_low))
                continue
            cleaned[key_str] = _strip_secret_fields_recursive(
                v, redacted, parent_key=key_low, _depth=_depth + 1, _budget=_budget)
        return cleaned
    if isinstance(obj, list):
        out: List[Any] = []
        for item in obj[:100]:
            out.append(_strip_secret_fields_recursive(
                item, redacted, parent_key=parent_key, _depth=_depth + 1, _budget=_budget))
            if _budget[0] <= 0:
                break
        return out
    if isinstance(obj, str):
        # Bound the scan length before matching (a secret marker appears at the
        # start of a value); avoids pathological backtracking on huge inputs.
        if _PEM_OR_SECRET_VALUE_RE.search(obj[:4096]):
            redacted.add("inline_secret_value")
            return "[REDACTED]"
        return _redact_security_text(obj)[:500]
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return _redact_security_text(_s(obj))[:200]


def sanitize_diagnostic_report(raw_report: Any) -> Dict[str, Any]:
    """Consume an external or laboratory streaming/EME diagnostic observation
    and return a sanitized Beets diagnostic summary.

    Security invariants (Phase 3):
    * Strips all secret keys, KID/key pairs, raw license payloads, PSSH blobs,
      cookies, and credentials.
    * Never treats ClearKey laboratory interception as proof that commercial
      Widevine streams can be decrypted (``widevine_decryptable`` and
      ``decryption_supported`` are unconditionally ``False``).
    """
    if not isinstance(raw_report, dict):
        return {
            "ok": False,
            "schema": "beets.recover.diagnostic.v1",
            "error": "diagnostic report must be a JSON object",
            "decryption_supported": False,
            "widevine_decryptable": False,
        }

    redacted: set = set()
    cleaned = _strip_secret_fields_recursive(raw_report, redacted)

    source_url = _sanitize_persisted_url(
        _s(cleaned.get("source_url") or cleaned.get("webpage_url") or cleaned.get("url") or "").strip()
    )
    host = _host_of(source_url)
    platform = _canonical_source_platform(
        cleaned.get("source_platform") or cleaned.get("platform"), host)

    # Only CANONICAL key-system ids are ever emitted (never the raw string), so
    # an attacker-controlled value in key_systems/keySystem cannot leak out.
    key_systems = set()
    for ks in _as_list(cleaned.get("key_systems") or cleaned.get("keySystems")):
        key_systems.update(_detect_key_systems_from_text(_s(ks)))
    key_systems.update(
        _detect_key_systems_from_text(_s(cleaned.get("key_system") or cleaned.get("keySystem") or "")))

    session_types = set()
    for st in _as_list(cleaned.get("session_types") or cleaned.get("sessionTypes")):
        st_text = _s(st).strip().lower()
        if st_text in ("temporary", "persistent-license", "persistent-usage-record"):
            session_types.add(st_text)

    message_types = set()
    for mt in _as_list(cleaned.get("message_types") or cleaned.get("messageTypes")):
        mt_text = _s(mt).strip().lower()
        if mt_text in ("license-request", "license-renewal", "license-release", "individualization-request"):
            message_types.add(mt_text)

    key_statuses = set()
    raw_statuses = raw_report.get("key_statuses") or raw_report.get("keyStatuses") or []
    if isinstance(raw_statuses, dict):
        # Map of kid -> status: keep ONLY the allowed status value, strip KID!
        redacted.add("key_statuses.kid")
        raw_statuses = list(raw_statuses.values())
    if isinstance(raw_statuses, list):
        # Only a scalar status is ever read; never _s()/str() a nested structure
        # (a deeply nested list would blow the stack like Finding F). Bounded.
        def _scalar_status(v: Any) -> str:
            return _s(v).strip().lower() if isinstance(v, (str, int, float, bool)) else ""
        for item in raw_statuses[:500]:
            if isinstance(item, dict):
                if any(k in item for k in ("kid", "key", "k")):
                    redacted.add("key_statuses.entry_key")
                status_val = _scalar_status(item.get("status"))
            else:
                status_val = _scalar_status(item)
            if status_val in _ALLOWED_EME_KEY_STATUSES:
                key_statuses.add(status_val)

    # EME lifecycle events are read from the CLEANED report (secrets already
    # stripped by field name); only canonical key-system ids and allowlisted
    # status/message tokens are kept, never raw event strings.
    for ev in _as_list(cleaned.get("events"))[:200]:
        if not isinstance(ev, dict):
            continue
        key_systems.update(
            _detect_key_systems_from_text(_s(ev.get("keySystem") or ev.get("key_system") or "")))
        msg_type = _s(ev.get("messageType") or ev.get("message_type") or "").strip().lower()
        if msg_type in ("license-request", "license-renewal", "license-release", "individualization-request"):
            message_types.add(msg_type)
        for st_val in _as_list(ev.get("statuses") or ev.get("keyStatuses")):
            if isinstance(st_val, dict):
                s_name = _s(st_val.get("status") or "").strip().lower()
            else:
                s_name = _s(st_val).strip().lower()
            if s_name in _ALLOWED_EME_KEY_STATUSES:
                key_statuses.add(s_name)

    stream_diag = inspect_stream_diagnostics(cleaned, platform=platform)
    for ks in stream_diag.get("key_systems") or []:
        key_systems.add(ks)

    eme_detected = bool(
        cleaned.get("eme_detected")
        or stream_diag.get("eme_detected")
        or key_systems
        or message_types
        or key_statuses
    )

    non_clearkey_drm = any(ks in ("widevine", "playready", "fairplay") for ks in key_systems)
    raw_prov = _s(cleaned.get("provenance_status") or "").strip()
    if raw_prov in RECOVER_PROVENANCE_STATES:
        provenance_status = raw_prov
    elif non_clearkey_drm and int(stream_diag.get("accessible_audio_format_count") or 0) == 0:
        provenance_status = "genuinely-DRM"
    else:
        provenance_status = classify_media_provenance(
            probe={"ok": True, "stream_diagnostics": stream_diag, "formats": cleaned.get("formats") or []},
            error_category=_s(cleaned.get("category") or ""),
        )

    return {
        "ok": True,
        "schema": "beets.recover.diagnostic.v1",
        "source_url": source_url,
        "source_platform": platform,
        "eme_detected": eme_detected,
        "key_systems": sorted(key_systems),
        "session_types": sorted(session_types),
        "message_types": sorted(message_types),
        "key_statuses": sorted(key_statuses),
        "manifest_types": stream_diag.get("manifest_types") or [],
        "protocols": _canonical_protocols(stream_diag.get("protocols")),
        "provenance_status": provenance_status,
        "decryption_supported": False,
        "widevine_decryptable": False,
        "security_note": (
            "Diagnostic metadata only; secret keys, cookies, and license payloads are stripped. "
            "ClearKey laboratory observations do not imply commercial Widevine decryptability."
        ),
        "redacted_fields": sorted(redacted),
    }


# ── error taxonomy ──
def classify_recover_error(error: Any) -> Dict[str, str]:
    """Map a yt-dlp error to a recoverable category, action and sanitized
    message. DRM is marked ONLY on real EME/DRM evidence — an auth, format or
    HLS-assembly failure is never labelled DRM."""
    raw = _s(error)
    text = raw.lower()
    sanitized = _redact_security_text(raw)[:500]

    def result(category: str, action: str) -> Dict[str, str]:
        return {"category": category, "action": action, "message": sanitized}

    # Auth first: owner-only content needs the operator's cookies. 401 /
    # Unauthorized / "entitlement required" / "sign in" are authorization
    # failures, not DRM (F1) -- classify them positively here, ahead of the DRM
    # branch, so they can never fall through and be mislabeled.
    if (
        _yt_auth_source_failed_message(raw)
        or _yt_bot_check_message(raw)
        or "private video" in text
        or "login required" in text
        or "sign in" in text
        or "unauthorized" in text
        or "authentication required" in text
        or bool(re.search(r"\b401\b", text))
        or "entitlement required" in text
        or ("members-only" in text or "members only" in text)
    ):
        # Auth wins on mixed messages: a 401 / "authentication required" that
        # also mentions "encrypted media" is an authorization failure, not DRM
        # (F-467-3). Classified ahead of the DRM branch, so it cannot fall
        # through and be mislabeled.
        return result("auth-needed",
                      "Configure/refresh YTDLP_COOKIE_FILE with cookies for the owning account.")

    if "429" in text or "too many requests" in text or "rate limit" in text or "rate-limit" in text:
        return result("rate-limited", "Wait and retry later; reduce concurrency.")

    if (
        "geo" in text and ("restrict" in text or "block" in text or "not available" in text)
    ) or "not available in your country" in text or "age-restricted" in text or "confirm your age" in text:
        return result("access-restricted",
                      "Content is access-restricted; owner cookies for the correct account may be required.")

    if (
        "no longer available" in text
        or "video unavailable" in text
        or "has been removed" in text
        or "removed by the uploader" in text
        or "url expired" in text
        or "expired" in text
        or ("403" in text and ("forbidden" in text or "googlevideo" in text))
    ):
        return result("expired-url", "Re-fetch a fresh URL for this item, or it no longer exists.")

    # DRM evidence takes precedence over the generic HLS / "manifest" and format
    # keywords below: "Manifest contains Widevine-protected content" is DRM, not
    # a transient manifest-assembly failure (F-467-4). "eme" is matched as a
    # standalone token only, so "sch-EME"/"placement"/"requirement"/"agreement"/
    # "Element" never trip it. Auth is already classified above and wins over DRM
    # on mixed auth+DRM messages (F-467-3).
    if (
        "widevine" in text
        or "fairplay" in text
        or "playready" in text
        or "encrypted media" in text
        or re.search(r"\beme\b", text)
        or "drm protected" in text
        or "protected by drm" in text
        or ("drm" in text and "protect" in text)
    ):
        return result("genuinely-DRM",
                      "This item is DRM/EME protected; recover it from the account owner's own source, not here.")

    if (
        "m3u8" in text or "hls" in text or "fragment" in text
        or "ffmpeg exited" in text or "manifest" in text
    ):
        return result("hls-assembly", "Transient HLS/stream assembly failure; retry the fetch.")

    if "requested format is not available" in text or "no video formats" in text or "no suitable format" in text or "requested format" in text:
        return result("format", "Adjust the requested format or try again; the stream format changed.")

    if (
        "not installed" in text
        or "not ready" in text
        or "javascript runtime" in text
        or "netscape" in text
        or "ffmpeg" in text
        or "ffprobe" in text
    ):
        return result("misconfig", "Fix the server setup named in the message (binary/runtime/cookies).")

    return result("unknown", "Review the sanitized message; retry or report it.")


# ── integrity gate ──
def _probe_file_duration(path: str) -> Optional[float]:
    """Decoded duration of ``path`` in seconds via ffprobe, or None if ffprobe
    cannot read it. Local-file-only input (SEC-13)."""
    import shutil
    import subprocess
    ffprobe = shutil.which("ffprobe") or "/usr/bin/ffprobe"
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "json", ffmpeg_file_input(path)],
            timeout=int(os.environ.get("AUDIO_FFPROBE_TIMEOUT", "20") or "20"),
            capture_output=True,
            text=True,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
        value = float((data.get("format") or {}).get("duration"))
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    return value if value > 0 else None


def _duration_within_tolerance(actual: Optional[float], expected: Optional[float],
                               tolerance: float = _RECOVER_DURATION_TOLERANCE) -> bool:
    """True when ``actual`` is within ``tolerance`` of ``expected`` (generalizes
    ``_soundcloud_duration_ok``). The band is proportional (``tolerance``) plus a
    sub-second absolute epsilon for container rounding only -- NOT a 2 s floor,
    so a sub-2s truncation of a short item is still rejected (F9). Unknown
    ``expected`` cannot be checked here; the caller decides."""
    try:
        a = float(actual)
        e = float(expected)
    except (TypeError, ValueError):
        return False
    if e <= 0:
        return False
    slack = e * tolerance + _RECOVER_DURATION_ABS_EPSILON
    return abs(a - e) <= slack


def recover_integrity_check(path: str, expected_duration: Optional[float]) -> Dict[str, Any]:
    """Staging gate: reject leftover ``.part``, zero-byte, undecodable or short
    files. Returns ``{ok, reason, duration, duration_verified}``."""
    p = Path(path)
    name = p.name.lower()
    if name.endswith(".part") or name.endswith(".ytdl"):
        return {"ok": False, "reason": "leftover partial download (.part)", "duration": None, "duration_verified": False}
    try:
        size = p.stat().st_size
    except OSError:
        return {"ok": False, "reason": "file is missing", "duration": None, "duration_verified": False}
    if size <= 0:
        return {"ok": False, "reason": "zero-byte file", "duration": None, "duration_verified": False}

    actual = _probe_file_duration(str(p))
    if actual is None:
        return {"ok": False, "reason": "ffprobe could not decode the file", "duration": None, "duration_verified": False}

    try:
        expected = float(expected_duration) if expected_duration is not None else 0.0
    except (TypeError, ValueError):
        expected = 0.0
    if expected > 0:
        if not _duration_within_tolerance(actual, expected):
            return {
                "ok": False,
                "reason": f"duration {actual:.1f}s is outside tolerance of expected {expected:.1f}s (truncated/corrupt)",
                "duration": actual,
                "duration_verified": True,
            }
        return {"ok": True, "reason": "", "duration": actual, "duration_verified": True}
    # No metadata duration to compare against: decodable and non-empty is the
    # best we can assert.
    return {"ok": True, "reason": "", "duration": actual, "duration_verified": False}


# ── probe / enumerate ──
def _recover_base_opts(host: str, *, log: Optional[list] = None) -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": False,
        "socket_timeout": 30,
        "noplaylist": True,
        "js_runtimes": _ytdlp_js_runtime_options(),
        "remote_components": _ytdlp_remote_components(),
    }
    _ytdlp_apply_source_network_options(opts, "ytdlp" if _is_youtube_host(host) else "", log)
    return opts


def _recover_apply_owner_cookies(opts: Dict[str, Any], log: Optional[list] = None) -> Dict[str, Any]:
    """Apply the first usable configured cookie auth (owner-only content). No
    netrc. Returns the chosen auth dict (``{}`` when anonymous)."""
    usable = _usable_ytdlp_cookie_auths(log)
    for auth in usable:
        if auth.get("mode") == "file":
            _apply_ytdlp_cookie_auth(opts, auth, log)
            return auth
    if usable:
        _apply_ytdlp_cookie_auth(opts, usable[0], log)
        return usable[0]
    return {}


def recover_probe(url: str, *, ydl_module: Any = None,
                  diagnostic_report: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Metadata/format probe (``extract_info(download=False)``) for one
    allowlisted URL, plus stream/manifest/DRM diagnostics, auth diagnostics,
    and the selected authorized format plan. Never downloads."""
    url = _s(url).strip()
    try:
        check_ytdlp_target(url)
    except YtdlpTargetRejected as exc:
        return {
            "ok": False,
            "error": _s(exc),
            "category": "misconfig",
            "provenance_status": "unavailable",
        }
    host = _host_of(url)
    platform = _platform_for_host(host)
    opts = _recover_base_opts(host)
    auth = _recover_apply_owner_cookies(opts)
    try:
        yt_dlp = _yt_dlp_module(ydl_module)
        with yt_dlp.YoutubeDL(ytdlp_guarded_options(opts, [url])) as ydl:
            info = ydl.extract_info(url, download=False)
    except YtdlpTargetRejected as exc:
        return {
            "ok": False,
            "error": _s(exc),
            "category": "misconfig",
            "provenance_status": "unavailable",
        }
    except Exception as exc:  # noqa: BLE001 — classified below
        err_info = classify_recover_error(exc)
        prov = classify_media_provenance(error_category=err_info["category"])
        return {
            "ok": False,
            **err_info,
            "provenance_status": prov,
            "auth_diagnostics": recover_auth_diagnostics(error_text=_s(exc)),
        }
    if not isinstance(info, dict):
        return {
            "ok": False,
            "error": "no metadata returned",
            "category": "unknown",
            "provenance_status": "unavailable",
        }

    # A channel/user/playlist/set resolves to a collection, not one item. Flag
    # it so the single-item fetch path can refuse it and ask for enumerate
    # first; a single video with a &list= param stays single (noplaylist=True).
    if info.get("_type") == "playlist" or isinstance(info.get("entries"), list):
        return {
            "ok": True,
            "is_collection": True,
            "platform": platform,
            "entry_count": len(info.get("entries") or []),
            "webpage_url": _s(info.get("webpage_url") or url),
            "title": _s(info.get("title"))[:300],
            "uploader": _s(info.get("uploader") or info.get("channel"))[:200],
            "provenance_status": "accessible",
        }

    formats = [
        {
            "format_id": _s(f.get("format_id")),
            "ext": _s(f.get("ext")),
            "acodec": _s(f.get("acodec")),
            "vcodec": _s(f.get("vcodec")),
            "abr": f.get("abr"),
            "tbr": f.get("tbr"),
            "asr": f.get("asr"),
            "protocol": _s(f.get("protocol")),
            "manifest_url": _s(f.get("manifest_url"))[:300] if f.get("manifest_url") else "",
            "has_drm": _format_has_drm(f),
            "filesize": f.get("filesize") or f.get("filesize_approx"),
            "format_note": _s(f.get("format_note")),
        }
        for f in (info.get("formats") or []) if isinstance(f, dict)
    ]
    stream_diag = inspect_stream_diagnostics(info, platform=platform)
    plan = _recover_format_plan(host, {"formats": formats})
    provenance_status = classify_media_provenance(
        probe={"ok": True, "is_collection": False, "formats": formats, "stream_diagnostics": stream_diag}
    )
    out: Dict[str, Any] = {
        "ok": True,
        "is_collection": False,
        "platform": platform,
        "title": _s(info.get("title"))[:300],
        "uploader": _s(info.get("uploader") or info.get("channel") or info.get("uploader_id"))[:200],
        "duration": info.get("duration"),
        "webpage_url": _s(info.get("webpage_url") or url),
        # Immutable channel/uploader identifiers (independent evidence for an
        # own_account claim). Captured from yt-dlp whichever it provides; these,
        # NOT the mutable display uploader/channel name, verify ownership.
        "channel_id": _s(info.get("channel_id"))[:200],
        "uploader_id": _s(info.get("uploader_id"))[:200],
        "channel_url": _s(info.get("channel_url"))[:300],
        "uploader_url": _s(info.get("uploader_url"))[:300],
        # Platform license metadata (independent evidence for an open_license
        # claim). yt-dlp populates ``license`` for CC-flagged items, e.g.
        # "Creative Commons Attribution license (reuse allowed)".
        "license": _s(info.get("license"))[:300],
        "license_url": _s(info.get("license_url"))[:300] if info.get("license_url") else "",
        "formats": formats,
        "selected_format": plan["format"],
        "recommended_format": plan.get("recommended_format"),
        "quality": plan["quality"],
        "lossless": plan["lossless"],
        "authorized_access": bool(auth),
        "stream_diagnostics": stream_diag,
        "provenance_status": provenance_status,
        "auth_diagnostics": recover_auth_diagnostics(info=info),
    }
    if isinstance(diagnostic_report, dict):
        out["diagnostic_report"] = sanitize_diagnostic_report(diagnostic_report)
    return out


def recover_enumerate(url: str, *, limit: int = 500, ydl_module: Any = None) -> Dict[str, Any]:
    """Resolve a channel/user/playlist/set URL with ``extract_flat`` and list the
    owner's items. The user supplies the URL/handle; only allowlisted-host items
    are returned. Nothing is downloaded."""
    url = _s(url).strip()
    try:
        check_ytdlp_target(url)
    except YtdlpTargetRejected as exc:
        return {"ok": False, "error": _s(exc), "category": "misconfig"}
    host = _host_of(url)
    opts = _recover_base_opts(host)
    opts["extract_flat"] = "in_playlist"
    opts["noplaylist"] = False
    opts["playlistend"] = max(1, min(int(limit or 500), 2000))
    _recover_apply_owner_cookies(opts)
    try:
        yt_dlp = _yt_dlp_module(ydl_module)
        with yt_dlp.YoutubeDL(ytdlp_guarded_options(opts, [url])) as ydl:
            info = ydl.extract_info(url, download=False)
    except YtdlpTargetRejected as exc:
        return {"ok": False, "error": _s(exc), "category": "misconfig"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, **classify_recover_error(exc)}

    items: List[Dict[str, Any]] = []
    entries = info.get("entries") if isinstance(info, dict) else None
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        item_url = _s(entry.get("webpage_url") or entry.get("url")).strip()
        if not item_url.startswith(("http://", "https://")):
            continue
        # Only keep items that pass the same allowlist/SSRF guard.
        try:
            check_ytdlp_target(item_url)
        except YtdlpTargetRejected:
            continue
        items.append({
            "url": item_url,
            "title": _s(entry.get("title"))[:300],
            "uploader": _s(entry.get("uploader") or entry.get("channel"))[:200],
            "duration": entry.get("duration"),
        })
    return {
        "ok": True,
        "platform": _platform_for_host(host),
        "uploader": _s((info or {}).get("uploader") or (info or {}).get("channel") or (info or {}).get("title"))[:200],
        "count": len(items),
        "items": items,
    }


# ── provenance ──
_SENSITIVE_URL_QUERY_KEYS = frozenset({
    "token", "access_token", "refresh_token", "id_token", "auth", "oauth_token",
    "sig", "signature", "key", "apikey", "api_key", "secret", "password",
    "pass", "credential", "credentials", "cookie", "cookies", "policy",
    "x-amz-signature", "x-amz-credential", "x-amz-security-token",
    "x-goog-signature", "hdnea", "hdnts", "session", "session_id",
})


def _sanitize_persisted_url(url: Any) -> str:
    """Strip userinfo and sensitive query parameters (tokens, signatures, keys)
    from a URL before persisting it to provenance sidecars or recover_runs.json."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    raw = _s(url).strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if not parts.scheme or not parts.netloc:
            return _redact_security_text(raw)[:500]
        netloc = parts.netloc.rsplit("@", 1)[-1]
        clean_params = []
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            kl = k.strip().lower()
            if kl in _SENSITIVE_URL_QUERY_KEYS or any(
                sub in kl for sub in ("token", "secret", "sig", "auth", "key", "cookie", "pass", "cred")
            ):
                continue
            clean_params.append((k, v))
        new_query = urlencode(clean_params, doseq=True)
        return urlunsplit((parts.scheme, netloc, parts.path, new_query, ""))[:500]
    except Exception:
        return _redact_security_text(raw)[:500]


# ── authorization: the user's ASSERTED basis kept DISTINCT from independently
#    VERIFIED evidence (an asserted claim is NEVER copied into a verified_* field) ──
RECOVER_AUTH_BASES = frozenset({
    "original_creation", "own_account", "licensed_permission", "open_license",
})
_RECOVER_AUTH_ERROR = (
    "authorization basis required "
    "(original_creation, own_account, licensed_permission, or open_license)"
)
# Platform license strings that denote public-domain / openly-licensed media.
# Matched case-insensitively against the source's own yt-dlp ``license`` field
# (independent evidence) — never against the user's asserted claim.
_OPEN_LICENSE_PATTERNS = (
    "creative commons", "cc-by", "cc0", "public domain", "reuse allowed",
)


def _recover_owned_accounts() -> List[str]:
    """Operator-configured owned-account identifiers, lower-cased, read at call
    time so a settings/env change takes effect without a reimport. Each entry is
    an immutable channel/uploader ID (e.g. ``UCxxxx``) or a canonical channel/
    profile URL (e.g. ``youtube.com/@handle``) — never a mutable display name.
    This is the ONLY independent evidence source for an ``own_account`` claim.
    Entries shorter than 3 chars are dropped: too short to be a real identifier
    and too easy to collide with an attacker-chosen value."""
    raw = _s(os.environ.get("RECOVER_OWNED_ACCOUNTS", "")).strip()
    return [
        seg.strip().lower()
        for seg in raw.split(",")
        if len(seg.strip()) >= 3
    ]


def _canon_host(host: Any) -> str:
    h = _s(host).strip().lower().rstrip(".")
    return h[4:] if h.startswith("www.") else h


def _identity_tokens(value: Any) -> set:
    """Normalise an immutable channel/uploader identifier (a bare ID/handle or a
    canonical URL) into a set of comparison tokens for own_account verification.

    Matching is by EXACT token equality — never a substring of a free-text
    display name. A URL yields its canonical ``host/path`` plus the specific
    identity segment (``@handle``, or the id/name after ``/channel/`` or
    ``/user/``); a bare value yields itself. The same function normalises both an
    allowlist entry and a source identifier, so a match is a set intersection."""
    v = _s(value).strip().lower().rstrip("/")
    if not v:
        return set()
    toks: set = set()
    if "://" in v:
        try:
            parts = urllib.parse.urlsplit(v)
        except ValueError:
            return {v}
        host = _canon_host(parts.hostname or "")
        path = (parts.path or "").rstrip("/")
        if host and path:
            toks.add(f"{host}{path}")
        elif host:
            toks.add(host)
        segs = [s for s in path.split("/") if s]
        if segs:
            if segs[-1].startswith("@"):
                toks.add(segs[-1])
            if len(segs) >= 2 and segs[-2] == "channel":
                # A /channel/<id> segment is a platform-global immutable id
                # (e.g. a YouTube UCxxxx): kept as a bare token so a configured
                # bare channel_id still matches its channel URL (channel_id
                # behaviour preserved).
                toks.add(segs[-1])
            elif host and len(segs) >= 2 and segs[-2] == "user":
                # F3: a /user/<name> segment is a WEAK, reusable username. Emit
                # it ONLY host-namespaced, so an allowlisted youtube.com/user/alice
                # can never verify a different platform's source whose bare
                # uploader_id happens to be "alice".
                toks.add(f"{host}/user/{segs[-1]}")
        return toks
    toks.add(v)
    return toks


def parse_recover_authorization(payload: Optional[Dict[str, Any]]) -> Tuple[str, str, str]:
    """Extract and validate the asserted ``authorization`` from a fetch/import
    request body. Returns ``(basis, note, error)``; ``error`` is non-empty when
    the basis is missing or not one of the three allowed values. Probe does not
    call this (diagnostics stay open)."""
    auth = (payload or {}).get("authorization")
    if not isinstance(auth, dict):
        return "", "", _RECOVER_AUTH_ERROR
    basis = _s(auth.get("basis")).strip().lower()
    note = _s(auth.get("note")).strip()[:1000]
    if basis not in RECOVER_AUTH_BASES:
        return "", note, _RECOVER_AUTH_ERROR
    return basis, note, ""


def evaluate_recover_authorization(
    basis: str,
    note: str,
    *,
    platform: str = "",
    uploader: str = "",
    channel: str = "",
    webpage_url: str = "",
    channel_id: str = "",
    uploader_id: str = "",
    channel_url: str = "",
    uploader_url: str = "",
    source_license: str = "",
) -> Dict[str, Any]:
    """Build the authorization record. Verification exists for two bases only:
    ``own_account`` and ``open_license``.

    ``own_account`` is verified ONLY when an ``RECOVER_OWNED_ACCOUNTS`` entry
    matches one of the source's IMMUTABLE identifiers — an exact (case-insensitive)
    match of ``channel_id``/``uploader_id``, or a canonical-URL / path-boundary
    match of ``channel_url``/``uploader_url`` (the entry equals the channel URL,
    or exactly equals the ``@handle`` / ``/channel/<id>`` / ``/user/<name>`` path
    segment). The mutable display ``uploader``/``channel`` name is NEVER evidence:
    an impersonator whose display name contains the allowlist token but whose
    stable id differs is not verified. ``open_license`` is verified when the
    source's own platform ``license`` metadata matches an open-license pattern.
    ``original_creation`` and ``licensed_permission`` are asserted-only
    (``verified=False``). verified_* fields are populated from independent
    evidence ONLY — never from the user's asserted claim (or a display name).

    ``uploader``/``channel``/``webpage_url`` are retained for the record's
    platform context only and are intentionally NOT used for own_account
    verification."""
    asserted_basis = _s(basis).strip().lower()
    verified = False
    verified_basis: Optional[str] = None
    verified_evidence: Optional[str] = None
    if asserted_basis == "own_account":
        # Independent evidence = immutable identifiers only, in priority order.
        source_ids = [
            raw for raw in (
                _s(channel_id).strip(),
                _s(uploader_id).strip(),
                _s(channel_url).strip(),
                _s(uploader_url).strip(),
            ) if raw
        ]
        source_token_map = [(raw, _identity_tokens(raw)) for raw in source_ids]
        for entry in _recover_owned_accounts():
            entry_tokens = _identity_tokens(entry)
            if not entry_tokens:
                continue
            matched_raw = next(
                (raw for raw, stoks in source_token_map if entry_tokens & stoks),
                None,
            )
            if matched_raw is not None:
                verified = True
                verified_basis = "own_account"
                # Evidence is the matched STABLE id/url, scrubbed + bounded.
                verified_evidence = _scrub_authz_text(matched_raw, 300)
                break
    elif asserted_basis == "open_license":
        lic = _s(source_license).strip()
        if lic and any(pat in lic.lower() for pat in _OPEN_LICENSE_PATTERNS):
            verified = True
            verified_basis = "open_license"
            verified_evidence = _redact_security_text(lic)[:300]
    return {
        "asserted_basis": asserted_basis,
        "asserted_note": _s(note).strip()[:1000],
        "verified": verified,
        "verified_basis": verified_basis,
        "verified_evidence": verified_evidence,
        "platform": _s(platform).strip().lower()[:40],
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z") or time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


#: Any http(s) URL embedded in free text, so its signed query params can be
#: stripped before the note/evidence is persisted (F5).
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'()]+", re.IGNORECASE)

#: Signed/secret query parameters as they appear in ANY text form -- a full
#: http(s) URL, a scheme-relative ``//host/…`` URL, or a parenthesised URL that
#: ``_URL_IN_TEXT_RE`` stops short of (it ends at ``(`` and ignores URLs with no
#: scheme). Matching the ``name=value`` token directly, independent of URL
#: structure, closes the F5 gap where a signature survived because the URL regex
#: ended early or the URL had no scheme. Longer names precede their prefixes so
#: the value is fully consumed. Linear-time: a fixed name alternation plus a
#: single greedy character class with no nested quantifier (no ReDoS).
_SIGNED_QUERY_PARAM_RE = re.compile(
    r"(?i)\b("
    r"x-amz-signature|x-amz-credential|x-amz-security-token|x-goog-signature|"
    r"signature|access_token|refresh_token|id_token|oauth_token|api_key|apikey|"
    r"credentials|credential|password|session_id|cookies|cookie|policy|secret|"
    r"token|session|hdnea|hdnts|expires|auth|pass|sig|key"
    r")=[^\s&#]+",
    re.IGNORECASE,
)


def _scrub_authz_text(value: Any, limit: int) -> str:
    """Redact an authorization free-text field before persistence. Applies the
    generic ``key=value``/URL-credential redactor, strips signed query params
    (``?X-Amz-Signature=…`` etc.) from any embedded URL via
    ``_sanitize_persisted_url`` AND, regardless of URL form (parenthesised or
    scheme-relative), from any surviving ``name=value`` signed/secret token
    (F5), AND the inline-secret regex (Bearer/Basic tokens, PEM blocks) that the
    whitelisted re-admit would otherwise bypass (F3), then bounds the length."""
    text = _redact_security_text(_s(value))
    text = _URL_IN_TEXT_RE.sub(lambda m: _sanitize_persisted_url(m.group(0)), text)
    # Full-redact inline secrets (Bearer/Basic tokens, PEM blocks) BEFORE the
    # signed-param sub. The signed-param sub's value class would otherwise
    # consume the `Bearer`/`-----BEGIN` marker as a param "value" and defang
    # this check, letting a `<signedname>=Bearer <token>` secret persist (F-1).
    if _PEM_OR_SECRET_VALUE_RE.search(text[:4096]):
        text = "[REDACTED]"
    text = _SIGNED_QUERY_PARAM_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    return text[:limit]


def _sanitize_authorization_record(auth: Any) -> Optional[Dict[str, Any]]:
    """Whitelist an authorization record for persistence. The generic secret
    stripper removes any key named ``authorization`` (normally a Bearer
    credential); this re-admits ONLY our structured, type-checked record with a
    valid asserted basis and keeps verified_* independent of the asserted claim."""
    if not isinstance(auth, dict):
        return None
    basis = _s(auth.get("asserted_basis")).strip().lower()
    if basis not in RECOVER_AUTH_BASES:
        return None
    verified = bool(auth.get("verified"))
    vbasis = _s(auth.get("verified_basis")).strip().lower()
    vev = auth.get("verified_evidence")
    return {
        "asserted_basis": basis,
        "asserted_note": _scrub_authz_text(auth.get("asserted_note"), 1000),
        "verified": verified,
        "verified_basis": (vbasis or None) if verified else None,
        "verified_evidence": (_scrub_authz_text(vev, 500) if vev else None) if verified else None,
        "platform": _s(auth.get("platform")).strip().lower()[:40],
        "recorded_at": _s(auth.get("recorded_at"))[:40],
    }


def _write_provenance(staged_file: str, record: Dict[str, Any]) -> str:
    """Persist provenance next to the staged file for a later import to consume.
    Never contains cookie contents, secret keys, or URL query tokens."""
    clean_rec = _strip_secret_fields_recursive(dict(record or {}), set())
    # Re-admit the whitelisted authorization record (the generic stripper drops
    # the 'authorization' key as if it were a Bearer credential).
    auth_rec = _sanitize_authorization_record((record or {}).get("authorization"))
    if auth_rec is not None and isinstance(clean_rec, dict):
        clean_rec["authorization"] = auth_rec
    if isinstance(clean_rec, dict) and clean_rec.get("source_url"):
        clean_rec["source_url"] = _sanitize_persisted_url(clean_rec.get("source_url"))
    staged = Path(staged_file)
    sidecar = staged.with_suffix(staged.suffix + ".recover.json")
    data = json.dumps(clean_rec, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        return _atomic_write_in_recovered(staged.parent, sidecar.name, data)
    except OSError:
        return ""


def _atomic_write_in_recovered(parent: Path, name: str, data: bytes) -> str:
    """Write ``data`` to ``parent/name`` with the FULL parent chain checked for
    symlinks and no path component ever followed through a symlink (Finding A).

    The earlier implementation set ``O_NOFOLLOW`` on the final component only, so
    a parent-dir symlink could redirect the write and ``O_TRUNC`` on a
    pre-planted hard-linked sidecar could clobber a file outside staging. Here
    every parent is symlink-checked and the file is produced by creating a fresh
    ``O_EXCL`` temp in the staged directory and atomically ``os.replace``-ing it
    over the target. ``os.replace`` swaps the directory entry: it never truncates
    the old inode (a hard link aliased to a library file keeps its content) and
    never writes through a symlink target, so the sidecar write can neither be
    redirected outside its own staged directory nor clobber an aliased file.

    #793 R1: on Linux the directory is opened by descending from the TRUSTED
    validated downloads-root fd one component at a time with
    ``O_DIRECTORY|O_NOFOLLOW`` (via the reviewed
    ``composite_workflows._staging_dir_fd`` walk), INCLUDING the ``recovered``
    component itself, so a parent directory -- or ``recovered`` itself -- swapped
    to a symlink in the window between the symlink-chain check and the open is
    refused by the KERNEL atomically; there is no check-then-open gap for a live
    racing writer to exploit. The recovered root is not re-resolved by pathname
    (which would collapse a racing swap of the recovered component). When the
    staged dir is not confinable under ``<downloads>/recovered`` it FAILS CLOSED
    rather than writing by path. The Windows/no-dir_fd dev fallback keeps the
    resolve+confine + O_EXCL temp + atomic ``os.replace`` path (best-effort, not
    the deploy target)."""
    if "/" in name or "\\" in name or "\x00" in name or name in ("", ".", ".."):
        raise OSError("unsafe sidecar name")
    if _has_symlink_in_chain(parent):
        raise OSError("refusing symlinked provenance directory")
    resolved_parent = parent.resolve(strict=True)
    final_path = str(resolved_parent / name)
    tmp_name = f".{name}.{uuid.uuid4().hex}.tmp"

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    # POSIX os.rename atomically replaces the destination and supports dir_fd;
    # os.replace does not register dir_fd support on CPython, so the Linux path
    # below uses os.rename for the atomic swap.
    use_dirfd = (os.open in os.supports_dir_fd) and (os.rename in os.supports_dir_fd)

    # #793 R1: confinement under <downloads>/recovered is required on EVERY path
    # (Codex/QA #797) -- compute it regardless of dir_fd support and FAIL CLOSED
    # when the staged dir is not under recovered, so neither the hardened walk nor
    # the no-dir_fd fallback can ever write outside staging (provenance is always
    # staged under recovered in production).
    try:
        dl_anchor = Path(validated_downloads_root()).resolve()
        rel = resolved_parent.relative_to(dl_anchor).parts
    except (OSError, ValueError):
        rel = ()
    if not rel or rel[0] != "recovered":
        raise OSError("provenance directory is not under the recovered staging root")

    if not use_dirfd:
        # No-dir_fd fallback (Windows dev): the staged dir is confirmed under
        # recovered above; create an O_EXCL temp and atomically replace, so a
        # symlinked/hard-linked target is not followed or clobbered. O_NOFOLLOW
        # is a no-op where unsupported, but os.replace never follows the
        # final-component symlink. (No kernel no-follow descent here; dir_fd is
        # unavailable on this host, which is not the Linux deploy target.)
        tmp_path = str(resolved_parent / tmp_name)
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
        wrote = False
        try:
            _write_all(fd, data)
            wrote = True
        finally:
            os.close(fd)
            if not wrote:
                # A partial/failed write must never become the final file.
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        try:
            os.replace(tmp_path, final_path)
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return final_path

    # Linux hardened path: descend from the trusted downloads-root anchor with
    # O_DIRECTORY|O_NOFOLLOW per component (reusing the reviewed
    # composite_workflows._staging_dir_fd walk), so a parent dir swapped to a
    # symlink after the symlink-chain check above is refused by the kernel -- no
    # check-then-open gap. The O_EXCL temp + atomic rename within that dir_fd are
    # unchanged.
    from backend import composite_workflows
    try:
        with composite_workflows._staging_dir_fd(dl_anchor, rel) as dir_fd:
            tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
                          0o600, dir_fd=dir_fd)
            wrote = False
            try:
                _write_all(tfd, data)
                os.fsync(tfd)
                wrote = True
            finally:
                os.close(tfd)
                if not wrote:
                    try:
                        os.unlink(tmp_name, dir_fd=dir_fd)
                    except OSError:
                        pass
            try:
                os.rename(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except OSError:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
                raise
    except ValueError as exc:
        # a symlinked/non-directory parent component was refused mid-walk
        raise OSError(str(exc)) from exc
    return final_path


# ── recovery-job persistence & retries (Phase 2 #7) ──
_RECOVER_RUNS_FILENAME = "recover_runs.json"
_RECOVER_RUNS_LOCK = threading.Lock()
_MAX_RECOVER_RUNS = 100
_ALLOWED_PERSISTED_RUN_KEYS = frozenset({
    "run_id",
    "job_id",
    "status",
    "cookie_state",
    "urls",
    "recovered_count",
    "failed_count",
    "imported_count",
    "skipped_existing_count",
    "import_failed_count",
    "recovered",
    "failed",
    "imported",
    "skipped_existing",
    "import_failed",
    "playlist_coverage",
    "authorization",
    "retry_of",
    "retry_count",
    "created_at",
    "updated_at",
})


def _sanitize_persisted_run(run_record: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure persisted run records contain zero credentials, cookies, URL query
    tokens, or secret keys across all top-level and nested structures."""
    raw = _strip_secret_fields_recursive(dict(run_record or {}), set())
    if not isinstance(raw, dict):
        return {}
    rec: Dict[str, Any] = {
        k: v for k, v in raw.items() if k in _ALLOWED_PERSISTED_RUN_KEYS
    }
    # Re-admit the run-level authorization record (stripped by the generic
    # secret stripper above, which removes any key named 'authorization').
    top_auth = _sanitize_authorization_record((run_record or {}).get("authorization"))
    if top_auth is not None:
        rec["authorization"] = top_auth
    if isinstance(rec.get("urls"), list):
        rec["urls"] = [
            _sanitize_persisted_url(u)
            for u in rec["urls"]
            if _sanitize_persisted_url(u)
        ]
    for list_key in ("recovered", "failed", "imported", "skipped_existing", "import_failed"):
        items = rec.get(list_key)
        if not isinstance(items, list):
            continue
        # Originals (index-aligned with the stripped list) so per-item
        # authorization can be re-admitted after the generic strip removed it.
        orig_items = (run_record or {}).get(list_key)
        orig_items = orig_items if isinstance(orig_items, list) else []
        cleaned_items: List[Dict[str, Any]] = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            c_item = dict(item)
            for url_field in ("url", "source_url", "webpage_url"):
                if url_field in c_item and c_item[url_field]:
                    c_item[url_field] = _sanitize_persisted_url(c_item[url_field])
            for text_field in ("message", "error", "action"):
                if text_field in c_item and c_item[text_field]:
                    c_item[text_field] = _redact_security_text(_s(c_item[text_field]))[:400]
            orig = orig_items[i] if i < len(orig_items) and isinstance(orig_items[i], dict) else {}
            item_auth = _sanitize_authorization_record(orig.get("authorization"))
            if item_auth is not None:
                c_item["authorization"] = item_auth
            cleaned_items.append(c_item)
        rec[list_key] = cleaned_items
    return rec


def _upsert_recover_run(run_record: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically persist or update a recovery run record in WEB_MANAGER_DATA_DIR
    using WebManagerConfigStore."""
    from backend.web_manager_config_store import WebManagerConfigStoreError, get_config_store

    clean_run = _sanitize_persisted_run(run_record)
    run_id = _s(clean_run.get("run_id")).strip()
    if not run_id:
        return clean_run

    with _RECOVER_RUNS_LOCK:
        try:
            store = get_config_store()
            for _attempt in range(3):
                existing_rec = store.read_text_record(_RECOVER_RUNS_FILENAME)
                rev = existing_rec.get("revision") if existing_rec.get("exists") else None
                raw_text = existing_rec.get("content")
                data = {"runs": []}
                if raw_text:
                    try:
                        parsed = json.loads(raw_text)
                        if isinstance(parsed, dict) and isinstance(parsed.get("runs"), list):
                            data = parsed
                    except Exception:
                        data = {"runs": []}
                runs: List[Dict[str, Any]] = [
                    r for r in data.get("runs") or [] if isinstance(r, dict) and _s(r.get("run_id"))
                ]
                replaced = False
                for idx, existing in enumerate(runs):
                    if _s(existing.get("run_id")) == run_id:
                        merged = {**existing, **clean_run, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
                        runs[idx] = _sanitize_persisted_run(merged)
                        clean_run = runs[idx]
                        replaced = True
                        break
                if not replaced:
                    now_str = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                    clean_run.setdefault("created_at", now_str)
                    clean_run["updated_at"] = now_str
                    runs.insert(0, clean_run)
                runs = runs[:_MAX_RECOVER_RUNS]
                try:
                    store.save_json(
                        _RECOVER_RUNS_FILENAME,
                        {"version": 1, "runs": runs},
                        is_secret=False,
                        expected_revision=rev,
                    )
                    break
                except WebManagerConfigStoreError:
                    continue
        except Exception:
            pass
    return clean_run


def recover_list_runs(*, limit: int = 50) -> Dict[str, Any]:
    """Return persisted recovery runs (most recent first)."""
    from backend.web_manager_config_store import get_config_store

    bounded_limit = max(1, min(int(limit or 50), _MAX_RECOVER_RUNS))
    with _RECOVER_RUNS_LOCK:
        try:
            data = get_config_store().load_json(_RECOVER_RUNS_FILENAME, default={"runs": []})
        except Exception:
            data = {"runs": []}
    runs = [
        _sanitize_persisted_run(r)
        for r in ((data or {}).get("runs") or [])
        if isinstance(r, dict) and _s(r.get("run_id"))
    ]
    return {
        "ok": True,
        "total": len(runs),
        "runs": runs[:bounded_limit],
    }


def recover_get_run(run_id: str) -> Optional[Dict[str, Any]]:
    """Lookup a single persisted recovery run by ``run_id``."""
    target = _s(run_id).strip()
    if not target:
        return None
    listing = recover_list_runs(limit=_MAX_RECOVER_RUNS)
    for run in listing.get("runs") or []:
        if _s(run.get("run_id")) == target:
            return run
    return None


# ── URL -> staging-segment map: resume a prior run's partial/finished file ──
# A fresh job run_id is minted per POST /api/recover/fetch (correct: each POST is
# its own run RECORD). The per-URL STAGING segment, however, is kept stable
# across requests so a re-fetch of the same URL resumes the SAME staging dir —
# letting continuedl pick up a leftover .part and the crash re-scan find an
# already-finished file — instead of starting a new dir and re-downloading, and
# so stale per-run dirs stop accumulating under DOWNLOADS_ROOT/recovered
# (F-467-1).
_RECOVER_URL_MAP_FILENAME = "recover_url_runs.json"
_RECOVER_URL_MAP_LOCK = threading.Lock()
_MAX_RECOVER_URL_MAP = 1000


def _load_recover_url_map() -> Optional[Dict[str, str]]:
    """Current sanitized-URL -> staging-segment map.

    Returns ``None`` on a read error (store unavailable / unreadable), which the
    caller must treat as "live set unknown" — distinct from ``{}`` (a genuinely
    empty but successfully-read map). Pruning bails on ``None`` so a transient
    read failure can never be mistaken for "nothing is referenced".
    """
    from backend.web_manager_config_store import get_config_store
    try:
        data = get_config_store().load_json(_RECOVER_URL_MAP_FILENAME, default={"map": {}})
    except Exception:
        return None
    raw = (data or {}).get("map")
    if not isinstance(raw, dict):
        return {}
    return {_s(k): _s(v) for k, v in raw.items() if _s(k) and _s(v)}


def _recover_segment_for_url(url: str) -> str:
    """Return the persisted staging segment for ``url`` (keyed by its sanitized
    form), minting and persisting a fresh one on first sight. A later re-request
    of the same URL gets the SAME segment -> the same staging dir -> resume, not
    re-download (F-467-1). Falls back to a one-off id on any store error."""
    key = _sanitize_persisted_url(url)
    if not key:
        return uuid.uuid4().hex
    from backend.web_manager_config_store import WebManagerConfigStoreError, get_config_store
    with _RECOVER_URL_MAP_LOCK:
        try:
            store = get_config_store()
            for _attempt in range(3):
                rec = store.read_text_record(_RECOVER_URL_MAP_FILENAME)
                rev = rec.get("revision") if rec.get("exists") else None
                raw_text = rec.get("content")
                mapping: Dict[str, str] = {}
                if raw_text:
                    try:
                        parsed = json.loads(raw_text)
                        if isinstance(parsed, dict) and isinstance(parsed.get("map"), dict):
                            mapping = {
                                _s(k): _s(v)
                                for k, v in parsed["map"].items()
                                if _s(k) and _s(v)
                            }
                    except Exception:
                        mapping = {}
                existing = mapping.get(key)
                if existing:
                    return existing
                segment = uuid.uuid4().hex
                mapping[key] = segment
                if len(mapping) > _MAX_RECOVER_URL_MAP:
                    # Drop oldest insertions (dicts preserve order); a dropped URL
                    # only loses resume, never correctness.
                    for stale in list(mapping)[: len(mapping) - _MAX_RECOVER_URL_MAP]:
                        mapping.pop(stale, None)
                try:
                    store.save_json(
                        _RECOVER_URL_MAP_FILENAME,
                        {"version": 1, "map": mapping},
                        is_secret=False,
                        expected_revision=rev,
                    )
                    return segment
                except WebManagerConfigStoreError:
                    continue  # lost a revision race; re-read and retry
        except Exception:
            pass
    return uuid.uuid4().hex


def _prune_orphan_recover_dirs() -> int:
    """Remove stale per-run staging dirs under ``DOWNLOADS_ROOT/recovered`` that
    are not referenced by the URL->segment map AND hold no finished audio (only
    empties or leftover ``.part``/``.ytdl``). Never touches a referenced dir or
    one holding a real staged file, and never leaves the recovered/ tree, so the
    user's library is never at risk (F-467-1). Returns the count removed."""
    import shutil
    try:
        base = (Path(validated_downloads_root()) / "recovered").resolve()
    except Exception:
        return 0
    if not base.is_dir():
        return 0
    url_map = _load_recover_url_map()
    if url_map is None:
        # Read error: the live set is UNKNOWN. Bail without deleting anything
        # rather than treat "no map" as "nothing is referenced" and delete a dir
        # a concurrent/pending run is still resuming.
        return 0
    live = set(url_map.values())
    removed = 0
    try:
        platform_dirs = [p for p in base.iterdir() if p.is_dir()]
    except OSError:
        return 0
    for platform_dir in platform_dirs:
        try:
            children = [c for c in platform_dir.iterdir() if c.is_dir()]
        except OSError:
            continue
        for child in children:
            if child.name in live:
                continue  # referenced by an active/resumable URL — keep
            try:
                resolved = child.resolve()
            except OSError:
                continue
            # Confinement: only ever delete strictly inside recovered/.
            if base not in resolved.parents:
                continue
            try:
                entries = list(child.iterdir())
            except OSError:
                continue
            # Immediate files only (not nested): a recover staging dir is flat --
            # yt-dlp writes the audio and its sidecar directly into it -- so a
            # top-level scan is enough to tell "holds recovered audio" from
            # "empty / .part-only". If the layout ever gains subdirectories this
            # guard must recurse before any dir is removed.
            if any(e.is_file() and e.suffix.lower() in _RECOVER_AUDIO_EXT for e in entries):
                continue  # holds recovered audio -- never delete it
            try:
                shutil.rmtree(child)
                removed += 1
            except OSError:
                continue
    return removed


# ── fetch + stage job ──
def _recover_stage_dir(platform: str, run_id: str) -> str:
    """Per-run staging dir: DOWNLOADS_ROOT/recovered/<platform>/<run_id>. The
    run_id segment isolates concurrent recover-fetch jobs so two jobs on the
    same platform can never select, delete or mislabel each other's files
    (F8 / staging race)."""
    root = validated_downloads_root()
    segment = _download_folder_segment(platform) or "other"
    safe_run = _download_folder_segment(run_id) or "run"
    return str(_download_dest_under(root, "recovered", segment, safe_run))


def _audio_files_in(dest_dir: str) -> List[str]:
    """Audio files directly in ``dest_dir`` (a per-run isolated dir), by the
    recover extension superset (F10)."""
    try:
        return sorted(
            str(p) for p in Path(dest_dir).iterdir()
            if p.is_file() and p.suffix.lower() in _RECOVER_AUDIO_EXT
        )
    except OSError:
        return []


def _has_partial_file(dest_dir: str) -> bool:
    try:
        return any(
            p.is_file() and (p.suffix.lower() in (".part", ".ytdl") or p.name.lower().endswith(".part"))
            for p in Path(dest_dir).iterdir()
        )
    except OSError:
        return False


def _recover_fetch_one(url: str, log: list, *, run_id: str = "",
                       ydl_module: Any = None,
                       auth_basis: str = "", auth_note: str = "") -> Dict[str, Any]:
    url = _s(url).strip()
    run_id = _s(run_id).strip() or uuid.uuid4().hex
    host = _host_of(url)
    platform = _platform_for_host(host)
    # Asserted-only authorization so EVERY outcome carries the record, even ones
    # that fail before the probe can supply the immutable identifiers that
    # own_account verification needs (claim never dropped, F4).
    asserted_auth = evaluate_recover_authorization(auth_basis, auth_note, platform=platform)
    try:
        check_ytdlp_target(url)
    except YtdlpTargetRejected as exc:
        log.append(f"  [recover] Rejected target: {exc}")
        return {"url": url, "recovered": False, "category": "misconfig",
                "provenance_status": "unavailable", "authorization": asserted_auth,
                "action": "Use an allowlisted public YouTube/SoundCloud URL.", "message": _s(exc)}

    if _is_youtube_host(host):
        try:
            _require_ytdlp_js_runtime()
        except RuntimeError as exc:
            fail_info = _fail_from(exc)
            return {"url": url, "recovered": False, "authorization": asserted_auth,
                    "provenance_status": classify_media_provenance(error_category=fail_info["category"]),
                    **fail_info}

    probe = recover_probe(url, ydl_module=ydl_module)
    if not probe.get("ok"):
        cat = _s(probe.get("category") or "unknown")
        return {"url": url, "recovered": False,
                "category": cat, "authorization": asserted_auth,
                "provenance_status": _s(probe.get("provenance_status")) or classify_media_provenance(error_category=cat),
                "action": classify_recover_error(probe.get("error") or probe.get("message") or "").get("action", ""),
                "message": _s(probe.get("error") or probe.get("message"))}
    # A collection URL (channel/user/playlist/set) is refused in the single-item
    # path: enumerate it first, then fetch each item URL, so every child is
    # guard-checked and individually integrity/provenance-gated (F3).
    if probe.get("is_collection"):
        log.append(f"  [recover] Refusing collection URL in fetch: {_sanitize_persisted_url(url) or url}")
        return {"url": url, "recovered": False, "category": "collection",
                "provenance_status": "accessible", "authorization": asserted_auth,
                "action": "Enumerate this channel/playlist first, then fetch the individual item URLs.",
                "message": f"URL is a collection of {probe.get('entry_count', 0)} item(s), not a single upload"}

    stream_diag = probe.get("stream_diagnostics") if isinstance(probe.get("stream_diagnostics"), dict) else {}
    if stream_diag.get("drm_status") == "protected":
        log.append(f"  [recover] Refusing DRM-protected stream ({', '.join(stream_diag.get('key_systems') or ['DRM'])}): {_sanitize_persisted_url(url) or url}")
        return {
            "url": url,
            "recovered": False,
            "category": "genuinely-DRM",
            "provenance_status": "genuinely-DRM",
            "stream_diagnostics": stream_diag,
            "authorization": asserted_auth,
            "action": "This item is DRM/EME protected; recover it from the account owner's own source, not here.",
            "message": "all available streams are DRM/EME protected",
        }

    # Authorization: the user's asserted basis, with independent verification for
    # own_account against the owned-accounts allowlist (the probe's uploader /
    # webpage_url is the independent evidence). Recorded distinctly on the
    # provenance sidecar; never gates the fetch itself (DRM refusal stays above).
    authorization = evaluate_recover_authorization(
        auth_basis, auth_note,
        platform=platform,
        uploader=_s(probe.get("uploader")),
        webpage_url=_s(probe.get("webpage_url") or url),
        channel_id=_s(probe.get("channel_id")),
        uploader_id=_s(probe.get("uploader_id")),
        channel_url=_s(probe.get("channel_url")),
        uploader_url=_s(probe.get("uploader_url")),
        source_license=_s(probe.get("license")),
    )

    plan = _recover_format_plan(host, probe)
    expected_duration = probe.get("duration")

    stage_dir = _recover_stage_dir(platform, run_id)
    make_app_download_dir(stage_dir)
    outtmpl = _ytdlp_outtmpl(stage_dir, "%(title).120s [%(id)s].%(ext)s")

    opts: Dict[str, Any] = {
        "format": plan["format"],
        "postprocessors": [],  # keep the original container UNCHANGED (no transcode)
        "outtmpl": outtmpl,
        "logger": _YtdlpJobLogger(log, {"count": 0}),
        "quiet": True,
        "no_warnings": False,
        "ignoreerrors": False,
        "socket_timeout": 30,
        # A single-item URL only; a stray &list= never expands to a playlist.
        "noplaylist": True,
        # Resume (#5): continue partial downloads and retry fragments.
        "continuedl": True,
        "nopart": False,
        "retries": 5,
        "fragment_retries": 10,
        "file_access_retries": 3,
        "js_runtimes": _ytdlp_js_runtime_options(),
        "remote_components": _ytdlp_remote_components(),
    }
    _ytdlp_apply_source_network_options(opts, "ytdlp" if _is_youtube_host(host) else "", log)
    auth = _recover_apply_owner_cookies(opts, log)

    log.append(f"  [recover] Fetching {_sanitize_persisted_url(url) or url} ({plan['note']})")
    try:
        yt_dlp = _yt_dlp_module(ydl_module)
        with yt_dlp.YoutubeDL(ytdlp_guarded_options(opts, [url])) as ydl:
            ydl.download([url])
    except YtdlpTargetRejected as exc:
        return {"url": url, "recovered": False, "category": "misconfig",
                "provenance_status": "unavailable", "authorization": authorization,
                "action": "Use an allowlisted public URL.", "message": _s(exc)}
    except Exception as exc:  # noqa: BLE001
        # A crash after a complete download but before provenance is retried
        # safely below: the isolated dir is re-scanned for a finished file.
        if not _audio_files_in(stage_dir):
            fail_info = _fail_from(exc)
            return {"url": url, "recovered": False, "authorization": authorization,
                    "provenance_status": classify_media_provenance(error_category=fail_info["category"]),
                    **fail_info}
        log.append(f"  [recover] Download reported an error but a staged file exists; validating it: {exc}")

    # Every audio file in the isolated run dir belongs to THIS run, so a scan
    # (not a before/after diff) finds the finished file even on a crash-retry
    # where it already exists (F5/F13), and never picks up another job's file
    # (F8). With noplaylist + collection refusal this is normally exactly one.
    produced = _audio_files_in(stage_dir)
    if not produced:
        if _has_partial_file(stage_dir):
            return {"url": url, "recovered": False, "category": "integrity",
                    "provenance_status": "unavailable", "authorization": authorization,
                    "action": "Re-fetch; only a partial (.part) download remains.",
                    "message": "only a leftover partial download (.part) is present"}
        return {"url": url, "recovered": False, "category": "format",
                "provenance_status": "unsupported-format", "authorization": authorization,
                "action": "No audio file was produced; check the requested format.",
                "message": "no audio file produced"}

    staged_ok: List[Dict[str, Any]] = []
    last_fail = ""
    for staged in produced:
        integrity = recover_integrity_check(staged, expected_duration)
        if not integrity.get("ok"):
            last_fail = _s(integrity.get("reason"))
            try:
                os.remove(staged)
            except OSError:
                pass
            log.append(f"  [recover] Integrity gate failed for {Path(staged).name}: {last_fail}")
            continue
        # Losslessness from the ACTUAL file's codec/ext, not a blanket flag (F4).
        probe_media = inspect_audio_file(staged)
        lossless = _codec_is_lossless(probe_media.get("codec"), Path(staged).suffix)
        quality = "original" if (plan["quality"] in ("original", "stream") and lossless) else plan["quality"]
        record = {
            "source_platform": platform,
            "source_url": probe.get("webpage_url") or url,
            "uploader": probe.get("uploader", ""),
            # Immutable identifiers persisted as the independent evidence an
            # import re-derives own_account verification from (never a client
            # value, never the mutable display name).
            "channel_id": _s(probe.get("channel_id")),
            "uploader_id": _s(probe.get("uploader_id")),
            "channel_url": _sanitize_persisted_url(_s(probe.get("channel_url"))),
            "uploader_url": _sanitize_persisted_url(_s(probe.get("uploader_url"))),
            "title": probe.get("title", ""),
            "retrieved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z") or time.strftime("%Y-%m-%dT%H:%M:%S"),
            "source_license": _s(probe.get("license")),
            "source_license_url": _sanitize_persisted_url(_s(probe.get("license_url"))),
            "authorized_access": bool(auth),
            "quality": quality,
            "lossless": lossless,
            "codec": _s(probe_media.get("codec")),
            "duration": integrity.get("duration"),
            "run_id": run_id,
            "provenance_status": "recovered",
            "authorization": authorization,
            "stream_diagnostics": {
                "protocols": stream_diag.get("protocols") or [],
                "manifest_types": stream_diag.get("manifest_types") or [],
                "drm_status": stream_diag.get("drm_status") or "none",
            },
        }
        sidecar = _write_provenance(staged, record)
        if not sidecar:
            # Provenance is required: without it a later import cannot trust the
            # file, so the item FAILS and the orphan is removed (F11).
            last_fail = "could not persist provenance sidecar"
            try:
                os.remove(staged)
            except OSError:
                pass
            log.append(f"  [recover] Provenance write failed for {Path(staged).name}; discarded")
            continue
        log.append(f"  [recover] Staged {Path(staged).name} (quality={quality}, lossless={lossless})")
        staged_ok.append({
            "staged_file": staged,
            "provenance": sidecar,
            "quality": quality,
            "lossless": lossless,
            "duration": integrity.get("duration"),
            "title": probe.get("title", ""),
            "uploader": probe.get("uploader", ""),
        })

    if not staged_ok:
        return {"url": url, "recovered": False, "category": "integrity",
                "provenance_status": "unavailable", "authorization": authorization,
                "action": "Re-fetch; the staged file was truncated, corrupt, or could not be recorded.",
                "message": last_fail or "no valid audio file could be staged"}

    first = staged_ok[0]
    return {
        "url": url,
        "recovered": True,
        "provenance_status": "recovered",
        "staged_file": first["staged_file"],
        "staged_files": [s["staged_file"] for s in staged_ok],
        "provenance": first["provenance"],
        "quality": first["quality"],
        "lossless": first["lossless"],
        "duration": first["duration"],
        "title": first.get("title", ""),
        "uploader": first.get("uploader", ""),
        "authorized_access": bool(auth),
        "authorization": authorization,
    }


def _fail_from(exc: Any) -> Dict[str, str]:
    info = classify_recover_error(exc)
    return {"category": info["category"], "action": info["action"], "message": info["message"]}


# ── Phase 2 #8, #9, #10: Audio verification, AcoustID/MB matching, Beets import & playlist coverage ──
def _has_symlink_in_chain(path: Path) -> bool:
    for candidate in (path, *path.parents):
        try:
            if candidate.exists() and (candidate.is_symlink() or os.path.islink(str(candidate))):
                return True
        except OSError:
            return True
    return False


def _open_recovered_leaf_readonly(path: str) -> Optional[int]:
    """Open ``path`` READ-ONLY and return a pinned
    ``O_RDONLY|O_NOFOLLOW|O_NONBLOCK`` fd, or ``None`` to fail closed.

    The read twin of ``_open_recovered_file_for_inplace_write`` (#860 follow-up,
    QA findings 1 & 2). The recover reads previously opened BY PATHNAME with leaf
    ``O_NOFOLLOW``, which refuses only a symlinked FINAL component: a PARENT
    directory swapped to a symlink after the symlink-chain check could still
    redirect the read. Here, on Linux, the leaf is opened by descending from the
    TRUSTED validated downloads-root fd one component at a time with
    ``O_DIRECTORY|O_NOFOLLOW`` (reusing the reviewed
    ``composite_workflows._staging_dir_fd`` walk), INCLUDING the ``recovered``
    component itself, then opening the leaf ``dir_fd``-relative with
    ``O_NOFOLLOW`` -- so a leaf OR a parent-component symlink swapped in after the
    check is refused ATOMICALLY by the kernel; there is no check-then-open gap.

    Confinement under ``DOWNLOADS_ROOT/recovered`` (and out of ``MUSIC_ROOT``) is
    intrinsic, not an extra: the descent's trusted anchor IS the downloads root,
    so a path that is not lexically under ``recovered`` has no safe anchor to
    descend from and fails closed. The downloads root is NOT re-resolved into the
    staged path (which would collapse a racing swap of the ``recovered``
    component). ``O_NONBLOCK`` keeps a planted FIFO from blocking the open before
    the caller's ``S_ISREG`` reject. The Windows/no-dir_fd dev fallback keeps the
    resolve+confine ``os.open(str(resolved))`` path (best-effort, not the deploy
    target).

    The resolved, request-derived path reaches ``os.open`` only after the
    ``recovered`` containment gate above, which is the py/path-injection barrier
    (see docs/security CodeQL dispositions): a new alert on this ``os.open`` is
    the expected barrier-internal modeling FP."""
    raw = _s(path).strip()
    if not raw or "\x00" in raw:
        return None
    p = Path(raw)
    if _has_symlink_in_chain(p):
        return None
    try:
        resolved = p.resolve(strict=True)
        recovered_root = (Path(validated_downloads_root()) / "recovered").resolve()
        if resolved != recovered_root and recovered_root not in resolved.parents:
            return None
        music_root = Path(MUSIC_ROOT).resolve()
        if resolved == music_root or music_root in resolved.parents:
            return None
    except (OSError, RuntimeError):
        # OSError: resolve()/stat failures (incl. an ELOOP symlink loop).
        # RuntimeError (NB2): validated_downloads_root() raises it in a
        # setup-blocked/unsafe-config state (#251 F-1, app_runtime ~365);
        # catch it so a blocked config fails CLOSED cleanly (return None)
        # instead of propagating out of the read sink.
        return None
    # NB1 (fail-closed hardening): the dir-fd descent below walks the ORIGINAL
    # request components, but os.path.normpath collapses ".." LEXICALLY, so a
    # component like "a" in "recovered/a/../track" is never walked -- a
    # parent-swap of "a" in the check->resolve() window would escape the atomic
    # per-component O_NOFOLLOW refusal. Refuse any ".."-containing request path,
    # or one whose lexical normpath diverges from the resolved, symlink-free form
    # the caller passed. Real callers pass already-resolve()d, ".."-free paths
    # (normpath == resolved), so this never changes their behavior.
    if ".." in p.parts or os.path.normpath(str(p)) != str(resolved):
        return None
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    use_dirfd = os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")
    try:
        if use_dirfd:
            from backend import composite_workflows
            dl_anchor = Path(validated_downloads_root()).resolve()
            # NB1: descend the ORIGINAL symlink-free components (the ones
            # _has_symlink_in_chain validated above), NOT resolved's. A parent
            # swapped to a symlink pointing at a decoy INSIDE recovered in the
            # window BETWEEN that check and resolve() is collapsed by resolve(),
            # so resolved's parts would be the decoy's REAL components and the
            # descent would walk the decoy (confinement + the #793 inode pin
            # still catch it, but the walk should not be redirected at all).
            # os.path.normpath is lexical only -- no filesystem access, no
            # symlink following -- so on the symlink-free chain it equals
            # resolved and the benign / after-resolve-swap paths are unchanged,
            # while a between-check-and-resolve parent swap is now refused
            # atomically by the per-component O_NOFOLLOW descent on the original
            # component. relative_to() raises ValueError (caught below) if the
            # original path is not lexically under the downloads root.
            rel_parts = Path(os.path.normpath(str(p))).relative_to(dl_anchor).parts
            if not rel_parts or rel_parts[0] != "recovered":
                return None
            with composite_workflows._staging_dir_fd(dl_anchor, rel_parts[:-1]) as parent_fd:
                return os.open(rel_parts[-1], open_flags, dir_fd=parent_fd)
        # Windows dev fallback: resolve+confine (validated above); dir_fd /
        # O_NOFOLLOW no-follow semantics are a no-op on this host.
        return os.open(str(resolved), open_flags)
    except (OSError, RuntimeError, ValueError, IndexError):
        # RuntimeError (NB2): the second validated_downloads_root() call in the
        # dir-fd branch can also raise it under a setup-blocked config -> None.
        return None


def _read_regular_file_nofollow(path: Path, *, max_bytes: int = 1024 * 1024) -> Optional[str]:
    """Read a small regular file through a dir-fd-relative ``O_NOFOLLOW`` fd and
    decode as UTF-8, or return ``None`` to fail closed.

    Eliminates the check-then-read gap at the provenance-sidecar read: a
    symlink-check-then-``read_text`` lets a local writer swap the path to a
    symlink between the check and the read. The fd is opened by
    ``_open_recovered_leaf_readonly``, which descends from the trusted
    downloads-root fd with ``O_DIRECTORY|O_NOFOLLOW`` per component and opens the
    leaf ``O_NOFOLLOW``, so neither a leaf NOR a PARENT-component symlink swap can
    redirect the read (#860 follow-up). The bytes returned are read from that
    SAME open fd, so the symlink refusal and the read describe one file. ``fstat``
    + ``S_ISREG`` reject a FIFO/dir (``O_NONBLOCK`` keeps a planted FIFO from
    blocking the open); ``max_bytes`` caps a hostile oversized sidecar."""
    fd = _open_recovered_leaf_readonly(str(path))
    if fd is None:
        return None
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            return None
        data = b""
        while len(data) <= max_bytes:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            data += chunk
        if len(data) > max_bytes:
            return None
        return data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)


def _staged_identity_pin(path: str) -> Optional[Dict[str, Any]]:
    """Capture an inode+content identity pin for an already-resolved,
    symlink-free staged file (#793 R2).

    ``verify_and_match_staged_upload`` decides identity from this file's audio
    bytes, but ``_recover_import_one`` later copies it into the library via
    ``beets_adapter.run_import`` (which ingests BY PATH, not by fd). A
    regular-file swap -- a rename onto the path OR an in-place rewrite --
    between verification and that copy would import substituted audio under the
    verified identity. Pinning (st_dev, st_ino, st_size, st_mtime_ns) + a
    streaming sha256 and re-checking it immediately before the copy detects
    both swap shapes. ``st_ctime_ns`` is also pinned: a swap-and-restore that
    rewrites the file with the original content and forges ``st_mtime_ns`` back
    via ``os.utime`` would leave dev/ino/size/sha/mtime matching, but ctime
    (inode change time) bumps on any write and cannot be set by ``os.utime``,
    so including it detects the forgery. fstat + read share ONE fd so the stat
    and the hashed bytes describe the same open file. The fd is opened by
    ``_open_recovered_leaf_readonly``, which descends from the trusted
    downloads-root fd with ``O_DIRECTORY|O_NOFOLLOW`` per component and opens the
    leaf ``O_NOFOLLOW``, so neither a leaf NOR a PARENT-component symlink swap can
    redirect the pinned/hashed bytes (#860 follow-up). Returns ``None`` (treated
    as a fail-closed mismatch by the caller) if the file cannot be pinned."""
    fd = _open_recovered_leaf_readonly(path)
    if fd is None:
        return None
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            return None
        h = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
        return {
            "dev": st.st_dev,
            "ino": st.st_ino,
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "ctime_ns": st.st_ctime_ns,
            "sha256": h.hexdigest(),
        }
    except OSError:
        return None
    finally:
        os.close(fd)


def _validate_staged_recover_file(staged_path: str) -> Tuple[Optional[Path], Optional[Dict[str, Any]], str]:
    """Verify ``staged_path`` is a regular, non-symlink audio file inside
    ``DOWNLOADS_ROOT/recovered`` (never under ``MUSIC_ROOT``) and has a valid
    ``.recover.json`` provenance sidecar."""
    raw = _s(staged_path).strip()
    if not raw or "\x00" in raw:
        return None, None, "staged_file path is required"
    p = Path(raw)
    if _has_symlink_in_chain(p):
        return None, None, "refusing symlinked staged path"
    try:
        resolved = p.resolve(strict=True)
    except OSError:
        return None, None, "staged audio file does not exist"
    if resolved.suffix.lower() not in _RECOVER_AUDIO_EXT:
        return None, None, "staged path is not a supported audio file"

    # Confine the user-provided path to DOWNLOADS_ROOT/recovered (and out of
    # MUSIC_ROOT) BEFORE opening it, so a path derived from request input never
    # reaches os.open unconfined (py/path-injection).
    try:
        music_root = Path(MUSIC_ROOT).resolve()
        if resolved == music_root or music_root in resolved.parents:
            return None, None, "refusing path inside MUSIC_ROOT"
    except Exception:
        pass

    try:
        dl_root = Path(validated_downloads_root()).resolve()
        recovered_dir = dl_root / "recovered"
        # The ``recovered`` root must itself be symlink-free and lexically under
        # the validated DOWNLOADS_ROOT before it is used for confinement. A
        # symlink planted AT ``recovered`` (pointing outside the downloads root)
        # would make ``.resolve()`` below yield the symlink TARGET, so a
        # submitted real-path file under that target passes confinement while
        # physically living outside the validated downloads root. Fail closed.
        if _has_symlink_in_chain(recovered_dir):
            return None, None, "refusing symlinked recovered root"
        recovered_root = recovered_dir.resolve()
        if recovered_root != recovered_dir and dl_root not in recovered_root.parents:
            return None, None, "recovered root escapes DOWNLOADS_ROOT"
        if resolved != recovered_root and recovered_root not in resolved.parents:
            return None, None, "staged path must reside under DOWNLOADS_ROOT/recovered"
    except Exception as exc:
        return None, None, f"staging root validation failed: {exc}"

    # Require a regular file by metadata only (stat on the symlink-free resolved
    # path), never by opening the path here: a stat never blocks, so a FIFO
    # planted with an audio
    # extension cannot stall the worker (``is_file()`` is False for it), and no
    # request-derived path reaches ``os.open`` at validation time. The inode the
    # one in-place mutation operates on is pinned at the write sink itself
    # (``_open_recovered_file_for_inplace_write``, O_NOFOLLOW), which is where a
    # post-validation swap must be caught.
    # Reject hard links: a freshly staged recovery file has a single link. A
    # hard link under recovered/ could point at a MUSIC_ROOT file (same inode,
    # different path, so resolve()/MUSIC_ROOT checks miss it); stamping tags on
    # it would mutate the library file in place, outside the transaction engine.
    try:
        _vst = resolved.stat()
    except OSError:
        return None, None, "cannot stat staged audio file"
    if not _stat.S_ISREG(_vst.st_mode):
        return None, None, "staged path is not a supported audio file"
    if _vst.st_nlink > 1:
        return None, None, "refusing staged file with multiple hard links"

    sidecar_path = resolved.with_suffix(resolved.suffix + ".recover.json")
    if _has_symlink_in_chain(sidecar_path):
        return None, None, "missing .recover.json provenance sidecar"
    # Read the sidecar through a single O_NOFOLLOW fd (see
    # ``_read_regular_file_nofollow``). The previous
    # symlink-check-then-``read_text`` left a TOCTOU gap: a local writer could
    # swap the path to a symlink between the check and the read. The S_ISREG
    # check on the opened fd also replaces the separate ``is_file()`` stat.
    sidecar_raw = _read_regular_file_nofollow(sidecar_path)
    if sidecar_raw is None:
        return None, None, "missing .recover.json provenance sidecar"
    try:
        sidecar = json.loads(sidecar_raw)
    except Exception:
        return None, None, "corrupt .recover.json provenance sidecar"
    if not isinstance(sidecar, dict) or not _s(sidecar.get("source_url")).strip():
        return None, None, "invalid .recover.json provenance sidecar"
    return resolved, sidecar, ""


def verify_and_match_staged_upload(
    staged_path: str,
    *,
    artist_hint: str = "",
    title_hint: str = "",
    album_hint: str = "",
    auth_basis: str = "",
    auth_note: str = "",
) -> Dict[str, Any]:
    """Verify a staged upload's provenance sidecar and audio integrity, then
    resolve identity via AcoustID fingerprinting + MusicBrainz search with a
    safe upload-metadata singleton fallback for original/unreleased tracks."""
    from backend import provider_boundary
    from backend.acoustid_service import _audio_identity_decision
    from backend.playlist_service import _playlist_canonicalize_track
    from helpers_mb import _mb_recording_search

    resolved, sidecar, err = _validate_staged_recover_file(staged_path)
    if resolved is None or sidecar is None:
        # No trustworthy sidecar to verify against: still carry the asserted
        # claim so the outcome is never claim-less (F4).
        return {"ok": False, "error": err, "staged_file": _s(staged_path),
                "authorization": evaluate_recover_authorization(auth_basis, auth_note)}

    # #793 R2: pin the staged file's identity NOW, before ANY byte of it is read
    # to decide identity (integrity probe, codec inspect, the AcoustID fingerprint
    # AND its network lookup, the MusicBrainz search). Capturing the pin here -- at
    # the start of verification rather than at this function's RETURN -- binds the
    # import-time re-check (_recover_import_one) to the bytes that verification
    # acted on. A content swap ANYWHERE from here through the Beets copy therefore
    # fails the re-check, closing the wide verify-internal window (two network
    # round-trips) that a return-time pin would silently bake in.
    verified_pin = _staged_identity_pin(str(resolved))

    # Authorization: independent verification (own_account vs the owned-accounts
    # allowlist, matched against the sidecar's recorded IMMUTABLE identifiers —
    # channel_id/uploader_id/channel_url/uploader_url, never the mutable display
    # name). An asserted-only authorization (verified==False) is NEVER
    # auto-imported — it is forced to review_required. A verified==True claim
    # proceeds through the existing AcoustID/MusicBrainz identity gate below.
    # Computed up front so EVERY outcome below carries the record (F4).
    authorization = evaluate_recover_authorization(
        auth_basis, auth_note,
        platform=_s(sidecar.get("source_platform")),
        uploader=_s(sidecar.get("uploader")),
        webpage_url=_s(sidecar.get("source_url")),
        channel_id=_s(sidecar.get("channel_id")),
        uploader_id=_s(sidecar.get("uploader_id")),
        channel_url=_s(sidecar.get("channel_url")),
        uploader_url=_s(sidecar.get("uploader_url")),
        source_license=_s(sidecar.get("source_license")),
    )

    expected_duration = sidecar.get("duration")
    integrity = recover_integrity_check(str(resolved), expected_duration)
    if not integrity.get("ok"):
        return {
            "ok": False,
            "error": f"integrity check failed: {integrity.get('reason')}",
            "authorization": authorization,
            "staged_file": str(resolved),
        }

    media_info = inspect_audio_file(str(resolved))
    if not media_info.get("ok", True):
        return {
            "ok": False,
            "error": _s(media_info.get("error") or "audio inspection failed"),
            "authorization": authorization,
            "staged_file": str(resolved),
        }

    if not authorization["verified"]:
        try:
            merged = dict(sidecar)
            merged["authorization"] = authorization
            merged["provenance_status"] = "recovered"
            _write_provenance(str(resolved), merged)
        except Exception:
            pass
        return {
            "ok": False,
            "status": "review_required",
            "final_action": "review",
            "identity_status": "unverified",
            "acoustid_status": "not_attempted",
            "authorization": authorization,
            "error": (
                "authorization not independently verified "
                f"(asserted basis '{authorization['asserted_basis'] or 'none'}'); "
                "operator confirmation required before import"
            ),
            "staged_file": str(resolved),
        }

    raw_uploader = _s(artist_hint or sidecar.get("uploader") or "").strip()
    raw_title = _s(title_hint or sidecar.get("title") or resolved.stem).strip()
    canonical = _playlist_canonicalize_track({
        "artist": raw_uploader,
        "title": raw_title,
        "uploader_artist": not bool(artist_hint),
    })
    artist = _s(canonical.get("artist") or raw_uploader or "Unknown Artist").strip()
    title = _s(canonical.get("title") or raw_title or resolved.stem).strip()
    album = _s(album_hint or sidecar.get("album") or title).strip()

    # 1. AcoustID audio fingerprinting + canonical identity decision gate
    identity = _audio_identity_decision(
        str(resolved),
        expected_artist=artist,
        expected_title=title,
    )
    acoustid_status = _s(identity.get("acoustid_status") or "not_attempted").strip().lower()
    identity_status = _s(identity.get("identity_status") or "").strip().lower()
    final_action = _s(identity.get("final_action") or "").strip().lower()
    conflicts = [str(c) for c in (identity.get("conflicts") or []) if c]
    acoustid_mbid = _s(identity.get("mb_recording_id_candidate") or "").strip()
    acoustid_rgid = _s(identity.get("mb_release_group_id_candidate") or "").strip()
    acoustid_score = float(identity.get("acoustid_match_score") or 0.0)
    top_candidates = identity.get("candidates") if isinstance(identity.get("candidates"), list) else []
    top_cand = top_candidates[0] if top_candidates and isinstance(top_candidates[0], dict) else {}

    # Conflict/status token vocabularies. _audio_identity_decision emits
    # acoustid_-PREFIXED tokens for provider/toolchain problems
    # (acoustid_lookup_failed / acoustid_no_fpcalc / acoustid_no_api_key /
    # acoustid_unavailable / acoustid_failed) but BARE tokens when no identity
    # simply exists (no_acoustid_result / no_result / no_match). Normalise the
    # prefix so both shapes classify the same way.
    norm_conflicts = [c.strip().lower().removeprefix("acoustid_") for c in conflicts]

    # "No fingerprint identity exists" -> genuinely original / owner upload.
    # Benign: must fall through to the singleton fallback (never reject, never
    # review).
    no_match_tokens = {"no_acoustid_result", "no_result", "no_match"}
    # "Could not verify" -> provider down / no fpcalc / no api key. Must route to
    # REVIEW: never auto-import unverified audio, and never hard-reject on an
    # outage (a provider outage is not evidence of a wrong identity).
    # Could-not-verify statuses the AcoustID producer actually emits
    # (acoustid_service.ACOUSTID_FAILURE_MESSAGES: not_configured/auth_failed/
    # lookup_failed) route to REVIEW, never a hard identity_conflict. In
    # particular not_configured is the default when ACOUSTID_API_KEY is unset,
    # so a fresh install must not reject every original upload.
    unverifiable_tokens = {"lookup_failed", "not_configured", "auth_failed",
                           "unavailable", "not_attempted", "failed",
                           "no_fpcalc", "no_api_key"}

    # Only a genuine fingerprint-vs-metadata contradiction is a blocking conflict.
    blocking_conflicts = [
        c for c, n in zip(conflicts, norm_conflicts)
        if n not in no_match_tokens and n not in unverifiable_tokens
    ]
    could_not_verify = (
        acoustid_status in unverifiable_tokens
        or any(n in unverifiable_tokens for n in norm_conflicts)
    )

    # Gate 1 (REJECT): respect a canonical reject/conflict decision or a genuine
    # mismatch conflict token. A could-not-verify outage must NOT land here.
    if final_action == "reject" or identity_status == "conflict" or acoustid_status == "mismatch" or blocking_conflicts:
        reason = ", ".join(blocking_conflicts) if blocking_conflicts else (acoustid_status or "identity_conflict")
        return {
            "ok": False,
            "status": "identity_conflict",
            "final_action": "reject",
            "identity_status": identity_status or "conflict",
            "acoustid_status": acoustid_status,
            "conflicts": blocking_conflicts,
            "authorization": authorization,
            "error": f"audio fingerprint conflicts with expected upload identity ({reason})",
            "staged_file": str(resolved),
        }

    # Gate 2 (REVIEW): could-not-verify, ambiguity, or a bare "review" verdict
    # that is not one of the benign no-match statuses. "no_result"/"no_match" are
    # benign here so a genuinely-original upload falls through to the singleton
    # fallback below instead of being parked in review.
    if (
        acoustid_status in ("unavailable", "ambiguous", "candidate")
        or could_not_verify
        or (final_action == "review" and acoustid_status not in ("", "no_result", "no_match", "no_acoustid_result"))
    ):
        return {
            "ok": False,
            "status": "review_required",
            "final_action": "review",
            "identity_status": identity_status or "unverified",
            "acoustid_status": acoustid_status,
            "conflicts": conflicts,
            "authorization": authorization,
            "error": f"audio identity requires manual review (acoustid_status={acoustid_status})",
            "staged_file": str(resolved),
        }

    mb_trackid = ""
    mb_releasegroupid = ""
    match_source = "upload_metadata_singleton"

    acoustid_accepted = (
        bool(acoustid_mbid)
        and acoustid_score > 0.80
        and (
            final_action == "accept"
            or identity_status == "verified"
            or acoustid_status in ("confirmed", "matched")
        )
    )
    if acoustid_accepted:
        mb_trackid = acoustid_mbid
        mb_releasegroupid = acoustid_rgid
        artist = _s(top_cand.get("artist") or artist).strip()
        title = _s(top_cand.get("title") or title).strip()
        album = _s(album_hint or top_cand.get("album") or album).strip()
        match_source = "acoustid"
    else:
        # 2. MusicBrainz recording lookup fallback when AcoustID has no hit.
        # Note signature: _mb_recording_search(title: str, artist: str, limit: int = 8).
        try:
            mb_hits = _mb_recording_search(title, artist, limit=5) if (artist and title) else []
        except provider_boundary.ProviderError as exc:
            return {
                "ok": False,
                "status": "review_required",
                "final_action": "review",
                "identity_status": "unverified",
                "acoustid_status": acoustid_status,
                "authorization": authorization,
                "error": f"MusicBrainz provider unavailable during verification: {_s(exc)}",
                "staged_file": str(resolved),
            }
        except Exception:
            mb_hits = []
        for hit in mb_hits or []:
            if not isinstance(hit, dict):
                continue
            hit_id = _s(hit.get("mb_trackid") or hit.get("id") or "").strip()
            hit_artist = _s(hit.get("artist") or "").strip()
            hit_title = _s(hit.get("title") or "").strip()
            if hit_id and _norm(hit_title) == _norm(title) and (not artist or _norm(hit_artist) == _norm(artist)):
                mb_trackid = hit_id
                mb_releasegroupid = _s(hit.get("mb_releasegroupid") or "").strip()
                artist = hit_artist or artist
                title = hit_title or title
                album = _s(album_hint or hit.get("album") or album).strip()
                match_source = "musicbrainz_search"
                break

    lossless = _codec_is_lossless(media_info.get("codec") or sidecar.get("codec"), resolved.suffix)
    return {
        "ok": True,
        "staged_file": str(resolved),
        # #793 R2: pin captured at the START of verification (above), so the
        # import-time re-check binds to the bytes identity was decided from.
        "verified_pin": verified_pin,
        "provenance_file": str(resolved.with_suffix(resolved.suffix + ".recover.json")),
        "source_url": _s(sidecar.get("source_url")),
        "source_platform": _s(sidecar.get("source_platform")),
        "authorized_access": bool(sidecar.get("authorized_access")),
        "authorization": authorization,
        "duration": integrity.get("duration"),
        "codec": _s(media_info.get("codec") or sidecar.get("codec")),
        "lossless": lossless,
        "quality": _s(sidecar.get("quality") or ("original" if lossless else "lossy")),
        "artist": artist,
        "title": title,
        "album": album,
        "mb_trackid": mb_trackid,
        "mb_releasegroupid": mb_releasegroupid,
        "match_source": match_source,
        "acoustid_status": acoustid_status or "not_attempted",
        "acoustid_score": acoustid_score,
        "identity_status": identity_status or ("verified" if acoustid_accepted else "unverified"),
        "final_action": final_action or ("accept" if acoustid_accepted else "singleton"),
    }


def _find_existing_library_conflict(
    artist: str,
    title: str,
    mb_trackid: str,
    *,
    adapter: Any = None,
) -> Optional[Dict[str, Any]]:
    """Return an existing Beets library item dict if the track is already in the
    library (by ``mb_trackid`` or normalized ``(artist, title)``), so recovery
    never overwrites existing library files."""
    ad = adapter or beets_adapter
    mbid = _s(mb_trackid).strip()
    if mbid:
        try:
            by_mbid = ad.find_all_items_by_mbid(mbid) or []
            for row in by_mbid:
                if isinstance(row, dict) and row.get("id") is not None:
                    return row
        except Exception:
            pass
    norm_artist = _norm(artist)
    norm_title = _norm(title)
    if norm_artist and norm_title:
        try:
            candidates = ad.find_items_by_query(f"title:{title}") or []
            for row in candidates:
                if not isinstance(row, dict):
                    continue
                if _norm(row.get("title")) == norm_title and _norm(row.get("artist") or row.get("albumartist")) == norm_artist:
                    return row
        except Exception:
            pass
    return None


def _find_recovered_item_by_token(
    token: str,
    *,
    adapter: Any = None,
) -> Optional[Dict[str, Any]]:
    """Return the single library item this import created, identified by the
    unique ``webmanager_recover_token`` flexattr stamped into its set_fields
    (F1). Authoritative provenance for rollback: a uuid4 token cannot collide
    with another import, so two concurrent imports of the same track each find
    exactly their own item. Returns None unless EXACTLY one item carries the
    exact token (a substring query match whose field differs is rejected)."""
    tok = _s(token).strip()
    if not tok:
        return None
    ad = adapter or beets_adapter
    try:
        rows = ad.find_items_by_query(f"webmanager_recover_token:{tok}") or []
    except Exception:
        return None
    rows = [row for row in rows if isinstance(row, dict) and row.get("id") is not None]
    # Prefer an EXACT token match: real Beets serialises the flexattr, so the
    # row this import created always carries it -- that is the authoritative
    # provenance and it cannot be confused with a concurrent import's item.
    exact = [row for row in rows if _s(row.get("webmanager_recover_token")).strip() == tok]
    if exact:
        return exact[0] if len(exact) == 1 else None
    # Fail closed: only trust the server-side token query's single row when that
    # row carries NO token field at all (an adapter that doesn't echo the
    # flexattr back). A lone row with a DIFFERENT non-empty token is NOT this
    # import's item -- returning it would bind rollback to the wrong file.
    if len(rows) == 1 and not _s(rows[0].get("webmanager_recover_token")).strip():
        return rows[0]
    return None


def _stamp_staged_identity_tags(
    resolved_file: str,
    *,
    artist: str,
    title: str,
    album: str,
    mb_trackid: str = "",
) -> None:
    """Stamp verified identity metadata onto the staged audio file prior to
    singleton Beets import so ``operations._refuse_blank_identity`` sees non-blank
    artist/title tags when ``autotag=False`` and ``quiet_fallback='skip'``.

    Finding B: the tag WRITE is the one in-place mutation of a staged file, so it
    is performed through a single ``O_NOFOLLOW`` file descriptor (refusing a
    symlink swapped in after validation) that is additionally confined to
    ``DOWNLOADS_ROOT/recovered``, kept out of ``MUSIC_ROOT``, and required to be a
    regular single-hard-link file (refusing a hard link aliased to a library
    file). mediafile reads and writes through that same descriptor, so a path
    swap between validation and this write cannot redirect the tag write onto a
    library file."""
    fd = _open_recovered_file_for_inplace_write(resolved_file)
    if fd is None:
        return
    try:
        from mediafile import MediaFile

        with os.fdopen(fd, "rb+", closefd=True) as fh:
            fd = None  # the file object now owns the descriptor
            mf = MediaFile(fh)
            mf.artist = artist
            mf.albumartist = artist
            mf.title = title
            mf.album = album
            if mb_trackid:
                mf.mb_trackid = mb_trackid
            fh.seek(0)
            mf.save()
    except Exception:
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _open_recovered_file_for_inplace_write(path: str) -> Optional[int]:
    """Open ``path`` for in-place rewrite and return a pinned ``O_NOFOLLOW`` fd,
    or ``None`` to refuse (Finding B). Refuses a symlink in the chain, anything
    outside ``DOWNLOADS_ROOT/recovered``, anything inside ``MUSIC_ROOT``, and any
    non-regular or multi-hard-link file -- so the aliasing (symlink/hard link)
    that is the only way a staged path can reach a library file is closed, and
    the fd the caller writes through IS the validated staged inode.

    O_NONBLOCK keeps a planted FIFO from blocking the open.

    #793 R1: on Linux the final open descends from the TRUSTED validated
    downloads-root fd one component at a time with ``O_DIRECTORY|O_NOFOLLOW``
    (via the reviewed ``composite_workflows._staging_dir_fd`` walk), INCLUDING
    the ``recovered`` component itself, and opens the leaf ``dir_fd``-relative
    with ``O_NOFOLLOW``, so a parent component -- or ``recovered`` itself --
    swapped to a symlink in the window between resolve() and this open is refused
    by the KERNEL atomically; the fd can no longer land outside staging. The
    Windows/no-dir_fd dev fallback keeps the resolve+confine
    ``os.open(str(resolved))`` path (best-effort, not the deploy target). The
    nlink==1 and regular-file checks on the returned fd are unchanged."""
    raw = _s(path).strip()
    if not raw or "\x00" in raw:
        return None
    p = Path(raw)
    if _has_symlink_in_chain(p):
        return None
    try:
        resolved = p.resolve(strict=True)
        recovered_root = (Path(validated_downloads_root()) / "recovered").resolve()
        if resolved != recovered_root and recovered_root not in resolved.parents:
            return None
        music_root = Path(MUSIC_ROOT).resolve()
        if resolved == music_root or music_root in resolved.parents:
            return None
    except (OSError, RuntimeError):
        # OSError: resolve()/stat failures (incl. an ELOOP symlink loop).
        # RuntimeError (NB2): validated_downloads_root() raises it in a
        # setup-blocked/unsafe-config state (#251 F-1, app_runtime ~365);
        # catch it so a blocked config fails CLOSED cleanly (return None)
        # instead of propagating out of the write sink.
        return None
    # NB1 (fail-closed hardening, parity with the read sink): the dir-fd descent
    # below walks the ORIGINAL request components, but os.path.normpath collapses
    # ".." LEXICALLY, so a component like "a" in "recovered/a/../track" is never
    # walked -- a parent-swap of "a" in the check->resolve() window would escape
    # the atomic per-component O_NOFOLLOW refusal. Refuse any ".."-containing
    # request path, or one whose lexical normpath diverges from the resolved,
    # symlink-free form the caller passed. Real callers pass already-resolve()d,
    # ".."-free paths (normpath == resolved), so this never changes their behavior.
    if ".." in p.parts or os.path.normpath(str(p)) != str(resolved):
        return None
    open_flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    use_dirfd = os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")
    try:
        if use_dirfd:
            # #793 R1: descend from the TRUSTED validated downloads-root fd one
            # component at a time with O_DIRECTORY|O_NOFOLLOW (reusing the
            # reviewed composite_workflows._staging_dir_fd walk), INCLUDING the
            # ``recovered`` component itself, and open the leaf dir_fd-relative
            # with O_NOFOLLOW, so a parent dir -- or ``recovered`` itself --
            # swapped to a symlink after resolve() is refused by the kernel; no
            # check-then-open gap. The downloads root is NOT re-resolved into the
            # staged path, which would collapse a racing swap of the recovered
            # component.
            from backend import composite_workflows
            dl_anchor = Path(validated_downloads_root()).resolve()
            # NB1 (parity with the read sink): descend the ORIGINAL symlink-free
            # components (validated by _has_symlink_in_chain above), NOT
            # resolved's. A parent swapped to a symlink pointing at a decoy
            # INSIDE recovered in the window BETWEEN that check and resolve() is
            # collapsed by resolve(), so resolved's parts would be the decoy's
            # REAL components and the write descent would land on the decoy
            # inode (confinement + nlink/regular checks still apply, but the walk
            # should not be redirected). os.path.normpath is lexical only -- no
            # filesystem access, no symlink following -- so on the symlink-free
            # chain it equals resolved and the benign / after-resolve-swap paths
            # are unchanged, while a between-check-and-resolve parent swap is
            # refused atomically by the per-component O_NOFOLLOW descent.
            rel_parts = Path(os.path.normpath(str(p))).relative_to(dl_anchor).parts
            if not rel_parts or rel_parts[0] != "recovered":
                return None
            with composite_workflows._staging_dir_fd(dl_anchor, rel_parts[:-1]) as parent_fd:
                fd = os.open(rel_parts[-1], open_flags, dir_fd=parent_fd)
        else:
            # Windows dev fallback: resolve+confine (already validated above);
            # dir_fd / O_NOFOLLOW no-follow semantics are a no-op on this host.
            fd = os.open(str(resolved), open_flags)
    except (OSError, RuntimeError, ValueError, IndexError):
        # RuntimeError (NB2): the second validated_downloads_root() call in the
        # dir-fd branch can also raise it under a setup-blocked config -> None.
        return None

    def _refuse(_fd: int) -> None:
        try:
            os.close(_fd)
        except OSError:
            pass

    try:
        st = os.fstat(fd)
    except OSError:
        _refuse(fd)
        return None
    if not _stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        _refuse(fd)
        return None
    # Clear O_NONBLOCK now that the inode is confirmed regular, so mediafile's
    # ordinary blocking reads/writes behave normally.
    try:
        import fcntl
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
    except Exception:
        pass
    return fd


def _probe_container_format(path: str) -> str:
    """Lower-cased ffprobe container ``format_name`` of a local file ("" on
    error). Detection is by actual container, not extension, so a .webm carrying
    an audio extension is still recognised. Local-file-only input (SEC-13)."""
    import shutil
    import subprocess
    ffprobe = shutil.which("ffprobe") or "/usr/bin/ffprobe"
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=format_name",
             "-of", "json", ffmpeg_file_input(path)],
            timeout=int(os.environ.get("AUDIO_FFPROBE_TIMEOUT", "20") or "20"),
            capture_output=True,
            text=True,
        )
    except Exception:
        return ""
    if proc.returncode != 0:
        return ""
    try:
        data = json.loads(proc.stdout or "{}")
    except (ValueError, TypeError, json.JSONDecodeError):
        return ""
    return _s((data.get("format") or {}).get("format_name")).strip().lower()


def _container_tokens(format_name: str) -> set:
    return {t.strip() for t in _s(format_name).split(",") if t.strip()}


def _unique_convert_target(src: Path, target_ext: str) -> Optional[Path]:
    """A never-overwriting, NUL/slash-free sibling path (under ``src``'s already
    validated staged dir) for the converted copy, or None if none is free."""
    parent = src.parent
    base = src.stem + _RECOVER_CONVERTED_MARKER
    for n in range(0, 1000):
        name = f"{base}{target_ext}" if n == 0 else f"{base}.{n}{target_ext}"
        if "\x00" in name or "/" in name or "\\" in name:
            return None
        cand = parent / name
        # exists() follows symlinks; is_symlink() catches a dangling one. ffmpeg
        # -n is the final never-overwrite guard against a TOCTOU swap.
        if not cand.exists() and not cand.is_symlink():
            return cand
    return None


def _verify_converted_audio(path: str, reference_duration: Optional[float]) -> Dict[str, Any]:
    """Converted-file gate BEFORE import: nonzero size, ffprobe-decodable, has an
    audio stream, and a decoded duration within a small tolerance of the
    original. Any failure means the file is NOT imported."""
    p = Path(path)
    try:
        if p.stat().st_size <= 0:
            return {"ok": False, "error": "converted file is zero bytes"}
    except OSError:
        return {"ok": False, "error": "converted file is missing"}
    media = inspect_audio_file(path)
    codec = _s(media.get("codec")).strip().lower()
    if not media.get("ok") or not codec or codec == "unknown":
        return {"ok": False, "error": "converted file has no decodable audio stream"}
    actual = _probe_file_duration(path)
    if actual is None:
        return {"ok": False, "error": "converted file could not be decoded by ffprobe"}
    try:
        ref = float(reference_duration) if reference_duration is not None else 0.0
    except (TypeError, ValueError):
        ref = 0.0
    if ref > 0 and not _duration_within_tolerance(actual, ref, _RECOVER_CONVERT_DURATION_TOLERANCE):
        return {"ok": False,
                "error": f"converted duration {actual:.1f}s differs from original {ref:.1f}s"}
    return {"ok": True, "duration": actual}


def _convert_staged_for_beets(
    resolved_file: str,
    *,
    codec: str,
    reference_duration: Optional[float],
    log: list,
) -> Dict[str, Any]:
    """If ``resolved_file`` sits in a container Beets adds no item from (e.g. a
    .webm/opus yt-dlp bestaudio), produce a VERIFIED importable copy under the
    same staged dir, preferring a LOSSLESS remux (``ffmpeg -c:a copy``). A
    transcode is used only when a remux cannot yield an importable file. The
    ORIGINAL staged file is never modified.

    Returns one of:
      ``{"converted": False}``                       -> import the original as-is
      ``{"converted": True, "path", "original_container",
         "converted_container", "lossless", "method"}``
      ``{"ok": False, "error"}``                      -> conversion/verification failed
    """
    import shutil
    import subprocess

    src = Path(resolved_file)
    original_container = _probe_container_format(resolved_file)
    if not (_container_tokens(original_container) & _BEETS_UNIMPORTABLE_CONTAINERS):
        return {"converted": False}

    # Confinement: the converted copy must stay under DOWNLOADS_ROOT/recovered
    # (the staged file was already validated there; re-check its parent).
    try:
        dl_root = Path(validated_downloads_root()).resolve()
        recovered_root = (dl_root / "recovered").resolve()
        parent = src.parent.resolve()
        if parent != recovered_root and recovered_root not in parent.parents:
            return {"ok": False, "error": "staged file is not under DOWNLOADS_ROOT/recovered"}
    except Exception as exc:
        return {"ok": False, "error": f"staging-root validation failed: {_redact_security_text(_s(exc))[:200]}"}

    ffmpeg = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
    timeout = int(os.environ.get("AUDIO_FFMPEG_TIMEOUT", "180") or "180")
    codec_l = _s(codec).strip().lower()

    # (method, target_ext, codec_args). Remux first (lossless, preserves the
    # original audio); a high-quality transcode is the last resort only.
    attempts: List[Tuple[str, str, List[str]]] = []
    remux_ext = _REMUX_TARGET_EXT.get(codec_l)
    if remux_ext:
        attempts.append(("remux", remux_ext, ["-vn", "-map", "0:a:0", "-c:a", "copy"]))
    attempts.append(("transcode", ".mp3",
                     ["-vn", "-map", "0:a:0", "-c:a", "libmp3lame", "-q:a", "0"]))

    last_err = "staged audio could not be converted to an importable container"
    for method, target_ext, codec_args in attempts:
        target = _unique_convert_target(src, target_ext)
        if target is None:
            last_err = "could not allocate a safe converted-file name"
            continue
        # -n: never overwrite (defence-in-depth with the unique-name search).
        cmd = [ffmpeg, "-nostdin", "-n", "-i", ffmpeg_file_input(resolved_file),
               *codec_args, ffmpeg_file_input(str(target))]
        try:
            proc = subprocess.run(cmd, timeout=timeout, capture_output=True, text=True)
        except Exception as exc:
            last_err = f"ffmpeg {method} could not run"
            log.append(f"  [recover-import] ffmpeg {method} error: {_redact_security_text(_s(exc))[:200]}")
            continue
        if proc.returncode != 0 or not target.exists():
            last_err = f"ffmpeg {method} exited non-zero"
            log.append(f"  [recover-import] ffmpeg {method} rc={proc.returncode}: "
                       f"{_redact_security_text(_s(proc.stderr))[:200]}")
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass
            continue

        verify = _verify_converted_audio(str(target), reference_duration)
        if not verify.get("ok"):
            last_err = _s(verify.get("error") or f"{method} output failed verification")
            log.append(f"  [recover-import] Converted file rejected: {last_err}")
            try:
                target.unlink()
            except OSError:
                pass
            continue

        log.append(f"  [recover-import] Converted {src.name} "
                   f"({original_container or '?'}) -> {target.name} ({method})")
        return {
            "converted": True,
            "path": str(target),
            "original_container": original_container or "unknown",
            "converted_container": target_ext.lstrip("."),
            "lossless": method == "remux",
            "method": method,
        }

    return {"ok": False, "error": last_err}


def _recover_import_one(
    staged_path: str,
    log: list,
    *,
    artist_hint: str = "",
    title_hint: str = "",
    album_hint: str = "",
    skip_existing: bool = True,
    adapter: Any = None,
    auth_basis: str = "",
    auth_note: str = "",
) -> Dict[str, Any]:
    """Verify one staged recovery file and import it into Beets as a singleton
    via ``beets_adapter.run_import`` with ``autotag=False``,
    ``quiet_fallback='skip'``, ``duplicate_action='skip'``, and
    ``copy=True, move=False`` under a tracked ``TransactionStore`` record."""
    from backend.app_runtime import transactions

    verified = verify_and_match_staged_upload(
        staged_path,
        artist_hint=artist_hint,
        title_hint=title_hint,
        album_hint=album_hint,
        auth_basis=auth_basis,
        auth_note=auth_note,
    )
    if not verified.get("ok"):
        err = _s(verified.get("error") or "verification failed")
        ver_status = _s(verified.get("status") or "verification_failed")
        log.append(f"  [recover-import] Verification refused {Path(_s(staged_path)).name}: {err}")
        return {
            "staged_file": _s(staged_path),
            "imported": False,
            "status": ver_status,
            "final_action": _s(verified.get("final_action") or "reject"),
            "provenance_status": "recovered" if ver_status in ("identity_conflict", "review_required") else "unavailable",
            "authorization": verified.get("authorization"),
            "error": err,
        }

    resolved_file = verified["staged_file"]
    artist = verified["artist"]
    title = verified["title"]
    album = verified["album"]
    mb_trackid = verified["mb_trackid"]
    match_source = verified["match_source"]
    # The verified authorization record travels onto EVERY outcome below (F4).
    authorization = verified.get("authorization")

    # #793 R2: the verified identity was decided from this staged file's audio
    # bytes inside verify_and_match_staged_upload. run_import copies BY PATH, so
    # a regular-file swap (rename onto the path OR in-place rewrite) between
    # verification and the copy would import substituted audio under the verified
    # identity. Re-pin the SAME path now, before the file is consumed (conversion
    # reads it, tag-stamping and the Beets copy follow), and refuse on any
    # mismatch. FAIL CLOSED: a missing verified pin or an unreadable current pin
    # both refuse -- never copy unverified bytes.
    verified_pin = verified.get("verified_pin")
    current_pin = _staged_identity_pin(resolved_file)
    if not verified_pin or current_pin != verified_pin:
        log.append(
            f"  [recover-import] Refusing {Path(resolved_file).name}: staged file "
            "changed after fingerprint verification (identity pin mismatch)"
        )
        return {
            "staged_file": resolved_file,
            "imported": False,
            "status": "verification_failed",
            "final_action": "reject",
            "provenance_status": "unavailable",
            "authorization": authorization,
            "error": "staged file changed after fingerprint verification; import refused",
        }

    # Always enforce existing-library conflict protection before importing.
    existing = _find_existing_library_conflict(artist, title, mb_trackid, adapter=adapter)
    if existing is not None:
        existing_id = existing.get("id")
        existing_path = _s(existing.get("path") or "")
        log.append(
            f"  [recover-import] Skipped {artist} - {title}: already in library (item #{existing_id})"
        )
        return {
            "staged_file": resolved_file,
            "imported": False,
            "status": "skipped_existing",
            "provenance_status": "recovered",
            "existing_item_id": existing_id,
            "existing_path": existing_path,
            "artist": artist,
            "title": title,
            "album": album,
            "mb_trackid": mb_trackid,
            "match_source": match_source,
            "authorization": authorization,
        }

    # yt-dlp bestaudio frequently stages opus/vorbis inside a .webm container
    # Beets adds NO item from (the identical audio imports fine as .opus/.ogg).
    # Remux (lossless, no re-encode) into an importable container BEFORE import;
    # the ORIGINAL staged file is preserved untouched and the CONVERTED copy is
    # what Beets imports. A non-webm container returns {"converted": False} and
    # the original is imported unchanged.
    import_file = resolved_file
    conversion: Dict[str, Any] = {}
    conv = _convert_staged_for_beets(
        resolved_file,
        codec=_s(verified.get("codec")),
        reference_duration=verified.get("duration"),
        log=log,
    )
    if conv.get("ok") is False:
        err_msg = _s(conv.get("error") or "staged audio could not be converted for import")
        log.append(f"  [recover-import] Conversion refused {Path(resolved_file).name}: {err_msg}")
        return {
            "staged_file": resolved_file,
            "imported": False,
            "status": "import_failed",
            "provenance_status": "recovered",
            "error": err_msg,
            "artist": artist,
            "title": title,
            "authorization": authorization,
        }
    if conv.get("converted"):
        import_file = conv["path"]
        conversion = {
            "converted": True,
            "import_file": import_file,
            "original_container": conv.get("original_container"),
            "converted_container": conv.get("converted_container"),
            "lossless_remux": bool(conv.get("lossless")),
            "method": conv.get("method"),
        }

    _stamp_staged_identity_tags(
        import_file,
        artist=artist,
        title=title,
        album=album,
        mb_trackid=mb_trackid,
    )

    # F1: a unique per-import token stamped as a flexattr so the CREATED item is
    # identified authoritatively after import -- never by a fuzzy (artist,title)
    # re-query, which could cross-record a concurrent import of the same track
    # and let rollback delete the wrong item's file.
    recover_token = uuid.uuid4().hex
    set_fields: Dict[str, Any] = {
        "artist": artist,
        "albumartist": artist,
        "title": title,
        "album": album,
        "source_platform": verified.get("source_platform") or "",
        "webmanager_recover_token": recover_token,
    }
    if mb_trackid:
        set_fields["mb_trackid"] = mb_trackid

    tx_id: Optional[str] = None
    try:
        tx = transactions.create(
            operation_type="Import",
            status="Running",
            source="recover_upload_singleton",
            summary=f"{artist} - {title}",
            metadata={
                # #473: tag the recovery family at creation, not only after a
                # successful import. A crash mid-import leaves this record
                # Running; the restart sweep (transaction_recovery.sweep) keys on
                # mutation_family to resolve such a record to Recovery Required
                # (never replayed). Without it the record stayed Running forever.
                # Literal mirrors transaction_engine.RECOVER_IMPORT_FAMILY (a
                # persisted wire value, as other family ids are used literally).
                "mutation_family": "recover_import_v1",
                "workflow": "recover_upload_singleton",
                "staged_file": resolved_file,
                "import_file": import_file,
                "conversion": conversion,
                "source_url": _sanitize_persisted_url(verified.get("source_url") or ""),
                "match_source": match_source,
                "authorization": _sanitize_authorization_record(verified.get("authorization")) or {},
            },
        )
        if isinstance(tx, dict):
            tx_id = _s(tx.get("id") or "") or None
    except Exception:
        tx_id = None

    try:
        if adapter is None:
            import_res = beets_adapter.run_import(
                paths=[import_file],
                autotag=False,
                duplicate_action="skip",
                copy=True,
                move=False,
                write=True,
                singletons=True,
                set_fields=set_fields,
                search_ids=None,
                quiet_fallback="skip",
            )
        else:
            import_res = adapter.run_import(
                paths=[import_file],
                autotag=False,
                duplicate_action="skip",
                copy=True,
                move=False,
                write=True,
                singletons=True,
                set_fields=set_fields,
                search_ids=None,
                quiet_fallback="skip",
            )
    except Exception as exc:
        err_msg = _redact_security_text(_s(exc))[:400]
        if tx_id:
            try:
                transactions.update(tx_id, status="Failed", metadata={"error": err_msg})
            except Exception:
                pass
        log.append(f"  [recover-import] Beets import failed for {Path(resolved_file).name}: {err_msg}")
        return {
            "staged_file": resolved_file,
            "imported": False,
            "status": "import_failed",
            "provenance_status": "recovered",
            "error": err_msg,
            "artist": artist,
            "title": title,
            "authorization": authorization,
            "transaction_id": tx_id,
        }

    if isinstance(import_res, dict) and (
        import_res.get("ok") is False or import_res.get("success") is False
    ):
        err_msg = _redact_security_text(_s(import_res.get("error") or "beets import returned failure"))[:400]
        if tx_id:
            try:
                transactions.update(tx_id, status="Failed", metadata={"error": err_msg})
            except Exception:
                pass
        log.append(f"  [recover-import] Beets refused import for {Path(resolved_file).name}: {err_msg}")
        return {
            "staged_file": resolved_file,
            "imported": False,
            "status": "import_failed",
            "provenance_status": "recovered",
            "error": err_msg,
            "artist": artist,
            "title": title,
            "authorization": authorization,
            "transaction_id": tx_id,
        }

    # Check if Beets skipped the file during import (e.g., duplicate or blank_identity).
    if isinstance(import_res, dict):
        skipped_entries = import_res.get("skipped") if isinstance(import_res.get("skipped"), list) else []
        skipped_paths = import_res.get("skipped_paths") if isinstance(import_res.get("skipped_paths"), list) else []
        if skipped_entries or skipped_paths:
            first_skip = skipped_entries[0] if (skipped_entries and isinstance(skipped_entries[0], dict)) else {}
            skip_reason = _s(first_skip.get("reason") or "skipped").strip().lower()
            if skip_reason == "duplicate":
                if tx_id:
                    try:
                        transactions.update(
                            tx_id,
                            status="Completed",
                            metadata={"engine_result": {"skipped_duplicate": True, "staged_file": resolved_file}},
                        )
                    except Exception:
                        pass
                log.append(f"  [recover-import] Beets skipped duplicate during import: {artist} - {title}")
                return {
                    "staged_file": resolved_file,
                    "imported": False,
                    "status": "skipped_existing",
                    "provenance_status": "recovered",
                    "skip_reason": "duplicate",
                    "artist": artist,
                    "title": title,
                    "album": album,
                    "mb_trackid": mb_trackid,
                    "match_source": match_source,
                    "authorization": authorization,
                    "transaction_id": tx_id,
                }
            err_msg = f"beets skipped file during import ({skip_reason})"
            if tx_id:
                try:
                    transactions.update(tx_id, status="Failed", metadata={"error": err_msg})
                except Exception:
                    pass
            log.append(f"  [recover-import] Beets skipped {Path(resolved_file).name}: {err_msg}")
            return {
                "staged_file": resolved_file,
                "imported": False,
                "status": "import_failed",
                "provenance_status": "recovered",
                "error": err_msg,
                "artist": artist,
                "title": title,
                "authorization": authorization,
                "transaction_id": tx_id,
            }

    # Post-import library read-back: find THIS import's item by its unique token
    # (F1), never by a fuzzy (artist,title) re-query. This both confirms the
    # import added the item and yields the authoritative id+path for rollback.
    imported_item = _find_recovered_item_by_token(recover_token, adapter=adapter)
    if imported_item is None:
        err_msg = "beets import completed without adding item to library"
        if tx_id:
            try:
                transactions.update(tx_id, status="Failed", metadata={"error": err_msg})
            except Exception:
                pass
        log.append(f"  [recover-import] Post-import library read-back failed for {artist} - {title}")
        return {
            "staged_file": resolved_file,
            "imported": False,
            "status": "import_failed",
            "provenance_status": "recovered",
            "error": err_msg,
            "artist": artist,
            "title": title,
            "authorization": authorization,
            "transaction_id": tx_id,
        }

    imported_item_id = imported_item.get("id")
    if tx_id:
        try:
            transactions.update(
                tx_id,
                status="Completed",
                metadata={"engine_result": {
                    "item_ids": [imported_item_id] if imported_item_id is not None else [],
                    "staged_file": resolved_file,
                }},
            )
        except Exception:
            pass
        # Capture the minimal, verifiable undo (added item id + the single file
        # copied under MUSIC_ROOT + its content hash/size) on this audited
        # Import transaction so the import can be rolled back safely later.
        # Best-effort: a failure here never fails the import -- it only leaves
        # rollback unavailable for this record.
        if imported_item_id is not None:
            try:
                from backend import transaction_engine as _txe
                _txe.record_recover_import_rollback(
                    transactions,
                    tx_id,
                    item_id=imported_item_id,
                    file_path=_s(imported_item.get("path") or ""),
                )
            except Exception:
                pass

    # Update the .recover.json sidecar with import provenance
    try:
        sidecar_data = json.loads(Path(verified["provenance_file"]).read_text(encoding="utf-8"))
    except Exception:
        sidecar_data = {}
    if isinstance(sidecar_data, dict):
        sidecar_data.update({
            "imported": True,
            "imported_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "imported_item_id": imported_item_id,
            "provenance_status": "imported",
            "artist": artist,
            "title": title,
            "album": album,
            "mb_trackid": mb_trackid,
            "match_source": match_source,
            "authorization": verified.get("authorization"),
        })
        if conversion:
            sidecar_data["conversion"] = conversion
        # The sidecar belongs to the ORIGINAL staged file, which is preserved.
        _write_provenance(resolved_file, sidecar_data)

    log.append(
        f"  [recover-import] Imported {artist} - {title} ({match_source}"
        + (f", mb_trackid={mb_trackid}" if mb_trackid else "")
        + ")"
    )
    return {
        "staged_file": resolved_file,
        "imported": True,
        "imported_item_id": imported_item_id,
        "status": "imported",
        "provenance_status": "imported",
        "artist": artist,
        "title": title,
        "album": album,
        "mb_trackid": mb_trackid,
        "match_source": match_source,
        "source_url": _sanitize_persisted_url(verified.get("source_url") or ""),
        "source_platform": verified.get("source_platform") or "",
        "authorization": verified.get("authorization"),
        "transaction_id": tx_id,
        "conversion": conversion,
        "beets": import_res if isinstance(import_res, dict) else {},
    }


def refresh_playlists_for_recovered_tracks(
    imported_records: Iterable[Dict[str, Any]],
    log: Optional[list] = None,
) -> Dict[str, Any]:
    """Invalidate the library cache and reconcile any saved playlists whose
    desired tracks match the newly imported uploads (Phase 2 #10)."""
    from backend.matching_service import _invalidate_lib_cache
    from backend.playlist_service import (
        _playlist_ensure_state_dirs,
        _playlist_find_track_row,
        _playlist_manifest_name_from_file,
        _playlist_read_manifest,
        _playlist_store_track_state,
        _playlist_write_local_membership,
    )

    records = [r for r in (imported_records or []) if isinstance(r, dict) and r.get("imported")]
    _invalidate_lib_cache()
    if not records:
        return {"playlists_checked": 0, "playlists_updated": [], "tracks_covered": 0}

    _playlist_ensure_state_dirs()
    playlists_checked = 0
    playlists_updated: List[str] = []
    tracks_covered = 0

    if not PLAYLIST_MANIFESTS_DIR.exists():
        return {"playlists_checked": 0, "playlists_updated": [], "tracks_covered": 0}

    for manifest_path in sorted(PLAYLIST_MANIFESTS_DIR.glob("*.playlist.json"), key=lambda p: p.name.lower()):
        diagnostics: List[str] = []
        clean_name, manifest = _playlist_manifest_name_from_file(manifest_path, diagnostics)
        if not clean_name or not isinstance(manifest, dict):
            continue
        playlists_checked += 1
        desired = manifest.get("desired_tracks") or []
        if not isinstance(desired, list) or not desired:
            continue

        matched_in_playlist = 0
        for rec in records:
            target = {
                "artist": _s(rec.get("artist") or ""),
                "title": _s(rec.get("title") or ""),
                "source_url": _s(rec.get("source_url") or ""),
            }
            idx, row = _playlist_find_track_row(desired, target)
            if idx < 0 and rec.get("source_url"):
                want_url = _s(rec.get("source_url")).strip()
                for i, d_row in enumerate(desired):
                    if isinstance(d_row, dict) and _s(d_row.get("source_url")).strip() == want_url:
                        idx, row = i, dict(d_row)
                        break
            if idx >= 0 and isinstance(row, dict):
                matched_in_playlist += 1
                tracks_covered += 1
                try:
                    _playlist_store_track_state(
                        clean_name,
                        row,
                        "imported",
                        message="recovered upload imported into Beets library",
                    )
                except Exception:
                    pass

        if matched_in_playlist > 0:
            try:
                # Reload manifest after _playlist_store_track_state so newly stored
                # 'imported' states are preserved when writing local membership.
                fresh_manifest = _playlist_read_manifest(clean_name)
                if not isinstance(fresh_manifest, dict):
                    fresh_manifest = manifest
                _playlist_write_local_membership(clean_name, fresh_manifest)
                playlists_updated.append(clean_name)
                if log is not None:
                    log.append(
                        f"  [recover-import] Updated playlist coverage for '{clean_name}' "
                        f"(+{matched_in_playlist} recovered track(s))"
                    )
            except Exception:
                pass

    return {
        "playlists_checked": playlists_checked,
        "playlists_updated": playlists_updated,
        "tracks_covered": tracks_covered,
    }


def recover_import_job(
    staged_files: List[str],
    log: list,
    cancel_event: Any = None,
    *,
    run_id: str = "",
    metadata_by_file: Optional[Dict[str, Dict[str, Any]]] = None,
    skip_existing: bool = True,
    adapter: Any = None,
    auth_basis: str = "",
    auth_note: str = "",
) -> Dict[str, Any]:
    """Verify and import staged recovery files into Beets, update persisted run
    records, and refresh playlist coverage."""
    meta_map = metadata_by_file or {}
    imported: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []

    for idx, staged_path in enumerate(staged_files, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("cancelled")
        hints = meta_map.get(staged_path) or {}
        log.append(f"[recover-import] [{idx}/{len(staged_files)}] {Path(staged_path).name}")
        res = _recover_import_one(
            staged_path,
            log,
            artist_hint=_s(hints.get("artist") or ""),
            title_hint=_s(hints.get("title") or ""),
            album_hint=_s(hints.get("album") or ""),
            skip_existing=True,
            adapter=adapter,
            auth_basis=auth_basis,
            auth_note=auth_note,
        )
        if res.get("imported"):
            imported.append(res)
        elif res.get("status") == "skipped_existing":
            skipped.append(res)
        else:
            failed.append(res)

    playlist_coverage = refresh_playlists_for_recovered_tracks(imported, log=log)
    all_failed = bool(failed) and not imported and not skipped
    summary: Dict[str, Any] = {
        "ok": not all_failed,
        "run_id": _s(run_id),
        "imported_count": len(imported),
        "skipped_existing_count": len(skipped),
        "failed_count": len(failed),
        "partial": bool(failed and (imported or skipped)),
        "imported": imported,
        "skipped_existing": skipped,
        "failed": failed,
        "playlist_coverage": playlist_coverage,
    }
    if all_failed:
        summary["error"] = f"all {len(failed)} staged file(s) failed verification or import"

    if run_id:
        existing_run = recover_get_run(run_id) or {"run_id": run_id}
        existing_run["imported"] = imported
        existing_run["imported_count"] = len(imported)
        existing_run["skipped_existing"] = skipped
        existing_run["skipped_existing_count"] = len(skipped)
        existing_run["import_failed"] = failed
        existing_run["import_failed_count"] = len(failed)
        existing_run["playlist_coverage"] = playlist_coverage
        if failed:
            existing_run["status"] = "failed" if (all_failed and not existing_run.get("recovered")) else "partial"
        _upsert_recover_run(existing_run)

    return summary


def recover_fetch_job(urls: List[str], log: list, cancel_event: Any = None,
                      *, run_id: str = "", ydl_module: Any = None,
                      auto_import: bool = False, retry_of: str = "",
                      retry_count: int = 0, adapter: Any = None,
                      auth_basis: str = "", auth_note: str = "") -> Dict[str, Any]:
    """Fetch + stage each URL under DOWNLOADS_ROOT. Optionally imports verified
    staged files when ``auto_import=True``. Persists run state in
    ``recover_runs.json`` for retry support."""
    run_id = _s(run_id).strip() or uuid.uuid4().hex
    recovered: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    cookie_state = recover_cookie_state()
    if cookie_state.get("state") != "ok":
        log.append(f"  [recover] Cookie state: {cookie_state.get('state')} — {cookie_state.get('message')}")

    # Run-level authorization: the asserted claim for this request (per-item
    # independent verification lives on each recovered item and sidecar).
    run_authorization = evaluate_recover_authorization(auth_basis, auth_note)

    _upsert_recover_run({
        "run_id": run_id,
        "status": "running",
        "cookie_state": cookie_state.get("state"),
        "urls": list(urls),
        "recovered": [],
        "failed": [],
        "authorization": run_authorization,
        "retry_of": _s(retry_of),
        "retry_count": int(retry_count or 0),
    })

    for idx, url in enumerate(urls, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("cancelled")
        log.append(f"[recover] [{idx}/{len(urls)}] {_sanitize_persisted_url(url) or url}")
        # Resume: a STABLE per-URL staging segment (not the ephemeral job run_id)
        # reuses the same dir on a re-fetch, so continuedl / the crash re-scan
        # pick up a prior partial or finished file instead of re-downloading
        # (F-467-1). This also isolates distinct items in one job (distinct URLs
        # -> distinct segments).
        # ponytail: two CONCURRENT jobs on the IDENTICAL url would share one dir;
        # continuedl + file_access_retries cover it. Add per-URL locks only if
        # same-URL concurrency becomes real.
        item_run_id = _recover_segment_for_url(url)
        result = _recover_fetch_one(url, log, run_id=item_run_id, ydl_module=ydl_module,
                                    auth_basis=auth_basis, auth_note=auth_note)
        if result.get("recovered"):
            recovered.append(result)
        else:
            failed.append(result)
            log.append(
                f"  [recover] Failed ({result.get('category')}): {result.get('action')}"
            )
    # Drop stale/empty staging dirs left by earlier crashed or superseded runs
    # (old-scheme per-run dirs that no current URL resumes) (F-467-1).
    _prune_orphan_recover_dirs()

    # BA-3: a job where every item failed must report ok=False so the job engine
    # records it as failed, not success (F12). A partial success stays ok=True
    # but carries partial=True and the per-item counts.
    all_failed = bool(failed) and not recovered
    summary: Dict[str, Any] = {
        "run_id": run_id,
        "cookie_state": cookie_state.get("state"),
        "recovered_count": len(recovered),
        "failed_count": len(failed),
        "partial": bool(recovered and failed),
        "recovered": recovered,
        "failed": failed,
        "retry_of": _s(retry_of),
        "retry_count": int(retry_count or 0),
    }
    if all_failed:
        summary["ok"] = False
        summary["error"] = (
            f"all {len(failed)} item(s) failed to recover: "
            + "; ".join(f"{f.get('category')}" for f in failed[:8])
        )
    else:
        summary["ok"] = True

    import_failed_items: List[Dict[str, Any]] = []
    skipped_existing_items: List[Dict[str, Any]] = []
    if auto_import and recovered:
        staged_paths = [
            _s(r.get("staged_file")) for r in recovered if _s(r.get("staged_file")).strip()
        ]
        if staged_paths:
            import_summary = recover_import_job(
                staged_paths,
                log,
                cancel_event,
                run_id=run_id,
                adapter=adapter,
                auth_basis=auth_basis,
                auth_note=auth_note,
            )
            summary["import_summary"] = import_summary
            import_failed_items = list(import_summary.get("failed") or [])
            skipped_existing_items = list(import_summary.get("skipped_existing") or [])
            summary["imported_count"] = int(import_summary.get("imported_count") or 0)
            summary["skipped_existing_count"] = len(skipped_existing_items)
            summary["import_failed_count"] = len(import_failed_items)
            summary["import_failed"] = import_failed_items
            if import_failed_items:
                summary["partial"] = True
                if not import_summary.get("imported") and not skipped_existing_items and not failed:
                    summary["ok"] = False
                    summary["error"] = _s(
                        import_summary.get("error")
                        or f"all {len(import_failed_items)} recovered item(s) failed import"
                    )

    run_status = (
        "failed"
        if (all_failed or not summary.get("ok"))
        else ("partial" if summary["partial"] else "done")
    )
    _upsert_recover_run({
        "run_id": run_id,
        "status": run_status,
        "cookie_state": cookie_state.get("state"),
        "urls": list(urls),
        "recovered_count": len(recovered),
        "failed_count": len(failed),
        "imported_count": len((summary.get("import_summary") or {}).get("imported") or []),
        "skipped_existing_count": len(skipped_existing_items),
        "import_failed_count": len(import_failed_items),
        "recovered": recovered,
        "failed": failed,
        "imported": (summary.get("import_summary") or {}).get("imported") or [],
        "skipped_existing": skipped_existing_items,
        "import_failed": import_failed_items,
        "playlist_coverage": (summary.get("import_summary") or {}).get("playlist_coverage") or {},
        "authorization": run_authorization,
        "retry_of": _s(retry_of),
        "retry_count": int(retry_count or 0),
    })
    return summary


def start_recover_fetch(payload_in: Dict[str, Any]) -> Any:
    """Service behind POST /api/recover/fetch (request-free). Starts a tracked
    job on the canonical job infrastructure; returns (json_body, http_status)."""
    import backend.job_contract as job_contract
    from backend.app_runtime import jobs

    data = payload_in or {}
    urls: List[str] = []
    raw = data.get("urls")
    if isinstance(raw, list):
        urls = [_s(u).strip() for u in raw if _s(u).strip()]
    single = _s(data.get("url")).strip()
    if single:
        urls.append(single)
    # de-dup, keep order
    seen: set = set()
    urls = [u for u in urls if not (u in seen or seen.add(u))]
    if not urls:
        return {"ok": False, "error": "one or more URLs are required"}, 200

    # Authorization basis is required for fetch (diagnostics/probe stay open).
    auth_basis, auth_note, auth_err = parse_recover_authorization(data)
    if auth_err:
        return {"ok": False, "error": auth_err}, 200

    # Validate the allowlist/SSRF guard up front, before any job exists.
    for url in urls:
        try:
            check_ytdlp_target(url)
        except YtdlpTargetRejected as exc:
            return {"ok": False, "error": f"{url}: {exc}"}, 200

    try:
        validated_downloads_root()
    except RuntimeError as exc:
        return {"ok": False, "error": _s(exc)}, 200

    auto_import = bool(data.get("auto_import", False))
    retry_of = _s(data.get("retry_of") or "").strip()
    try:
        retry_count = max(0, int(data.get("retry_count") or 0))
    except (TypeError, ValueError):
        retry_count = 0

    # Pre-generate the run id BEFORE starting the job and capture it in the
    # closure, so the worker never reads an unset id (F5/F13) and the staging
    # dir isolation (F8) is deterministic regardless of thread timing.
    run_id = uuid.uuid4().hex

    def _do(log, cancel_event=None):
        return recover_fetch_job(
            urls,
            log,
            cancel_event,
            run_id=run_id,
            auto_import=auto_import,
            retry_of=retry_of,
            retry_count=retry_count,
            auth_basis=auth_basis,
            auth_note=auth_note,
        )

    label = f"Recover uploads: {len(urls)} item(s)" + (" (retry)" if retry_of else "")
    workflow = "recover-fetch-" + job_contract.slug("|".join(urls))
    job_meta: Dict[str, Any] = {
        "type": "recover-fetch",
        "mutating": auto_import,
        "url_count": len(urls),
        "run_id": run_id,
        "retry_of": retry_of,
        "retry_count": retry_count,
    }
    if auto_import:
        job_meta["transaction_operation"] = "Import"
    job = jobs.start_python(
        job_contract.guarded(_do, workflow=workflow, fail_fast_in_process=True),
        label=label,
        metadata=job_meta,
    )
    return {"ok": True, "job_id": job.job_id, "run_id": run_id, "retry_of": retry_of, "retry_count": retry_count}, 200


def start_recover_retry(payload_in: Dict[str, Any]) -> Any:
    """Service behind POST /api/recover/retry. Looks up a persisted recovery run
    by ``run_id`` and starts a new recovery job for its failed/unrecovered URLs,
    or retries failed staged imports directly when all URLs were already staged."""
    data = payload_in or {}
    parent_run_id = _s(data.get("run_id") or "").strip()
    if not parent_run_id:
        return {"ok": False, "error": "run_id is required"}, 200

    parent = recover_get_run(parent_run_id)
    if not isinstance(parent, dict):
        return {"ok": False, "error": f"recovery run '{parent_run_id}' not found"}, 200

    # Carry authorization forward: the retry payload's own basis, else the parent
    # run's recorded asserted basis. The downstream fetch/import services enforce
    # that a valid basis is present (they reject otherwise with the clear error).
    retry_auth = data.get("authorization")
    if not isinstance(retry_auth, dict):
        parent_auth = parent.get("authorization") if isinstance(parent.get("authorization"), dict) else {}
        if _s(parent_auth.get("asserted_basis")).strip():
            retry_auth = {
                "basis": parent_auth.get("asserted_basis"),
                "note": parent_auth.get("asserted_note") or "",
            }

    include_drm = bool(data.get("include_drm", False))
    recovered_urls = {
        _s(r.get("url")).strip()
        for r in (parent.get("recovered") or [])
        if isinstance(r, dict) and r.get("recovered")
    }
    drm_skipped_urls = {
        _s(f.get("url")).strip()
        for f in (parent.get("failed") or [])
        if isinstance(f, dict) and not include_drm and _s(f.get("category")) == "genuinely-DRM"
    }
    failed_urls = [
        _s(f.get("url")).strip()
        for f in (parent.get("failed") or [])
        if isinstance(f, dict)
        and _s(f.get("url")).strip()
        and (include_drm or _s(f.get("category")) != "genuinely-DRM")
    ]
    for orig_url in (parent.get("urls") or []):
        u = _s(orig_url).strip()
        if u and u not in recovered_urls and u not in failed_urls and u not in drm_skipped_urls:
            failed_urls.append(u)

    requested_subset = data.get("urls")
    if isinstance(requested_subset, list) and requested_subset:
        wanted = {_s(u).strip() for u in requested_subset if _s(u).strip()}
        retry_urls = [u for u in failed_urls if u in wanted]
    else:
        retry_urls = failed_urls

    if not retry_urls:
        # Check if there are failed staged imports that can be retried from staging
        # without re-downloading from the remote platform.
        import_failed_files = [
            _s(item.get("staged_file")).strip()
            for item in (parent.get("import_failed") or [])
            if isinstance(item, dict) and _s(item.get("staged_file")).strip()
        ]
        if import_failed_files:
            imp_body, imp_status = start_recover_import({
                "run_id": parent_run_id,
                "staged_files": import_failed_files,
                "authorization": retry_auth,
            })
            if isinstance(imp_body, dict) and imp_body.get("ok"):
                imp_body["retried_staged_files"] = list(import_failed_files)
                imp_body["retry_of"] = parent_run_id
            return imp_body, imp_status
        return {"ok": False, "error": "no failed or unrecovered URLs to retry for this run"}, 200

    next_retry_count = int(parent.get("retry_count") or 0) + 1
    body, status = start_recover_fetch({
        "urls": retry_urls,
        "auto_import": bool(data.get("auto_import", False)),
        "retry_of": parent_run_id,
        "retry_count": next_retry_count,
        "authorization": retry_auth,
    })
    if isinstance(body, dict) and body.get("ok"):
        body["retried_urls"] = list(retry_urls)
    return body, status


def start_recover_import(payload_in: Dict[str, Any]) -> Any:
    """Service behind POST /api/recover/import (request-free). Verifies staged
    files up front and starts a tracked job to fingerprint, match, import into
    Beets (without overwriting existing library items), and refresh playlists."""
    import backend.job_contract as job_contract
    from backend.app_runtime import jobs

    data = payload_in or {}

    # Authorization basis is required for import, exactly as for fetch.
    auth_basis, auth_note, auth_err = parse_recover_authorization(data)
    if auth_err:
        return {"ok": False, "error": auth_err}, 200

    run_id = _s(data.get("run_id") or "").strip()
    staged_files: List[str] = []
    metadata_by_file: Dict[str, Dict[str, Any]] = {}

    raw_files = data.get("staged_files")
    if isinstance(raw_files, list):
        for f in raw_files:
            if isinstance(f, str) and f.strip():
                staged_files.append(f.strip())
            elif isinstance(f, dict) and _s(f.get("staged_file")).strip():
                sf = _s(f.get("staged_file")).strip()
                staged_files.append(sf)
                metadata_by_file[sf] = {
                    "artist": _s(f.get("artist") or ""),
                    "title": _s(f.get("title") or ""),
                    "album": _s(f.get("album") or ""),
                }
    single_file = _s(data.get("staged_file") or "").strip()
    if single_file:
        staged_files.append(single_file)
        metadata_by_file.setdefault(single_file, {
            "artist": _s(data.get("artist") or ""),
            "title": _s(data.get("title") or ""),
            "album": _s(data.get("album") or ""),
        })

    if not staged_files and run_id:
        run_rec = recover_get_run(run_id)
        if not isinstance(run_rec, dict):
            return {"ok": False, "error": f"recovery run '{run_id}' not found"}, 200
        for rec in (run_rec.get("recovered") or []):
            if isinstance(rec, dict) and _s(rec.get("staged_file")).strip():
                staged_files.append(_s(rec.get("staged_file")).strip())

    seen: set = set()
    staged_files = [f for f in staged_files if not (f in seen or seen.add(f))]
    if not staged_files:
        return {"ok": False, "error": "staged_files or a run_id with recovered files is required"}, 200

    # Validate every staged file and provenance sidecar before creating a job.
    validated_paths: List[str] = []
    for sf in staged_files:
        resolved, _sidecar, err = _validate_staged_recover_file(sf)
        if resolved is None:
            return {"ok": False, "error": f"{Path(sf).name or sf}: {err}"}, 200
        resolved_str = str(resolved)
        validated_paths.append(resolved_str)
        if sf in metadata_by_file and resolved_str not in metadata_by_file:
            metadata_by_file[resolved_str] = metadata_by_file[sf]

    # Always enforce existing-library overwrite protection (non-configurable).
    skip_existing = True

    def _do(log, cancel_event=None):
        return recover_import_job(
            validated_paths,
            log,
            cancel_event,
            run_id=run_id,
            metadata_by_file=metadata_by_file,
            skip_existing=skip_existing,
            auth_basis=auth_basis,
            auth_note=auth_note,
        )

    label = f"Import recovered uploads: {len(validated_paths)} item(s)"
    workflow = "recover-import-" + job_contract.slug(run_id or "|".join(validated_paths))
    job = jobs.start_python(
        job_contract.guarded(_do, workflow=workflow, fail_fast_in_process=True),
        label=label,
        metadata={
            "type": "recover-import",
            "transaction_operation": "Import",
            "mutating": True,
            "file_count": len(validated_paths),
            "run_id": run_id,
        },
    )
    return {"ok": True, "job_id": job.job_id, "run_id": run_id, "file_count": len(validated_paths)}, 200
