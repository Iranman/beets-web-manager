"""Response payload shaping and display formatting (ARCH-001).
"""

from __future__ import annotations

import os, re
import urllib.error, urllib.parse, urllib.request
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, NamedTuple, Optional, Tuple
from backend.app_runtime import DOWNLOADS_ALLOWED_ROOTS, MUSIC_ROOT, PLAYLIST_DOWNLOAD_ALLOWED_ROOTS, TORRENT_SOURCE_ROOTS, _s
from backend.config_layers import safe_roots
from backend.app_runtime import _path_has_symlink_component_under, _path_is_under, _path_lexically_under

from flask import jsonify
from backend.beets_adapter import BeetsAuthError, BeetsError, BeetsUnavailableError

# ── ARCH-001 extracted code ──


def _format_duration(seconds: Any) -> str:
    try:
        total = int(round(float(seconds or 0)))
    except Exception:
        total = 0
    if total <= 0:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _json_from_flask_response(resp) -> Dict[str, Any]:
    """Extract JSON from a Flask Response, a (Response, status) tuple, or a
    service's (json_body, status) result (ARCH-001 request-free services)."""
    if isinstance(resp, tuple):
        resp = resp[0]
    if isinstance(resp, dict):
        return resp
    try:
        return resp.get_json(silent=True) or {}
    except Exception:
        return {}


# Never "/tmp": it holds lock directories and other services' files.
_DOWNLOADS_ROOTS = [str(root) for root in DOWNLOADS_ALLOWED_ROOTS]


def _review_path_text(raw: Any) -> str:
    """A Review folder path taken literally (#565): "Album ", "Album<NBSP>" and
    "Album" are different folders, so whitespace is never trimmed. A
    whitespace-only value is no path: ""."""
    text = _s(raw)
    return text if text.strip() else ""


def _review_path_has_traversal(path: str) -> bool:
    """A "." or ".." segment: the lexical form a Review row is matched on and
    the folder the filesystem resolves can differ ("root/link/../Album"
    names a third folder when link is a symlink), so such a path is refused
    before authorisation (#572 F3)."""
    return any(part in (".", "..") for part in _s(path).replace("\\", "/").split("/"))


def _import_review_path_text_error(raw: Any, *, allow_relative: bool = False) -> Optional[str]:
    text = _s(raw)  # literal: whitespace is significant (#565)
    if not text.strip():
        return "Path is required."
    raw_path = Path(text)
    raw_is_absolute = raw_path.is_absolute()
    if not allow_relative and not raw_is_absolute:
        return "Path must be an absolute container path."

    values = [text]
    current = text
    for _ in range(3):
        decoded = urllib.parse.unquote(current)
        if decoded == current:
            break
        values.append(decoded)
        current = decoded

    for value in values:
        if "\x00" in value:
            return "Path contains unsafe encoded characters."
        value_path = Path(value)
        value_is_native_absolute = os.name == "nt" and value_path.is_absolute()
        if value.startswith("\\\\") or value.startswith("//"):
            return "Path must be a POSIX container path."
        if "\\" in value and not value_is_native_absolute:
            return "Path must be a POSIX container path."
        if re.match(r"^[A-Za-z]:", value) and not value_is_native_absolute:
            return "Path must be a POSIX container path."
        if "//" in value:
            return "Path must be a POSIX container path."
        if re.search(r"%(?:2f|5c|00)", value, re.I):
            return "Path contains unsafe encoded characters."
        normalized = value.replace("\\", "/")
        parts = [part for part in normalized.split("/") if part]
        if any(part in {".", ".."} for part in parts):
            return "Path contains unsafe traversal segments."
        if allow_relative and not raw_is_absolute and value_path.is_absolute():
            return "Path contains unsafe encoded characters."
    return None


def _import_review_cleanup_roots(*, allow_music: bool = False) -> List[Path]:
    # Deliberately does NOT include QBIT_REPAIR_ALLOWED_ROOTS: that list is an
    # independently-configurable authorization boundary for a different
    # feature (qBittorrent hardlink-repair destinations, SEC-002 Wave 6).
    # Reusing it here would couple two unrelated features' authorization --
    # reconfiguring one would silently widen or narrow the other. Import
    # review's own TORRENT_SOURCE_ROOTS already covers the same download-area
    # territory for this feature's own purposes, independently configurable.
    # #251: the validated roots only, never the raw DOWNLOADS_ROOT or
    # PLAYLIST_DOWNLOAD_ROOT setting.
    roots = list(PLAYLIST_DOWNLOAD_ALLOWED_ROOTS) + [Path(root) for root in _DOWNLOADS_ROOTS] + list(TORRENT_SOURCE_ROOTS)
    # Fail closed: "/" or a root overlapping the library would let a cleanup
    # plan delete library files (security F2). The library is added only
    # explicitly, below.
    roots = list(safe_roots("import review cleanup root", roots, MUSIC_ROOT))
    if allow_music:
        roots.append(MUSIC_ROOT)
    # Not "trusted": CodeQL reads that name as a secret (#1387).
    # #894 S2: one entry per folder. Two spellings are the same root only when
    # they are the same folder (st_dev, st_ino); case-distinct roots on a
    # case-sensitive filesystem are both kept.
    contained_roots: List[Path] = []
    seen: set = set()
    for root in roots:
        try:
            resolved = root.resolve(strict=False)
        except Exception:
            resolved = root
        if not str(resolved):
            continue
        try:
            st = os.stat(resolved)
            key: Any = (st.st_dev, st.st_ino)
        except OSError:
            key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        contained_roots.append(resolved)
    return contained_roots


class ImportRootGuard(NamedTuple):
    """#894 S1: the approved roots by identity, not by spelling. ``ids`` is
    each root's ``(st_dev, st_ino)``; ``held`` adds every folder above a
    root, so a folder whose identity is in ``held`` is, or holds, an
    approved root, whatever case or normalisation its path is written in."""
    roots: List[Path]
    ids: FrozenSet[Tuple[int, int]]
    held: FrozenSet[Tuple[int, int]]


def import_root_guard(*, allow_music: bool = True, extra_roots: Any = ()) -> ImportRootGuard:
    """Build once per discovery (N-d). A root that does not exist holds
    nothing and is skipped; any other stat failure raises ``OSError``, and
    callers fail closed."""
    roots = list(_import_review_cleanup_roots(allow_music=allow_music))
    for extra in extra_roots:
        try:
            roots.append(Path(extra).resolve(strict=False))
        except (OSError, ValueError):
            continue
    ids: set = set()
    held: set = set()
    for root in roots:
        try:
            st = os.stat(root)
        except FileNotFoundError:
            continue
        ids.add((st.st_dev, st.st_ino))
        held.add((st.st_dev, st.st_ino))
        for parent in root.parents:
            st = os.stat(parent)
            held.add((st.st_dev, st.st_ino))
    return ImportRootGuard(roots, frozenset(ids), frozenset(held))


def root_guard_refusal(path: Any, guard: ImportRootGuard) -> Optional[str]:
    """Why ``path`` is not an import source by identity (S1), else None. A
    path that does not exist is not refused here; a stat failure is. Only a
    path under one of the guard's roots is checked (callers pass contained
    paths; anything else is not this check's business)."""
    real = os.path.realpath(str(path))
    for root in guard.roots:
        root_real = os.path.realpath(str(root))
        if real == root_real or real.startswith(root_real + os.sep):
            break
    else:
        return None
    try:
        st = os.stat(real)
    except FileNotFoundError:
        return None
    except OSError:
        return "Could not check the folder against the approved roots."
    key = (st.st_dev, st.st_ino)
    if key in guard.ids:
        return "Refusing to operate on an approved root."
    if key in guard.held:
        return "Refusing to operate on a folder that holds an approved root."
    return None


def _resolve_import_review_source_path(
    raw: Any,
    *,
    allow_music: bool = True,
    expected_type: Optional[str] = None,
    require_exists: bool = True,
    raise_on_error: bool = False,
    guard: Optional[ImportRootGuard] = None,
) -> Tuple[Optional[Path], Optional[str]]:
    """Resolve an Import Review source file/folder under approved roots.

    raise_on_error=True (deletion-safety callers, e.g. _remaining_audio_files):
    a GENUINE filesystem error (EACCES/EIO/ESTALE) on a path component or
    ancestor PROPAGATES as OSError instead of being reported as a validation
    refusal. A refusal here collapses to "no source / no audio" upstream, which
    prunes a Review row and unprotects the staged folder (#455/#851). Callers
    that fail closed on OSError (keep the row/folder) pass this. A real
    containment/symlink refusal (path outside the roots, a symlink component)
    still returns (None, error) for every caller -- only genuine fs errors
    change shape.

    #894 S1: a path that IS or HOLDS an approved root is refused by folder
    identity (``import_root_guard``), so another spelling of a root on a
    case- or normalisation-insensitive mount is refused too. ``guard`` is
    a guard the caller built once (discovery); it must use ``allow_music``."""
    error = _import_review_path_text_error(raw, allow_relative=False)
    if error:
        return None, error
    candidate = Path(_s(raw))
    if guard is None:
        try:
            guard = import_root_guard(allow_music=allow_music)
        except OSError:
            if raise_on_error:
                raise
            return None, "Could not check the approved roots."
    roots = guard.roots
    # #894 F2: an approved root nested under another one (TORRENT_SOURCE_ROOTS
    # inside Downloads) is still an approved root. Refuse a candidate equal to
    # ANY root before picking the containing one (and, below, once resolved).
    if any(candidate == root for root in roots):
        return None, "Refusing to operate on an approved root."
    matched_root: Optional[Path] = None
    for root in roots:
        if _path_lexically_under(candidate, root):
            matched_root = root
            break
    if matched_root is None:
        return None, "Source path is outside the allowed roots."
    if _path_has_symlink_component_under(candidate, matched_root, raise_on_error=raise_on_error):
        return None, "Source path cannot contain symlink components."
    if candidate.is_symlink():
        return None, "Source path cannot be a symlink."
    if require_exists and not candidate.exists():
        return None, "Source path does not exist."
    if expected_type == "file" and candidate.exists() and not candidate.is_file():
        return None, "Source path is not an audio file."
    if expected_type == "dir" and candidate.exists() and not candidate.is_dir():
        return None, "Source path is not a folder."
    if expected_type is None and candidate.exists() and not (candidate.is_file() or candidate.is_dir()):
        return None, "Source path is not a file or folder."
    try:
        resolved = candidate.resolve(strict=False)
        root_resolved = matched_root.resolve(strict=False)
    except OSError:
        # Genuine fs error while resolving a component/ancestor: fail closed for
        # deletion-safety callers (propagate -> keep), refuse for the rest.
        if raise_on_error:
            raise
        return None, "Invalid source path."
    except Exception:
        return None, "Invalid source path."
    if resolved == root_resolved or any(resolved == root for root in roots):  # roots are resolved
        return None, "Refusing to operate on an approved root."
    if not _path_is_under(resolved, root_resolved):
        return None, "Source path is outside the allowed roots."
    try:
        refused = root_guard_refusal(resolved, guard)
    except Exception:
        refused = "Could not check the folder against the approved roots."
    if refused:
        if raise_on_error and refused.startswith("Could not"):
            raise OSError(refused)
        return None, refused
    if expected_type == "file" and resolved.exists() and not resolved.is_file():
        return None, "Source path is not an audio file."
    if expected_type == "dir" and resolved.exists() and not resolved.is_dir():
        return None, "Source path is not a folder."
    return resolved, None


def _contained_real_dir(path: Any) -> Optional[Path]:
    """An ALREADY VALIDATED folder, contained again right before a walk in
    the form ``_resolve_import_scan_root`` uses (realpath + prefix check):
    the configured root when it is an approved root (the library included),
    its realpath when it is below one, else None."""
    real = os.path.realpath(str(path))
    for root in _import_review_cleanup_roots(allow_music=True):
        if real == os.path.realpath(str(root)):
            return root
        if real.startswith(os.path.realpath(str(root)) + os.sep):
            return Path(real)
    return None


def _resolve_import_scan_root(raw: Any) -> Tuple[Optional[Path], Optional[str]]:
    """The folder a batch import scans (F3/F4). The same checks as an Import
    Review source folder (no symlinks, no encoded tricks, under an approved
    root), except that a download root itself is allowed, so "import
    everything in Downloads" works. The music library root itself stays
    refused (the batch moves files); a library subfolder is allowed on
    purpose, for untracked albums already in the library. Existence is not
    checked here; the scan does that."""
    error = _import_review_path_text_error(raw, allow_relative=False)
    if error:
        return None, error
    candidate = Path(_s(raw).strip())
    # These roots are contained (never "/", never overlapping the library)
    # and resolved. Return the configured root, not the request value. The
    # symlinked spelling of a root (a NAS mount link) is that root (N7); only
    # an exact root match is widened, not containment below it.
    real_candidate = os.path.realpath(str(candidate))
    for root in _import_review_cleanup_roots(allow_music=False):
        if candidate == root or real_candidate == os.path.realpath(str(root)):
            return root, None
    resolved, error = _resolve_import_review_source_path(
        raw, allow_music=True, expected_type="dir", require_exists=False)
    if error or resolved is None:
        return None, error or "Invalid source path."
    real = os.path.realpath(str(resolved))
    for root in _import_review_cleanup_roots(allow_music=True):
        if real.startswith(os.path.realpath(str(root)) + os.sep):
            return Path(real), None
    return None, "Source path is outside the allowed roots."


REVIEW_ORIGIN_TYPES = {
    "playlist",
    "batch_import",
    "manual_import",
    "downloads",
    "missing_track_acquisition",
    "cleanup_leftover",
    "unknown",
}


REVIEW_ORIGIN_LABELS = {
    "playlist": "Playlist",
    "batch_import": "Batch",
    "manual_import": "Manual",
    "downloads": "Downloads",
    "missing_track_acquisition": "Missing Tracks",
    "cleanup_leftover": "Cleanup Leftovers",
    "unknown": "Unknown source",
}


REVIEW_ORIGIN_FIELDS = (
    "origin_type",
    "origin_label",
    "origin_id",
    "source_playlist_id",
    "source_playlist_name",
    "source_batch_id",
    "source_folder",
    "created_by_workflow",
)


def _normalize_review_origin_type(value: Any, allow_all: bool = False) -> str:
    raw = _s(value).strip().casefold().replace("-", "_").replace(" ", "_")
    aliases = {
        "": "all" if allow_all else "unknown",
        "all": "all",
        "all_sources": "all",
        "playlist_import": "playlist",
        "playlists": "playlist",
        "batch": "batch_import",
        "ai_batch": "batch_import",
        "ai_batch_import": "batch_import",
        "manual": "manual_import",
        "download": "downloads",
        "staging": "downloads",
        "missing_tracks": "missing_track_acquisition",
        "missing_track": "missing_track_acquisition",
        "remaining_files": "cleanup_leftover",
        "remaining_files_review": "cleanup_leftover",
        "cleanup": "cleanup_leftover",
    }
    normalized = aliases.get(raw, raw)
    if allow_all and normalized == "all":
        return "all"
    if normalized in REVIEW_ORIGIN_TYPES:
        return normalized
    return "all" if allow_all and not normalized else "unknown"


def _path_origin_hint(folder_path: str) -> Dict[str, Any]:
    raw = _s(folder_path).strip()
    if not raw or "\x00" in raw or "\\" in raw:
        return {}
    try:
        resolved, err = _resolve_import_review_source_path(raw, allow_music=True, require_exists=False)
        if err or not resolved:
            return {"source_folder": raw}
        # #251: label only paths under a validated playlist root.
        playlist_root = next((
            root.resolve(strict=False) for root in PLAYLIST_DOWNLOAD_ALLOWED_ROOTS
            if _path_is_under(resolved, root.resolve(strict=False))
        ), None)
        if playlist_root is not None:
            rel_name = ""
            try:
                parts = resolved.relative_to(playlist_root).parts
                rel_name = _s(parts[0] if parts else "").strip()
            except Exception:
                rel_name = ""
            return {
                "origin_type": "playlist",
                "origin_label": f"Playlist: {rel_name}" if rel_name else "Playlist",
                "source_playlist_name": rel_name,
                "source_folder": raw,
                "created_by_workflow": "playlist_import",
            }
        # #251: label only paths under a validated downloads root.
        if any(_path_is_under(resolved, Path(root).resolve(strict=False)) for root in _DOWNLOADS_ROOTS):
            return {
                "origin_type": "downloads",
                "origin_label": "Downloads",
                "source_folder": raw,
                "created_by_workflow": "downloads",
            }
    except Exception:
        pass
    return {"source_folder": raw}


def _review_origin_payload(folder_path: str = "", suggestion: Optional[Dict[str, Any]] = None,
                           item: Optional[Dict[str, Any]] = None,
                           origin: Optional[Any] = None,
                           evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}

    def absorb(src: Optional[Any]) -> None:
        if not src:
            return
        if isinstance(src, str):
            payload["origin_type"] = src
            return
        if not isinstance(src, dict):
            return
        if isinstance(src.get("origin"), dict):
            absorb(src.get("origin"))
        for field in REVIEW_ORIGIN_FIELDS:
            value = src.get(field)
            if value not in (None, ""):
                payload[field] = value
        if src.get("playlist_id") and not payload.get("source_playlist_id"):
            payload["source_playlist_id"] = src.get("playlist_id")
        if src.get("playlist_name") and not payload.get("source_playlist_name"):
            payload["source_playlist_name"] = src.get("playlist_name")
        if src.get("batch_job_id") and not payload.get("source_batch_id"):
            payload["source_batch_id"] = src.get("batch_job_id")
        workflow = src.get("workflow") or src.get("pipeline_source") or src.get("source")
        if workflow and not payload.get("created_by_workflow"):
            payload["created_by_workflow"] = workflow

    absorb(_path_origin_hint(folder_path))
    absorb(item)
    absorb(suggestion)
    absorb(evidence)
    absorb(origin)

    origin_type = _normalize_review_origin_type(payload.get("origin_type"))
    workflow_type = _normalize_review_origin_type(payload.get("created_by_workflow"))
    if origin_type == "unknown" and workflow_type != "unknown":
        origin_type = workflow_type
    if origin_type == "unknown":
        if payload.get("source_playlist_id") or payload.get("source_playlist_name"):
            origin_type = "playlist"
        elif payload.get("source_batch_id"):
            origin_type = "batch_import"
    payload["origin_type"] = origin_type
    if not payload.get("origin_label"):
        label = REVIEW_ORIGIN_LABELS.get(origin_type, "Unknown source")
        if origin_type == "playlist" and payload.get("source_playlist_name"):
            label = f"Playlist: {payload.get('source_playlist_name')}"
        payload["origin_label"] = label
    if not payload.get("origin_id"):
        payload["origin_id"] = (
            payload.get("source_playlist_id")
            or payload.get("source_playlist_name")
            or payload.get("source_batch_id")
            or ""
        )
    if folder_path and not payload.get("source_folder"):
        payload["source_folder"] = folder_path
    return {field: payload.get(field, "") for field in REVIEW_ORIGIN_FIELDS if payload.get(field, "") != ""}


# F16: a client may propose an identity, never evidence. Everything the
# server computes (mb_valid, confidence, preflight, track_mapping, status,
# review_evidence, folder_signature, ...) is dropped; revalidation recomputes it.
REVIEW_CLIENT_SUGGESTION_FIELDS = (
    "mb_albumid", "mb_releasegroupid", "representative_mb_albumid", "album", "albumartist",
    "artist", "year", "label", "country", "reason",
)
REVIEW_CLIENT_TEXT_MAX = 500  # per client-supplied string (suggestion and origin)


def _client_review_suggestion(raw: Any) -> Dict[str, Any]:
    """The identity a client proposes for a Review item, bounded."""
    if not isinstance(raw, dict):
        return {}
    return {k: (v[:REVIEW_CLIENT_TEXT_MAX] if isinstance(v, str) else v)
            for k in REVIEW_CLIENT_SUGGESTION_FIELDS
            for v in (raw.get(k),)
            if isinstance(v, (str, int)) and not isinstance(v, bool)}


def _client_review_origin(raw: Any, folder_path: str) -> Dict[str, str]:
    """Display-only origin labels a client sent beside a suggestion: plain
    bounded strings, and the folder is always the validated one."""
    if not isinstance(raw, dict):
        return {}
    origin = {field: _s(raw.get(field))[:REVIEW_CLIENT_TEXT_MAX] for field in REVIEW_ORIGIN_FIELDS
              if isinstance(raw.get(field), (str, int)) and not isinstance(raw.get(field), bool)
              and _s(raw.get(field)).strip()}
    if origin:
        origin["source_folder"] = folder_path
    return origin


def _compact_mb_candidate(candidate: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    c = candidate or {}
    score = c.get("_match_score") or {}
    return {
        "mb_albumid":    c.get("mb_albumid", ""),
        "album":         c.get("album", ""),
        "artist":        c.get("artist", ""),
        "year":          c.get("year", ""),
        "date":          c.get("date", ""),
        "country":       c.get("country", ""),
        "tracks":        int(c.get("tracks") or 0),
        "label":         c.get("label", ""),
        "labels":        c.get("labels", []) or [],
        "catalog_numbers": c.get("catalog_numbers", []) or [],
        "label_entries": c.get("label_entries", []) or [],
        "barcode":       c.get("barcode", ""),
        "formats":       c.get("formats", []) or [],
        "mediums":       c.get("mediums", []) or [],
        "format_summary": c.get("format_summary", ""),
        "is_vinyl":      bool(c.get("is_vinyl")),
        "status":        c.get("status", ""),
        "packaging":     c.get("packaging", ""),
        "cover_art":     c.get("cover_art"),
        "front_art":     c.get("front_art"),
        "cover_art_count": int(c.get("cover_art_count") or 0),
        "edition_count": int(c.get("edition_count") or 0),
        "edition_alternates": (c.get("edition_alternates") or [])[:5],
        "mb_score":      int(c.get("score") or score.get("mb_score") or 0),
        "match_total":   round(float(score.get("total") or 0), 3),
        "acoustid_hits": int(c.get("acoustid_release_hits") or score.get("acoustid_hits") or 0),
        "score_breakdown": score,
    }


def _leaked_db_paths_summary(rows: List[Dict[str, Any]],
                             *,
                             total_scanned: Optional[int] = None) -> Dict[str, Any]:
    safe = [r for r in rows if r.get("safe")]
    unsafe = [r for r in rows if not r.get("safe")]
    source_missing = [
        r for r in rows
        if not r.get("file_exists_at_db_path") and not r.get("file_exists_at_resolved")
    ]
    target_exists = [r for r in rows if r.get("file_exists_at_resolved")]
    return {
        "total_db_rows_scanned": int(total_scanned if total_scanned is not None else len(rows)),
        "leaked_paths_found": len(rows),
        "safe_repair_candidates": len(safe),
        "needs_review": len(unsafe),
        "source_missing": len(source_missing),
        "target_exists": len(target_exists),
        "skipped_unsafe": len(unsafe),
    }


def query_int_arg(args: Any, name: str, default: int, hi: int) -> Tuple[int, str]:
    """``(value, error)`` for a bounded non-negative integer query arg."""
    raw = args.get(name)
    if raw is None or raw == "":
        return default, ""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default, f"{name} must be an integer"
    if value < 0 or value > hi:
        return default, f"{name} must be between 0 and {hi}"
    return value, ""


def beets_offline_response(message: str = "Beets library unavailable"):
    """503 for a route that reports an unreachable engine as ENGINE_OFFLINE."""
    return jsonify({"ok": False, "error": message, "error_code": "ENGINE_OFFLINE"}), 503


def beets_auth_failed_response():
    return jsonify({"ok": False, "error": "Beets engine authentication failed.", "error_code": "ENGINE_AUTH_FAILED"}), 503


def beets_engine_error_response(ex: Exception):
    """Fixed-text translation of an adapter error: never includes str(ex)."""
    if isinstance(ex, BeetsAuthError):
        return jsonify({"ok": False, "error": "Beets engine auth failed", "error_code": "ENGINE_AUTH_ERROR"}), 502
    if isinstance(ex, BeetsUnavailableError):
        return jsonify({"ok": False, "error": "Beets engine unavailable", "error_code": "ENGINE_UNAVAILABLE"}), 503
    return jsonify({"ok": False, "error": "Beets engine error", "error_code": "ENGINE_ERROR"}), 502


def json_route_result(body: Any, status: int = 200):
    """Route return value for a request-free service result (ARCH-001).

    Keeps each route's historical return shape: a bare Response for 200, and
    (Response, status) otherwise, so direct in-process callers are unchanged."""
    response = jsonify(body)
    return response if status == 200 else (response, status)


# Stable (error_code, http_status, message) mapping shared by all three
# routes below -- keeps status codes/messages consistent without
# interpolating raw exception text (which may embed up to 200 characters of
# an unrecognized upstream error body; see composite_workflows._request()) into
# any browser-facing response.
_CONFIG_ERROR_RESPONSES = {
    "config_not_found":             (404, "Beets config.yaml not found on the engine."),
    "config_permission_denied":     (403, "Beets config.yaml is not accessible (permission denied)."),
    "config_backup_not_found":      (404, "No config.yaml backup found."),
    "config_empty":                 (400, "Empty config rejected."),
    "config_invalid_json":          (400, "Invalid config request body."),
    "config_invalid_content":       (400, "Config content must be a string."),
    "config_too_large":             (413, "Config content is too large."),
    "config_missing_revision":      (428, "Config revision is required before saving."),
    "config_revision_conflict":     (409, "Config was changed by another writer; reload before saving."),
    "config_invalid_yaml":          (400, "Invalid Beets configuration YAML."),
    "config_invalid_structure":     (400, "Invalid Beets configuration structure."),
    "config_beets_validation_failed": (400, "Beets rejected the candidate configuration."),
    "config_post_write_validation_failed": (500, "Beets rejected the committed configuration; the previous config was restored."),
    "config_read_failed":           (502, "Could not read config.yaml from the Beets engine."),
    "config_write_failed":          (502, "Could not save config.yaml on the Beets engine."),
    "config_revert_failed":         (502, "Could not revert config.yaml on the Beets engine."),
}


_CONFIG_ERROR_DEFAULT = (502, "Beets engine returned an unexpected error.")


def _config_error_response(exc: "BeetsError"):
    status, message = _CONFIG_ERROR_RESPONSES.get(exc.error_code, _CONFIG_ERROR_DEFAULT)
    return jsonify({"ok": False, "error": message, "code": exc.error_code or "config_engine_error"}), status
