"""Import, Import Review, reconciliation and AI routes (ARCH-001): HTTP handlers over the import services.
"""

from __future__ import annotations

import json, os, re, threading, time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from flask import jsonify, request
import backend.job_contract as job_contract
from backend.beets_adapter import BeetsError, BeetsUnavailableError, beets_adapter
import backend.composite_workflows as composite_workflows
from backend.json_state import atomic_write_json
import backend.import_reconciliation as _import_reconciliation
import backend.import_review_decision as _import_review_decision
from backend.ai_batch_state_service import _AI_BATCH_TERMINAL_STATUSES, _AI_BATCH_UNFINISHED_FOLDER_STATUSES, _MUSIC_FORMAT_POLICY_REVIEW_NOTE, _ai_batch_commit, _ai_batch_mark_folder, _ai_batch_public_state, _ai_batch_worker_registered, _ai_batch_write_state, _is_music_format_policy_handled_error
from backend.import_identity import WalkBudget, is_hidden_entry
from backend.ai_service import _AI_BATCH_AI_TIMEOUT, ScanRootUnreadable, _ai_batch_unit_refusal, _ai_batch_walk_units, _AI_MATCH_HISTORY_FILE, _AI_REVIEW_DECISIONS_FILE, _RECENT_IMPORTS_FILE, _recent_imports_lock, _record_recent_import_for_album, _ai_batch_active_worker_job_id, _ai_batch_control, _ai_batch_find_state, _ai_batch_latest_state, _ai_suggest_folder_internal, _run_ai_release_preflight, _validate_import_source_audio, find_match_slot
from backend.app_runtime import AUDIO_EXT, DOWNLOADS_ALLOWED_ROOTS, DOWNLOADS_ROOT, LOG_FILE, MUSIC_ROOT, _app_logger, _extract_mb_uuid, _path_is_under, _redact_security_text, _s, jobs
from backend.artwork_service import _ALBUM_ART_NAMES, _ART_EXTS, _album_art_status, _release_art_cache_info
from backend.import_reconciliation_service import _ai_batch_reconcile_state, _import_review_reconcile_job_lookup, _review_status_key
from backend.import_review_service import _STALE_STORED_SUGGESTION, _UNTRUSTED_STORED_REVIEW_PATH, _pending_item_is_ready_for_backend_auto_import, _candidate_track_comparison_payload, CANDIDATE_TRACKS_INTERACTIVE_BUDGET_SECONDS, _pending_review_audio_file, _import_review_payload_from_pending_item, _import_review_stored_item_for_path, _import_review_auto_job_for_submission, _import_review_build_revalidated_match, _import_review_job_last_line, _import_review_revalidation_preflight, _import_review_start_auto_import, _import_review_suggestion_is_stale, _manual_review_validate_album_identifier, _manual_review_validate_recording_identifier, _resolve_import_review_folder_path, _review_blocked_metadata, _review_item_origin_type, _review_queue_status_matches, _run_import_review_auto_enqueue_ready_batch, _run_import_review_revalidation, _compact_revalidation_summary, _update_pending_review_revalidation, serialize_review_alt_candidates, review_ai_availability, REVIEW_PENDING_STATUS_LABEL, IMPORT_REVIEW_REVALIDATE_JOB_TYPE, IMPORT_REVIEW_REVALIDATE_SYNC_MAX
from backend.import_service import _cached_import_target_preview, _delete_staged_import_folder, _import_review_auto_lock, _import_review_auto_state, _import_review_auto_update, _import_skipped_items, _read_log_tail, _record_import_skips, _resolve_import_source_path, evaluate_import_eligibility, start_folder_import_with_id
from backend.library_service import MISSING_MB_MOVED_TO, _delete_review_source_folder, _library_no_mb_album_matches_folder, _preserve_torrent_source_path, _review_torrent_files_protected, _scan_artist_folder_groups
from backend.matching_service import _ai_api_key, _invalidate_lib_cache
from backend.musicbrainz_service import _parse_manual_musicbrainz_identifier
from backend.pending_review_store import QUALITY_UPGRADE_INFORMATIONAL, PendingReviewLoadError, _add_to_pending, _ai_pending_lock, _apply_review_origin, _finalize_pending_review_format_policy_rejection, _load_pending_reviews, _mark_pending_review_status, _pending_review_is_quality_upgrade, _pending_review_item_is_resolved, _pending_review_matches, _record_ai_review_decision, _refresh_recovery_stage, _remove_pending_review_for_path, _review_is_terminal_import_failure, _save_pending_reviews, _trusted_stored_review_path
from backend.serializers import beets_engine_error_response, REVIEW_CLIENT_TEXT_MAX, _client_review_suggestion, _normalize_review_origin_type, _contained_real_dir, _resolve_import_review_source_path, _resolve_import_scan_root, _review_path_has_traversal, _review_path_text, _review_origin_payload, json_route_result, query_int_arg
from app import app  # noqa: E402  (route modules load after app.py defines app)
import uuid
import backend.acquisition_service as _acquisition_service
from backend.ai_service import _ai_batch_claim_qbit_slot, _ai_batch_control_lock, _ai_batch_controls, _ai_batch_initial_state, _ai_batch_load_state, _ai_batch_persist_job_association, _ai_batch_promote_worker, _ai_batch_release_worker, _ai_batch_release_worker_any, _ai_batch_reserve_worker, _ai_batch_validate_worker_handoff, _run_ai_batch_import

# ── ARCH-001 extracted code ──


def _invalid_param(error: str):
    return jsonify({"ok": False, "error": error, "error_code": "INVALID_PARAM"}), 400


def _limit_arg(source: Any, default: int, cap: int) -> Tuple[int, str]:
    """F13: a non-integer ``limit`` is a 400, not a 500; large values clamp to ``cap``."""
    value, error = query_int_arg(source, "limit", default, 10**9)
    return min(value, cap), error


@app.get("/api/unmatched-tracks")
def unmatched_tracks():
    """Tracks with no mb_trackid whose album also has no mb_albumid.
    Albums that have already been matched to MusicBrainz (mb_albumid set) are excluded
    even if individual track IDs weren't stored."""
    limit, err = _limit_arg(request.args, 300, 2000)
    if err:
        return _invalid_param(err)

    try:
        review_data = composite_workflows.get_unmatched_review_items(limit=min(limit, 1000), include_singletons=True)
    except BeetsUnavailableError as ex:
        _app_logger.warning("unmatched_tracks: Beets engine unavailable: %s", ex)
        return beets_engine_error_response(ex)

    tracks = []
    for a in review_data.get("albums", []):
        if _s(a.get("mb_albumid")).strip():
            continue  # has a Release ID, missing only its Release Group: not unmatched
        aid = int(a["id"])
        items = composite_workflows.find_all_items_by_album_id(aid)
        for item in items:
            if (item.get("mb_trackid") or "").strip():
                continue
            d = item.copy()
            d["mb_trackid"] = ""
            tracks.append(d)
    for s in review_data.get("singletons", []):
        d = s.copy()
        d["mb_trackid"] = ""
        tracks.append(d)

    tracks.sort(key=lambda t: t.get("added", 0), reverse=True)
    return jsonify({"tracks": tracks[:limit], "total": len(tracks)})


@app.get("/api/import/folder-stats")
def import_folder_stats():
    """Quick file-type breakdown of a review-item folder, shown in the
    delete-confirmation dialog so the user can see what they're about to
    remove before confirming a destructive action."""
    raw_path = _s(request.args.get("path") or "").strip()
    if not raw_path:
        return jsonify({"ok": False, "error": "path required"})
    folder, error = _resolve_import_review_folder_path(raw_path, allow_music=True)
    if error or folder is None:
        return jsonify({"ok": False, "error": error or "Invalid review folder path."}), 400
    audio_count = art_count = other_count = 0
    try:
        for entry in folder.rglob("*"):
            if not entry.is_file():
                continue
            ext = entry.suffix.lower()
            if ext in AUDIO_EXT:
                audio_count += 1
            elif ext in _ART_EXTS:
                art_count += 1
            else:
                other_count += 1
    except Exception as ex:
        _app_logger.warning("import_folder_stats failed for %r: %s", raw_path, type(ex).__name__)
        return jsonify({"ok": False, "error": "Could not scan this folder."})
    return jsonify({
        "ok": True, "path": raw_path, "exists": True,
        "audio_count": audio_count, "art_count": art_count, "other_count": other_count,
        "total_count": audio_count + art_count + other_count,
        "is_library_path": _path_is_under(folder, MUSIC_ROOT),
    })


_REVIEW_FOLDER_NOT_PENDING = "Folder is not in Pending Review, or a Needs MB ID album row match."
_TORRENT_SOURCE_PROTECTED = {
    "ok": False, "error_code": "torrent_source_protected", "code": "torrent_source_protected",
    "error": "These files belong to a torrent that qBittorrent may still be seeding. Nothing was moved or "
             "deleted; dismiss the row instead, or remove the torrent in qBittorrent.",
}


def _torrent_rows_protect(path: str) -> bool:
    """The Review torrent-row rule for a destructive route; an unreadable
    queue or rule fails closed."""
    try:
        return _review_torrent_files_protected(path)
    except Exception:
        _app_logger.warning("Could not evaluate the Review torrent rule for %r; refusing", path)
        return True


@app.post("/api/import/review-folder/delete")
def delete_import_review_folder():
    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    raw_path = _review_path_text(payload.get("path"))  # literal: "Album " is not "Album" (#565)
    if not raw_path:
        return jsonify({"ok": False, "error": "Review path is required."}), 400
    # #572 F3: refuse "."/".." before authorising, so the authorised path,
    # the torrent guard and the planner all name the same folder.
    if _review_path_has_traversal(raw_path):
        return jsonify({"ok": False, "error": _REVIEW_FOLDER_NOT_PENDING}), 400
    src_path = raw_path
    # REV-04: the client's confirmed_wrong_library_folder / allow_library_delete
    # flags are still accepted for back-compat but never authorize anything.
    # The server decides whether the path is in the library (MUSIC_ROOT), and
    # every delete must be a Pending Review folder or a Needs MB ID album row.
    try:
        album_id = int(payload.get("album_id") or 0)
    except Exception:
        album_id = 0
    log: List[str] = []

    # CodeQL #1422: confine the request path to the engine's own cleanup
    # roots (the library included) before anything else uses it. The pending
    # and album-row gates below already imply this; the inline realpath +
    # prefix check is the form static analysis recognises as a barrier. Same
    # fixed refusal as the pending gate, so it adds no classification oracle.
    real_path = os.path.realpath(src_path)
    resolved = None
    for root in composite_workflows._import_review_allowed_roots(True):
        if real_path.startswith(os.path.join(root, "")):
            resolved = Path(real_path)
            break
    if resolved is None:
        return jsonify({"ok": False, "error": _REVIEW_FOLDER_NOT_PENDING}), 400
    is_library_path = _path_is_under(resolved, MUSIC_ROOT)
    lexical = Path(os.path.normpath(src_path))
    lexical_library = lexical == Path(os.path.normpath(str(MUSIC_ROOT))) or \
        Path(os.path.normpath(str(MUSIC_ROOT))) in lexical.parents
    if is_library_path != lexical_library:
        # A symlinked component moves the path into or out of the library:
        # refuse rather than guess which side the operator meant.
        return jsonify({"ok": False, "error": "Symlinks are not permitted."}), 400
    missing_mbid_album_match = _library_no_mb_album_matches_folder(album_id, str(resolved))

    if not missing_mbid_album_match and not _pending_review_matches(src_path, ""):
        return jsonify({"ok": False, "error": _REVIEW_FOLDER_NOT_PENDING}), 400
    # A qBittorrent (or preserved quality-upgrade) row at, inside or above
    # the folder may still be seeding: refuse unless the row is a copy the
    # app made. Dismissing the row still works. The planner re-checks.
    if _torrent_rows_protect(src_path):
        return jsonify(_TORRENT_SOURCE_PROTECTED), 409

    # CodeQL #1388: the ValueError and the log carry executor and exception
    # text (paths, raw errors). Both stay in the server log; the client gets
    # one fixed message per refusal kind and no log.
    try:
        result = _delete_review_source_folder(
            src_path,
            log,
            # Library files are quarantined (rollbackable), never deleted.
            confirmed_wrong_library_folder=is_library_path,
            album_id=album_id if missing_mbid_album_match else 0,
        )
        _app_logger.info("delete_import_review_folder log for %r: %r", src_path, log)
        return jsonify({"ok": True, **result})
    except ValueError as ex:
        _app_logger.warning("delete_import_review_folder refused for %r: %r; log: %r", src_path, ex, log)
        return jsonify({"ok": False, "error": _import_review_cleanup_plan_error(
            {"error": str(ex)}, "Could not delete source folder.")}), 400
    except Exception as ex:
        _app_logger.warning("delete_import_review_folder failed for %r: %s; log: %r", src_path, type(ex).__name__, log)
        return jsonify({"ok": False, "error": "Could not delete source folder."}), 500


# CodeQL #1365: the planner's error can be raw ValueError text with resolved
# paths. Answer one fixed message per refusal kind; the original text is
# logged server-side. The planner's structured ``code`` wins; refusals that
# carry none are told apart by their engine-fixed wording, in this order.
_IMPORT_REVIEW_PLAN_CODE_ERRORS = {
    "import_review_target_contains_library":
        "The cleanup folder contains the music library; choose a folder below the downloads root instead.",
    "import_review_library_delete_refused":
        "A selected file is inside the music library; deleting it needs the explicit library-delete confirmation.",
    "import_review_unsafe_root": "An allowed cleanup root is unsafe; check the downloads root configuration.",
    "invalid_request": "Invalid cleanup request.",
}
# (prefix, suffix, message): matched against the engine's fixed wording at
# both ends, so a user path embedded in the middle never changes the kind.
_IMPORT_REVIEW_PLAN_ERRORS = (
    ("Review path is required.", "", "Review path is required."),
    ("A folder or file path is required.", "", "Review path is required."),
    ("Path contains unsafe encoded characters.", "", "Path contains unsafe encoded characters."),
    ("Symlinks are not permitted: ", "", "Symlinks are not permitted."),
    ("Cannot delete approved root ", " itself.", "Cannot clean up an approved root folder itself."),
    ("Review folder path ", " is inside music library.", "Review folder is inside the music library."),
    ("Target path ", " is outside allowed root boundaries.", "Review folder or file is outside the allowed cleanup roots."),
    ("Source path ", " is outside allowed root boundaries.", "Review folder or file is outside the allowed cleanup roots."),
    ("Invalid review folder path.", "", "Invalid cleanup request."),
    ("Invalid cleanup request.", "", "Invalid cleanup request."),
    # Coded engine refusals, for callers that only see the text (the folder
    # delete route gets a bare ValueError from _delete_review_source_folder).
    ("Cleanup target ", "; refusing.", _IMPORT_REVIEW_PLAN_CODE_ERRORS["import_review_target_contains_library"]),
    ("", " is inside the music library; deleting it needs the library-delete gate.",
     _IMPORT_REVIEW_PLAN_CODE_ERRORS["import_review_library_delete_refused"]),
    ("Allowed cleanup root ", "", _IMPORT_REVIEW_PLAN_CODE_ERRORS["import_review_unsafe_root"]),
)


def _import_review_cleanup_plan_error(plan_res: Dict[str, Any],
                                      default: str = "Failed to create file cleanup plan.") -> str:
    by_code = _IMPORT_REVIEW_PLAN_CODE_ERRORS.get(str(plan_res.get("code") or ""))
    if by_code:
        return by_code
    text = str(plan_res.get("error") or "")
    for prefix, suffix, message in _IMPORT_REVIEW_PLAN_ERRORS:
        if text.startswith(prefix) and text.endswith(suffix):
            return message
    return default


@app.post("/api/import/review-files/cleanup")
def cleanup_import_review_files():
    payload = request.get_json(silent=True) or {}
    folder_path = _s(payload.get("path"))  # literal paths (#565)
    review_item_id = _s(payload.get("review_item_id"))
    action = _s(payload.get("action") or "quarantine_rejected").strip().lower()
    raw_files = payload.get("files") if isinstance(payload.get("files"), list) else []
    log: List[str] = []

    if action not in {"quarantine_rejected", "quarantine_duplicate", "delete_rejected", "delete_duplicate"}:
        return jsonify({"ok": False, "error": "Unsupported cleanup action.", "log": log}), 400
    if not folder_path.strip():
        return jsonify({"ok": False, "error": "Review folder path is required.", "log": log}), 400
    if not raw_files:
        return jsonify({"ok": False, "error": "At least one cleanup file is required.", "log": log}), 400
    # #572 F3: same traversal refusal as Delete Folder, before authorising.
    if _review_path_has_traversal(folder_path):
        return jsonify({"ok": False, "error": "Review item does not match the source folder.", "log": log}), 400

    if not _pending_review_matches(folder_path, review_item_id):
        return jsonify({"ok": False, "error": "Review item does not match the source folder.", "log": log}), 400

    # Same torrent rule as Delete Folder: nothing is planned or applied.
    if _torrent_rows_protect(folder_path):
        return jsonify({**_TORRENT_SOURCE_PROTECTED, "log": log}), 409

    allow_delete = bool(payload.get("allow_delete"))
    # #380 F3: "rejected"/"duplicate" is the client's claim; the backend
    # holds no per-file proof that a file is rejected and not in the
    # library. A delete_* request is therefore downgraded to the matching
    # quarantine (restorable through rollback), never a permanent delete.
    # allow_delete is kept for the audit record only.
    requested_action = action
    if action.startswith("delete_"):
        action = "quarantine_" + action[len("delete_"):]
        log.append("Permanent delete downgraded to quarantine: the server cannot prove these files are rejected.")
    plan_req = {
        "path": folder_path,
        "files": raw_files,
        "action": action,
        "allow_delete": allow_delete,
    }
    try:
        plan_res = composite_workflows.plan_import_review_cleanup(plan_req)
        if not plan_res.get("ok"):
            _app_logger.warning("cleanup_import_review_files plan refused for %r: %s", folder_path, plan_res.get("error"))
            if plan_res.get("code") == "torrent_source_protected":
                return jsonify({**_TORRENT_SOURCE_PROTECTED, "log": log}), 409
            return jsonify({"ok": False, "error": _import_review_cleanup_plan_error(plan_res),
                            "code": plan_res.get("code"),
                            "log": log}), 400

        op_id = plan_res.get("operation_id")
        # The operator's explicit cleanup request is the approval; apply
        # records it through a CAS so a concurrent caller cannot apply twice.
        apply_res = composite_workflows.apply_import_review_cleanup(
            op_id, approved_by="operator request (import review file cleanup)")
        if not apply_res.get("ok"):
            return jsonify({"ok": False, "operation_id": op_id, "status": apply_res.get("status"),
                            "code": apply_res.get("code"),
                            "error": apply_res.get("error", "Failed to apply cleanup plan."),
                            "deleted": apply_res.get("deleted", []), "quarantined": apply_res.get("moved", []),
                            "failures": apply_res.get("failures", []),
                            "log": apply_res.get("log", log)}), 400

        deleted = apply_res.get("deleted", [])
        moved = apply_res.get("moved", [])
        skipped = apply_res.get("skipped", [])
        for l in apply_res.get("log", []):
            log.append(f"  {l}")

        # Update pending review item state & audit log
        folder_p = Path(folder_path)
        remaining_audio = 0
        if folder_p.exists() and folder_p.is_dir():
            try:
                for f in folder_p.rglob("*"):
                    if f.is_file() and f.suffix.lower() in AUDIO_EXT:
                        remaining_audio += 1
            except Exception:
                pass

        pending_review_removed = False
        if remaining_audio == 0:
            try:
                pending_review_removed = bool(_remove_pending_review_for_path(folder_path, log))
            except Exception as ex:
                log.append(f"  Pending review removal warning: {type(ex).__name__}")
        else:
            try:
                _mark_pending_review_status(folder_path, "files_cleaned_up", note=f"Remaining audio files: {remaining_audio}")
            except Exception:
                pass

        try:
            _record_ai_review_decision(action, folder_path, note=f"Cleaned up files: {len(deleted)} deleted, {len(moved)} quarantined")
        except Exception:
            pass

        return jsonify({
            "ok": True,
            "operation_id": op_id,
            "action": action,
            "requested_action": requested_action,
            "downgraded_to_quarantine": requested_action != action,
            "quarantined": moved,
            "deleted": deleted,
            "skipped": skipped,
            "quarantined_count": len(moved),
            "deleted_count": len(deleted),
            "skipped_count": len(skipped),
            "remaining_audio_count": remaining_audio,
            "pending_review_removed": pending_review_removed,
            "log": log,
        })
    except BeetsError as ex:
        # SEC-002 CodeQL repository-wide closure finding: BeetsClient._request()
        # falls back to embedding up to 200 raw response-body characters in
        # this exception's message for any non-JSON/unrecognized engine
        # error response (e.g. an unexpected proxy/framework error page),
        # which could carry stack-trace-shaped text -- never interpolate it
        # directly into a client-facing response (see reimport_disk()'s
        # identical, already-hardened handling of this exact exception type).
        _app_logger.warning("cleanup_import_review_files BeetsError for %r: %s", folder_path, ex)
        return jsonify({"ok": False, "error": "Could not cleanup review files.", "log": log}), 400
    except Exception as ex:
        _app_logger.exception("cleanup_import_review_files failed for %r", folder_path)
        return jsonify({"ok": False, "error": "Could not cleanup review files.", "log": log}), 500


@app.get("/api/recent-imports")
def get_recent_imports():
    """Return the list of recently imported albums (from reimport-disk)."""
    try:
        data = json.loads(_RECENT_IMPORTS_FILE.read_text()) if _RECENT_IMPORTS_FILE.exists() else []
    except Exception:
        data = []
    return jsonify({"imports": _with_art_album_ids(_newest_row_per_release(data))})


def _newest_row_per_release(entries: Any) -> Any:
    """One row per release: the file is an append-only log, newest first, so
    an album imported again (a re-import later merged into the existing
    album) has an older row too. Keep the newest, the one whose
    ``transaction_id`` the Undo link names. Same ``mb_albumid`` means the same
    release, so same release group and edition; distinct editions of one
    release group stay distinct albums. Rows without a release id are kept."""
    if not isinstance(entries, list):
        return entries
    seen, out = set(), []
    for e in entries:
        mbid = _s(e.get("mb_albumid")).strip().lower() if isinstance(e, dict) else ""
        if mbid in seen:
            continue
        if mbid:
            seen.add(mbid)
        out.append(e)
    return out


_ART_IDS_TTL = 300.0
_art_ids_cache: Optional[Tuple[float, Dict[str, List[Tuple[int, str]]]]] = None


def _art_album_ids_by_release() -> Optional[Dict[str, List[Tuple[int, str]]]]:
    """mb_albumid -> [(library album id, artpath)], cached for ``_ART_IDS_TTL``
    seconds so the Workbench's 45 s poll does not read every album each time.
    None when the read fails (nothing is cached then)."""
    # ponytail: one whole-library map with a 300 s TTL and no lock (a race only
    # means two reads); a cover for an album added since shows up within 5 min.
    # Upgrade to invalidation on library change if that lag or memory matters.
    global _art_ids_cache
    now = time.monotonic()
    if _art_ids_cache and now - _art_ids_cache[0] < _ART_IDS_TTL:
        return _art_ids_cache[1]
    try:
        rows = beets_adapter.get_fields("album", ("mb_albumid", "artpath"))
    except Exception:
        _app_logger.warning("Recently Imported: could not read library albums for cover art", exc_info=True)
        return None
    ids: Dict[str, List[Tuple[int, str]]] = {}
    for row in rows:
        mbid = _s(row.get("mb_albumid")).strip().lower()
        if mbid and row.get("id"):
            ids.setdefault(mbid, []).append((int(row["id"]), _s(row.get("artpath")).strip()))
    _art_ids_cache = (now, ids)
    return ids


def _shared_art_album_id(match: List[Tuple[int, str]]) -> Optional[int]:
    """The album whose cover stands for every album in ``match``: the only one,
    or the lowest id when all of them point at the same art file (duplicate
    records of one folder). None when their art could differ."""
    if len(match) == 1:
        return match[0][0]
    arts = {os.path.normpath(art) for _, art in match}
    if len(arts) == 1 and next(iter(arts)) != ".":
        return min(aid for aid, _ in match)
    return None


def _entry_folder_cover(entry: Dict[str, Any]) -> str:
    """The cover file in the row's own album folder (``aldir``), for GET
    /api/disk-art; "" when there is none, it resolves (symlinks included)
    outside ``MUSIC_ROOT``, or the folder cannot be read. That route re-checks
    the roots."""
    aldir = _s(entry.get("aldir")).strip()
    if not aldir or not os.path.isabs(aldir):
        return ""
    try:
        folder = Path(aldir)
        if not _path_is_under(folder, MUSIC_ROOT):
            return ""
        for name in _ALBUM_ART_NAMES:
            p = folder / name
            if p.is_file() and _path_is_under(p, MUSIC_ROOT):  # resolves symlinks
                return str(p)
    except OSError:  # unreadable folder: no cover, never a failed History read
        return ""
    return ""


def _with_art_album_ids(entries: Any) -> Any:
    """Older History rows were recorded without ``album_id``, so their covers
    could not load. Add ``art_album_id``: the library album holding the row's
    ``mb_albumid``, or, when several do and all share one art file, the lowest
    id. When their art could differ, add ``art_disk_path`` (the row folder's own
    cover) instead, if there is one. A cover-art hint only, never identity:
    nothing is chosen between differing covers, and nothing is written back."""
    if not isinstance(entries, list):
        return entries
    wanted = {_s(e.get("mb_albumid")).strip().lower() for e in entries
              if isinstance(e, dict) and not e.get("album_id") and _s(e.get("mb_albumid")).strip()}
    if not wanted:
        return entries
    ids = _art_album_ids_by_release()
    if ids is None:
        return entries
    for e in entries:
        if isinstance(e, dict) and not e.get("album_id"):
            match = ids.get(_s(e.get("mb_albumid")).strip().lower(), [])
            if not match:
                continue
            aid = _shared_art_album_id(match)
            if aid is not None:
                e["art_album_id"] = aid
            else:
                cover = _entry_folder_cover(e)
                if cover:
                    e["art_disk_path"] = cover
    return entries


@app.get("/api/ai-match-history")
def get_ai_match_history():
    limit, err = _limit_arg(request.args, 50, 200)
    if err:
        return _invalid_param(err)
    try:
        data = json.loads(_AI_MATCH_HISTORY_FILE.read_text()) \
               if _AI_MATCH_HISTORY_FILE.exists() else []
    except Exception:
        data = []
    return jsonify({"ok": True, "history": data[:limit]})


@app.post("/api/recent-imports/clear")
def clear_recent_imports():
    """Clear the recent imports log (under the History lock, so it never
    interleaves with a recorder's load-modify-write, #893 N5)."""
    with _recent_imports_lock:
        atomic_write_json(_RECENT_IMPORTS_FILE, [])
    return jsonify({"ok": True})


# ── Import log ────────────────────────────────────────────────────────────────

@app.get("/api/import-log")
def import_log():
    limit, err = _limit_arg(request.args, 300, 1000)
    if err:
        return _invalid_param(err)
    # Only the last 8 MB of beet.log is read; ``total`` counts the lines in it.
    lines = _read_log_tail(LOG_FILE)
    return jsonify({"ok": True, "lines": lines[-limit:] if limit else [], "total": len(lines)})


@app.get("/api/import-skipped")
def import_skipped():
    """Return folder paths that were skipped (no MusicBrainz match) from the beet import log.
    The beet log format for skips is:  skip /path/to/folder
    Multiple folders can appear on one line separated by '; '.
    """
    limit, err = _limit_arg(request.args, 500, 2000)
    if err:
        return _invalid_param(err)
    skipped = _import_skipped_items(limit)
    return jsonify({"ok": True, "skipped": skipped, "total": len(skipped)})


def _review_row_search_text(row: Dict[str, Any]) -> str:
    values = [
        row.get("title"), row.get("artist"), row.get("album"), row.get("path"),
        row.get("folder"), row.get("folder_name"), row.get("reason"), row.get("status"),
        row.get("status_key"), row.get("origin_label"), row.get("source_playlist_name"),
        row.get("source_batch_id"), row.get("created_by_workflow"), row.get("mb_albumid"),
        row.get("mb_releasegroupid"), row.get("year"), row.get("confidence"),
        row.get("blocked_reason"), row.get("blocked_next_action"),
    ]
    # #395 QA: the fields the client-side search used to match on.
    evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
    folder = evidence.get("folder") if isinstance(evidence.get("folder"), dict) else {}
    values += [folder.get("guessed_artist"), folder.get("guessed_album"), folder.get("guessed_year")]
    preflight = evidence.get("preflight") if isinstance(evidence.get("preflight"), dict) else {}
    if preflight.get("acoustid_mismatch"):
        top = preflight.get("acoustid_top_release")
        values.append(
            f"AcoustID fingerprint mismatch: selected release {preflight.get('acoustid_target_hits') or 0} hit(s), "
            f"strongest alternate {preflight.get('acoustid_top_hits') or 0} hit(s)." + (f" Top release: {top}." if top else ""))
    return " ".join(_s(v) for v in values if v).casefold()


def _review_row_has_evidence(row: Dict[str, Any]) -> bool:
    evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
    return bool(evidence.get("top_candidates") or evidence.get("preflight"))


def _review_row_confidence(suggestion: Dict[str, Any], evidence: Dict[str, Any]) -> str:
    """The SINGLE review-row confidence (ARCH-030 E1). For a recovery item it
    derives from the matching_decision CONTRACT (the fresh carrier packet),
    never the stale coarse ``suggestion['confidence']`` ("low") copied at queue
    time. A non-recovery row keeps the suggestion value unchanged."""
    from backend.recovery_carrier import contract_confidence
    ev = evidence if isinstance(evidence, dict) else {}
    rc_pkt = ev.get("recovery_carrier") if isinstance(ev.get("recovery_carrier"), dict) else None
    if rc_pkt is not None:
        md = rc_pkt.get("matching_decision") if isinstance(rc_pkt.get("matching_decision"), dict) else {}
        conf = _s(rc_pkt.get("confidence")) or contract_confidence(md)
        # A recovery item reflects the contract (or "" while none is computed
        # yet) -- it never falls back to the stale suggestion "low".
        return conf
    md = ev.get("matching_decision") if isinstance(ev.get("matching_decision"), dict) else {}
    conf = contract_confidence(md)
    return conf or _s(suggestion.get("confidence", ""))


_SKIPPED_SCAN_CAP = 2000  # same ceiling as /api/import-skipped

# Bounded listing of recovery carriers surfaced in Review. A full listing would
# be unbounded; we cap and SURFACE the cap (never silently truncate).
_RECOVERY_REVIEW_SCAN_CAP = 1000


def _review_rows_for_stuck_recovery_carriers(
    exclude_carrier_ids: set, exclude_paths: set
) -> Tuple[List[Dict[str, Any]], bool]:
    """Surface recovery carriers stuck in ``review_required`` as Review rows.

    F9 (ARCH-030): under Option C a NO_RESULT recovery the deterministic gate
    declines lands in ``review_required`` WITHOUT an enqueued pending-review row
    (the advancer's keep path only transitions carrier state), so it was
    invisible in Import Review and the user could neither see nor act on their
    missing-track recovery. This read-only pass lists those carriers and
    flattens each via the SAME ``review_identity`` packet the enqueued recovery
    rows and the RecoveryReviewCard already render (recovery_carrier_id, canonical
    mb_releasegroupid, existing_album_id, wanted/expected tracks, per-track
    status, matching_decision, review_reason). Only ``review_required`` is
    surfaced -- the other advanceable states (downloading/downloaded/verifying/
    created/failed) are still progressing and the advancer re-evaluates them, so
    they will auto-complete or be moved to review_required by a later sweep.

    Deduped against the already-built pending rows by carrier id AND staged path
    so a carrier the non-auto hand-off DID enqueue is never shown twice. Returns
    (rows, truncated); ``truncated`` is True when the bounded listing hit the cap
    so the caller can surface it instead of silently dropping carriers."""
    import backend.recovery_carrier as recovery_carrier
    try:
        carriers = recovery_carrier.list_carriers_by_state(
            ("review_required",), limit=_RECOVERY_REVIEW_SCAN_CAP)
    except Exception:
        _app_logger.exception("import_review_queue: could not list recovery carriers")
        return [], False
    truncated = len(carriers) >= _RECOVERY_REVIEW_SCAN_CAP
    rows: List[Dict[str, Any]] = []
    for carrier in carriers:
        cid = _s(carrier.get("carrier_id")).strip()
        if not cid or cid in exclude_carrier_ids:
            continue
        staged = _s(carrier.get("staged_folder_path")).strip()
        if not staged:
            try:
                folders = recovery_carrier.staged_folders_for(cid)
            except Exception:
                folders = []
            staged = _s(folders[0]).strip() if folders else ""
        if staged and os.path.normpath(staged) in exclude_paths:
            continue
        try:
            packet = recovery_carrier.review_identity(carrier)
        except Exception:
            continue
        existing_album_id = int(packet.get("existing_album_id") or 0)
        existing_ids = [existing_album_id] if existing_album_id else []
        dest = _s(packet.get("destination_album_path"))
        album_label = Path(dest).name if dest else (Path(staged).name if staged else "")
        reason = _s(packet.get("review_reason")) or "Recovery could not auto-resolve; needs manual review."
        evidence = {"recovery_carrier": packet}
        rows.append({
            "id": "recovery:" + cid,
            "type": "pending_ai",
            "status": REVIEW_PENDING_STATUS_LABEL,
            "status_key": "pending_ai",
            "title": album_label or ("Recovery " + cid),
            "artist": "",
            "album": album_label,
            "year": 0,
            "path": staged,
            "folder": str(Path(staged).parent) if staged else "",
            "folder_name": Path(staged).name if staged else "",
            "confidence": _review_row_confidence({}, evidence),
            "reason": reason,
            "mb_albumid": "",
            "mb_releasegroupid": _s(packet.get("mb_releasegroupid")),
            "mb_releasegroupurl": "",
            "mb_url": "",
            "mb_valid": False,
            "suggestion_stale": False,
            "existing_album_ids": existing_ids,
            "existing_album_id": existing_album_id,
            "tracks": 0,
            "sort_ts": float(carrier.get("updated_at") or 0),
            "evidence": evidence,
        })
    return rows, truncated


@app.get("/api/import/review-queue")
def import_review_queue():
    """Import decisions only: pending-review folders and skipped imports.
    No Beets reads, so it answers while Beets is down. Library albums and
    tracks missing MusicBrainz IDs are served by /api/library/missing-mb-ids."""
    limit, err = query_int_arg(request.args, "limit", 500, 10**9)
    limit = min(limit, 5000)
    offset, offset_err = query_int_arg(request.args, "offset", 0, 10**9)
    if err or offset_err:
        return jsonify({"ok": False, "error": err or offset_err, "error_code": "INVALID_PARAM"}), 400
    origin_filter = _normalize_review_origin_type(request.args.get("origin_type"), allow_all=True)
    status_filter = _review_status_key(request.args.get("status") or "all")
    search_filter = _s(request.args.get("search") or "").strip().casefold()
    evidence_only = _s(request.args.get("evidence_only") or "").strip().casefold() in {"1", "true", "yes"}

    if status_filter == "library_no_mb":
        # Back-compat for one minor release: the status moved to the Library view.
        return jsonify({"ok": True, "items": [], "total": 0, "offset": offset, "limit": limit,
                        "counts": {"all": 0, "pending_ai": 0, "skipped": 0},
                        "origin_counts": {"all": 0}, "moved_to": MISSING_MB_MOVED_TO})

    rows: List[Dict[str, Any]] = []
    try:
        for item in _load_pending_reviews(prune_resolved=False):
            item_status = _s(item.get("status") or "Pending AI").strip() or "Pending AI"
            item_status_key = _review_status_key(item_status)
            if item_status_key in {"import_enqueueing", "import_queued"}:
                continue
            s = item.get("suggestion") or {}
            origin_info = _review_origin_payload(
                item.get("path", ""),
                s,
                item=item,
                evidence=item.get("evidence") or {},
            )
            # Step 2 (ARCH-030 E1): refresh the carrier packet FIRST so both the
            # row's single confidence and its served evidence derive from the
            # live matching_decision contract, never the stale coarse suggestion.
            refreshed_evidence = _refresh_recovery_stage(item.get("evidence") or {})
            blocked = _review_blocked_metadata(item_status, s.get("reason", ""), s, item.get("evidence") or {})
            # Same allowlist as Missing IDs: an older row can hold an AI-written URL (#580).
            mb_url = _s(s.get("mb_url"))
            mb_rg_url = _s(s.get("mb_releasegroupurl"))
            # PD-09: the stored default "Pending AI" is a legacy queue name;
            # nothing waits on AI (see review_ai_availability). The status_key
            # stays the queue filter key.
            item_evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
            det_caps = ((item_evidence.get("deterministic_decision") or {}).get("evidence_capabilities") or {}) \
                if isinstance(item_evidence.get("deterministic_decision"), dict) else {}
            rows.append({
                "id": "pending:" + item.get("path", ""),
                "type": "pending_ai",
                "status": REVIEW_PENDING_STATUS_LABEL if item_status == "Pending AI" else item_status,
                "status_key": item_status_key,
                "blocked_reason": blocked.get("reason", ""),
                "blocked_next_action": blocked.get("next_action", ""),
                "title": s.get("album") or item.get("folder_name") or Path(item.get("path", "")).name,
                "artist": s.get("albumartist", ""),
                "album": s.get("album", ""),
                # The best candidate's names, shown beside the files' own (#894).
                "candidate_artist": s.get("candidate_artist", ""),
                "candidate_album": s.get("candidate_album", ""),
                "year": _review_row_year(s.get("year")),
                "path": item.get("path", ""),
                "folder": str(Path(item.get("path", "")).parent) if item.get("path") else "",
                "folder_name": item.get("folder_name", ""),
                "confidence": _review_row_confidence(s, refreshed_evidence),
                "reason": s.get("reason", ""),
                "mb_albumid": s.get("mb_albumid", ""),
                "mb_releasegroupid": s.get("mb_releasegroupid", ""),
                "mb_releasegroupurl": mb_rg_url if mb_rg_url.startswith("https://musicbrainz.org/") else "",
                "mb_url": mb_url if mb_url.startswith("https://musicbrainz.org/") else "",
                "mb_valid": bool(s.get("mb_valid")),
                # ARCH-034: surface the same staleness the unattended import
                # computes, so the Review page can mark a stored suggestion
                # stale instead of silently needing a fresh Find Match. Cheap
                # unless the item has a stored folder_signature (early-returns
                # False otherwise); does not weaken Apply's own requirement.
                "suggestion_stale": _import_review_suggestion_is_stale(item),
                "existing_album_ids": s.get("existing_album_ids") or [],
                "existing_album_id": int((s.get("existing_album_ids") or [0])[0] or 0),
                # Q1 D06: the folder's audio file count recorded when the row
                # was queued (no file reads on this request path).
                "tracks": _review_row_tracks(s.get("track_count") or det_caps.get("audio_files")),
                "sort_ts": float(item.get("added_at") or 0),
                # Recompute the carrier-backed recovery stage FRESH at read time
                # so the queue reflects the carrier's current state, not the
                # snapshot captured when the item was queued (QA Finding 7).
                "evidence": refreshed_evidence,
                # PR3/Lane C: the ranked alternative candidates (best verified +
                # why + alternatives, per-track from stored evidence) as a clean
                # UI contract, projected from refreshed_evidence -- never re-ranked.
                "alt_candidates": serialize_review_alt_candidates(refreshed_evidence, include_per_track=True),
                **origin_info,
            })
    except Exception:
        _app_logger.exception("import_review_queue: could not load pending review items")

    # F9 (ARCH-030): also surface recovery carriers stuck in review_required that
    # were never enqueued as a pending row, deduped against the rows above by
    # carrier id and staged path so an already-enqueued carrier is not doubled.
    recovery_excluded_ids = set()
    recovery_excluded_paths = set()
    for r in rows:
        if r.get("path"):
            recovery_excluded_paths.add(os.path.normpath(r["path"]))
        _rc = (r.get("evidence") or {}).get("recovery_carrier")
        if isinstance(_rc, dict):
            _cid = _s(_rc.get("recovery_carrier_id")).strip()
            if _cid:
                recovery_excluded_ids.add(_cid)
    recovery_rows, recovery_truncated = _review_rows_for_stuck_recovery_carriers(
        recovery_excluded_ids, recovery_excluded_paths)
    rows.extend(recovery_rows)

    # F18: a folder already in Pending Review is not listed again as skipped.
    pending_paths = {os.path.normpath(r["path"]) for r in rows if r.get("path")}
    try:
        skipped_deep_scan = status_filter == "skipped"
        skipped_limit = _SKIPPED_SCAN_CAP
        skipped_max_log_lines = 0 if skipped_deep_scan else 2000
        for s in _import_skipped_items(skipped_limit, deep_scan=skipped_deep_scan, max_log_lines=skipped_max_log_lines):
            if os.path.normpath(s.get("path", "")) in pending_paths:
                continue
            rows.append({
                "id": "skipped:" + s["path"],
                "type": "skipped",
                "status": "Skipped",
                "status_key": "skipped",
                "title": s.get("filename") or Path(s.get("path", "")).name,
                "artist": "",
                "album": "",
                "year": 0,
                "path": s.get("path", ""),
                "folder": s.get("folder", ""),
                "reason": s.get("reason", ""),
                "tracks": 0,
                "sort_ts": 0,
            })
    except Exception:
        _app_logger.exception("import_review_queue: could not load skipped imports")

    for row in rows:
        if not row.get("origin_type"):
            _apply_review_origin(
                row,
                _review_origin_payload(
                    row.get("path", ""),
                    row,
                    item=row,
                    evidence=row.get("evidence") or {},
                ),
            )

    # Pending before skipped, newest first within each; skipped rows keep the
    # loader's newest-first order (stable sort). Sorted in full, then sliced (F5).
    rows.sort(key=lambda r: ({"pending_ai": 0, "skipped": 1}.get(r["type"], 9), -float(r.get("sort_ts") or 0)))

    status_rows = [r for r in rows if _review_queue_status_matches(r, status_filter)]
    if evidence_only:
        status_rows = [r for r in status_rows if _review_row_has_evidence(r)]
    if search_filter:
        status_rows = [r for r in status_rows if search_filter in _review_row_search_text(r)]

    origin_counts = Counter(_review_item_origin_type(r) for r in status_rows)
    origin_counts["all"] = len(status_rows)
    filtered_rows = status_rows
    if origin_filter != "all":
        filtered_rows = [r for r in status_rows if _review_item_origin_type(r) == origin_filter]

    counts = Counter(r["type"] for r in filtered_rows)
    page = filtered_rows[offset:offset + limit]
    for r in page:
        # Cover art the release-art cache already holds (local disk only, no
        # provider call). The Submissions list shows only this URL, so a row
        # whose art was never cached shows its blank sleeve instead of
        # requesting /api/release-art-cache/<rgid> and getting a 404.
        url = _release_art_cache_info(_s(r.get("mb_releasegroupid")).lower()).get("url")
        if url:
            r["cover_art_url"] = url
    return jsonify({
        "ok": True,
        "items": page,
        "total": len(filtered_rows),
        "offset": offset,
        "limit": limit,
        "counts": {"all": len(filtered_rows), "pending_ai": counts["pending_ai"], "skipped": counts["skipped"]},
        "origin_counts": dict(origin_counts),
        # F9: surfaced when the bounded recovery-carrier listing was capped, so
        # the client knows some stuck recoveries may not be shown (no silent drop).
        "recovery_review_truncated": recovery_truncated,
        # PD-09: whether the optional AI helper can run, and what to do if not.
        "ai_status": review_ai_availability(),
    })


def _review_row_year(value: Any) -> int:
    try:
        year = int(_s(value).strip()[:4] or 0)
    except ValueError:
        return 0
    return year if 1000 <= year <= 9999 else 0


def _review_row_tracks(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


@app.post("/api/import/cleanup-stale")
def import_cleanup_stale():
    removed_folder_gone = 0
    removed_resolved = 0
    audit: List[tuple] = []
    kept = []
    try:
        with _ai_pending_lock:
            items = _load_pending_reviews(strict=True)
            for item in items:
                path = _s((item or {}).get("path", "")).strip()
                # #442/#446: a terminal import failure is immune to the
                # folder-gone prune too (mirrors the resolved guard below);
                # only an explicit user dismiss or a successful re-import
                # clears it, even when its staged folder was deleted.
                if (path and not Path(path).exists()
                        and not _review_is_terminal_import_failure(item or {})):
                    audit.append(("cleanup_stale", path, item,
                                  "removed by cleanup-stale: folder missing from disk"))
                    removed_folder_gone += 1
                    continue
                if _pending_review_item_is_resolved(item or {}):
                    audit.append(("cleanup_stale", path, item,
                                  "removed by cleanup-stale: album already resolved in Beets"))
                    removed_resolved += 1
                    continue
                kept.append(item)
            if removed_folder_gone or removed_resolved:
                _save_pending_reviews(kept)
    except Exception as ex:
        _app_logger.warning("Pending-review cleanup-stale failed: %s", type(ex).__name__)
        return jsonify({"ok": False, "error": "Could not clean up pending review."}), 500
    for decision, path, item, note in audit:
        try:
            _record_ai_review_decision(
                decision,
                path,
                item.get("suggestion") or {},
                item.get("evidence") or {},
                note=note,
            )
        except Exception:
            pass
    return jsonify({
        "ok": True,
        "removed_total": removed_folder_gone + removed_resolved,
        "removed_folder_gone": removed_folder_gone,
        "removed_resolved": removed_resolved,
        "remaining": len(kept),
    })


@app.get("/api/candidates/<mb_albumid>/tracks")
def candidate_tracks(mb_albumid: str):
    """Return per-track comparison between a MusicBrainz release and a local folder."""
    folder = request.args.get("folder", "").strip()
    release_group_id = request.args.get("release_group_id", "").strip()
    # Interactive: bounded, so the Review card answers instead of spinning.
    payload = _candidate_track_comparison_payload(mb_albumid, folder, release_group_id=release_group_id,
                                                  budget_seconds=CANDIDATE_TRACKS_INTERACTIVE_BUDGET_SECONDS)
    status = 200 if payload.get("ok") else 400
    return jsonify(payload), status


@app.get("/api/import-review/pending-audio")
def import_review_pending_audio():
    """Stream one downloaded, not-yet-imported file of a Review row, read-only,
    so an ambiguous match can be checked by ear. Takes the row's review id
    (``pending:`` or a ``recovery:`` carrier row, the latter by ``file`` only) and
    either the track comparison's ``source_index`` (``track``) or the exact
    basename of one of the row's files (``file``), never both and never a path
    (see ``_pending_review_audio_file``). Range works like the library stream: 206
    for a satisfiable range, 416 with ``Content-Range: bytes */N`` for one past
    the end, and an unparsable Range is ignored (200, RFC 9110)."""
    import mimetypes
    import stat as _stat
    from flask import Response as _FlaskResponse
    from werkzeug.http import parse_range_header
    from werkzeug.wsgi import wrap_file
    gone = jsonify({"ok": False, "error": "This file is no longer in the download folder."}), 404
    if "file" in request.args:
        found = None if "track" in request.args else _pending_review_audio_file(
            request.args.get("id", ""), file=request.args.get("file", ""))
    else:
        track, error = query_int_arg(request.args, "track", -1, 10000)
        found = None if error else _pending_review_audio_file(request.args.get("id", ""), track)
    if found is None:
        return gone
    path, checked = found
    # #928 F1: open the checked file itself. O_NOFOLLOW refuses a symlink
    # swapped in after the check (where the platform has it); the fstat must
    # be the same regular file (st_dev, st_ino) that passed the checks. A file
    # that vanished or changed since is the same 404.
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        return gone
    st = os.fstat(fd)
    # An ancestor folder swapped for a symlink between the realpath check and
    # the lstat moves both onto the same outside file, so also ask the kernel
    # where the open file really is: it must be the checked path. Skipped
    # where /proc is not available.
    proc = f"/proc/self/fd/{fd}"
    try:
        where = os.readlink(proc) if os.path.isdir("/proc/self/fd") else str(path)
    except OSError:
        where = ""
    if (not _stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (checked.st_dev, checked.st_ino)
            or where != str(path)
            # Linux reuses a deleted file's inode at once, so a file deleted and
            # recreated at the same path can keep (st_dev, st_ino) (#928 B1).
            # Windows sets ctime lazily after a write (it read ~1 ms apart via
            # path and handle), so ctime is compared on POSIX only.
            or (st.st_size, st.st_mtime_ns) != (checked.st_size, checked.st_mtime_ns)
            or (os.name == "posix" and st.st_ctime_ns != checked.st_ctime_ns)):
        os.close(fd)
        return gone
    size = st.st_size
    range_header = request.headers.get("Range", "")
    ranges = parse_range_header(range_header) if range_header else None
    if ranges is not None and ranges.range_for_length(size) is None:
        os.close(fd)
        # Answered here: the app's HTTPException handler would send JSON
        # without the Content-Range a 416 must carry.
        resp = _FlaskResponse(status=416)
        del resp.headers["Content-Type"]
        resp.headers["Content-Range"] = f"bytes */{size}"
    else:
        resp = _FlaskResponse(wrap_file(request.environ, os.fdopen(fd, "rb")), direct_passthrough=True,
                              mimetype=mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        resp.content_length = size
        resp.last_modified = st.st_mtime
        if not range_header or ranges is not None:  # an unparsable Range is ignored: 200
            resp = resp.make_conditional(request.environ, accept_ranges=True, complete_length=size)
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/api/import-review/manual-id/validate")
def import_review_manual_id_validate():
    """Resolve a user-entered MusicBrainz UUID/URL through backend-owned validation."""
    payload = request.get_json(silent=True) or {}
    parsed = _parse_manual_musicbrainz_identifier(payload.get("musicbrainz_id") or payload.get("mbid") or "")
    if not parsed.get("ok"):
        return jsonify(parsed), 400
    target_kind = _s(payload.get("target_kind") or "").strip().lower()
    try:
        if target_kind == "item":
            body, status = _manual_review_validate_recording_identifier(parsed, payload)
        else:
            body, status = _manual_review_validate_album_identifier(parsed, payload)
    except Exception as ex:
        _app_logger.error("Manual MusicBrainz validation failed: %s", type(ex).__name__)
        return jsonify({"ok": False, "error": "MusicBrainz validation could not be completed."}), 500
    return jsonify(body), status


@app.post("/api/folders/import-target-preview")
def import_target_preview():
    """Read-only target path preview for Import Review selected matches."""
    payload = request.get_json(silent=True) or {}
    return jsonify(_cached_import_target_preview(payload))


@app.post("/api/import-review/decision")
def import_review_decision():
    """Read-only: the authoritative Import Review action decision (bucket,
    blocked/ready, block reason, next action, action label, source files)
    for each entry ``{"item", "mbid", "selected_match", "target_preview_state"}``
    (ARCH-005; see backend/import_review_decision.py)."""
    payload = request.get_json(silent=True) or {}
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries or len(entries) > 200:
        return jsonify({"ok": False, "error": "entries must be a list of 1-200 decision inputs"}), 400
    if not all(isinstance(entry, dict) and isinstance(entry.get("item"), dict) for entry in entries):
        return jsonify({"ok": False, "error": "each entry needs an item object"}), 400
    return jsonify({"ok": True, "decisions": [_import_review_decision.decide(entry) for entry in entries]})


@app.post("/api/import-review/auto-enqueue-ready")
def import_review_auto_enqueue_ready():
    payload = request.get_json(silent=True) or {}
    limit, err = _limit_arg(payload, 5, 25)
    if err:
        return _invalid_param(err)
    return jsonify(_run_import_review_auto_enqueue_ready_batch(limit or 5))


@app.post("/api/import-review/auto-enqueue-ready/job")
def import_review_auto_enqueue_ready_job():
    payload = request.get_json(silent=True) or {}
    limit, err = _limit_arg(payload, 5, 25)
    if err:
        return _invalid_param(err)
    limit = limit or 5

    def _do(log, cancel_event=None):
        return _run_import_review_auto_enqueue_ready_batch(limit, log, cancel_event)

    # F10: typed and deduplicated, so two ready-batches never run at once.
    job = jobs.start_python(_do, label="Auto-import ready review items", metadata={
        "type": "import-review-auto-enqueue-ready", "category": "import", "mutating": True,
        "dedupe_key": "import-review-auto-enqueue-ready", "limit": limit})
    return jsonify({"ok": True, "job_id": job.job_id, "limit": limit})


@app.post("/api/import/recovery/advance")
def import_recovery_advance_job():
    """Start the bounded, idempotent missing-track-recovery advancer
    (ARCH-030 Step 2): re-evaluate stuck / review_required carriers against the
    matching contract and hand gate-passing ones to verified insertion. The job
    is deduplicated (dedupe_key) and guarded by a workflow lock, so a second
    start while one runs returns 409 via the DuplicateJobError handler."""
    import backend.recovery_service as recovery_service
    payload = request.get_json(silent=True) or {}
    limit, err = _limit_arg(payload, recovery_service.DEFAULT_ADVANCE_LIMIT, 200)
    if err:
        return _invalid_param(err)
    job = recovery_service.start_recovery_advance_job(limit=limit or recovery_service.DEFAULT_ADVANCE_LIMIT)
    return jsonify({"ok": True, "job_id": job.job_id, "limit": limit})


@app.get("/api/import/recovery/status")
def import_recovery_advance_status():
    """Latest rolling missing-track-recovery sweep status (#762): the structured
    counts, when it last ran, whether it changed anything, and the next scheduled
    check. Read-only -- the scheduled tick writes this sidecar every ~120s even
    when it records no job, so the UI shows passive progress without the Job
    History flood. Auth-gated by the global before_request boundary like every
    other setup/import read route."""
    import backend.recovery_service as recovery_service
    status = recovery_service.read_advance_status()
    return jsonify({"ok": True, "status": status, "has_run": bool(status)})


@app.get("/api/import-reconciliation/reviews")
def import_reconciliation_reviews():
    """Reconciliation decisions held for review (both files kept)."""
    status = _s(request.args.get("status") or "open").strip().lower()
    records = _import_reconciliation.load_reviews()
    if status != "all":
        records = [r for r in records if _s(r.get("status")) == status]
    return jsonify({"ok": True, "reviews": records[-500:], "count": len(records)})


@app.post("/api/import-reconciliation/reviews/<review_id>/resolve")
def import_reconciliation_resolve(review_id: str):
    """Apply a reviewer's choice through the engine's controlled transactions."""
    payload = request.get_json(silent=True) or {}
    review_id = _s(review_id).strip()
    if not re.fullmatch(r"[0-9a-f]{32}", review_id):
        return jsonify({"ok": False, "error": "invalid review id"}), 400
    try:
        result = _import_reconciliation.resolve_review(review_id, payload.get("choice"), composite_workflows)
    except (BeetsUnavailableError, BeetsError):
        return jsonify({"ok": False, "error": "Beets engine is unavailable.", "code": "beets_unavailable"}), 503
    if result.get("ok"):
        _invalidate_lib_cache()
        return jsonify(result)
    status = {"not_found": 404, "already_resolved": 409, "album_identity_unproven": 409}.get(result.get("code"), 400)
    return jsonify(result), status


@app.post("/api/import-review/auto-enqueue")
def import_review_auto_enqueue():
    # #604: only the folder path comes from the client; identity, scores
    # and track mapping come from the stored pending Review item.
    item = _import_review_stored_item_for_path((request.get_json(silent=True) or {}).get("path"))
    if item is None:
        return jsonify({"ok": False, "queued": False, "error": "No pending Review item for this folder."}), 404
    # #617: the same readiness checks as the ready-items batch.
    if _trusted_stored_review_path(_review_path_text(item.get("path"))) is None:
        return jsonify({"ok": False, "queued": False, "error": _UNTRUSTED_STORED_REVIEW_PATH}), 400
    if _import_review_suggestion_is_stale(item):
        return jsonify({"ok": False, "queued": False, "error": _STALE_STORED_SUGGESTION}), 409
    payload = _import_review_payload_from_pending_item(item)
    eligibility = evaluate_import_eligibility(payload)
    if QUALITY_UPGRADE_INFORMATIONAL["error"] in (eligibility.get("blocking_reasons") or []):
        return jsonify({**QUALITY_UPGRADE_INFORMATIONAL, "queued": False, "eligibility": eligibility}), 409
    if not _pending_item_is_ready_for_backend_auto_import(item):
        return jsonify({"ok": False, "queued": False, "eligibility": eligibility,
                        "error": "This Review item is not ready to import automatically."}), 409
    if not eligibility.get("eligible"):
        reason = "; ".join(eligibility.get("blocking_reasons") or []) or "Import is not eligible to queue."
        return jsonify({"ok": False, "queued": False, "error": reason, "eligibility": eligibility}), 400
    key = _s(eligibility.get("idempotency_key")).strip()
    try:
        with _import_review_auto_lock:
            result = _import_review_start_auto_import(payload, eligibility)
        return jsonify(result)
    except Exception as ex:
        reason = str(ex)
        if _is_music_format_policy_handled_error(reason):
            folder_path = _review_path_text(payload.get("path"))
            outcome = _finalize_pending_review_format_policy_rejection(
                folder_path,
                reason,
                idempotency_key=key,
            )
            _import_review_auto_update(key, status=outcome.get("status"), error=outcome.get("note"))
            handled_eligibility = dict(eligibility)
            handled_eligibility["blocking_reasons"] = [outcome.get("note") or _MUSIC_FORMAT_POLICY_REVIEW_NOTE]
            return jsonify({
                "ok": True,
                "queued": False,
                "handled": True,
                "retryable": False,
                "status": outcome.get("status"),
                "pending_review_exists": outcome.get("pending_review_exists"),
                "note": outcome.get("note"),
                "eligibility": handled_eligibility,
            })
        _app_logger.warning("import_review_auto_enqueue failed: %s", type(ex).__name__)
        _import_review_auto_update(key, status="failed", error=reason)
        _mark_pending_review_status(
            _review_path_text(payload.get("path")),
            "auto_enqueue_failed",
            reason,
            idempotency_key=key,
        )
        return jsonify({"ok": False, "error": "Could not queue this import.", "eligibility": eligibility}), 500


# #623: auto-enqueue refuses auto_enqueue_failed items until revalidated.
_REVALIDATE_TO_REQUEUE = "revalidate this Review item to queue it again."
_LOST_ENQUEUE_NOTE = f"Import enqueue acknowledgement was lost and no active job was found; {_REVALIDATE_TO_REQUEUE}"


@app.post("/api/import-review/auto-enqueue/reconcile")
def import_review_auto_enqueue_reconcile():
    # #617: bookkeeping keys off the stored pending Review item, never the
    # request body; only the folder path comes from the client.
    item = _import_review_stored_item_for_path((request.get_json(silent=True) or {}).get("path"))
    if item is None:
        return jsonify({"ok": False, "queued": False, "error": "No pending Review item for this folder."}), 404
    # #623: same stored-path trust check as auto-enqueue.
    if _trusted_stored_review_path(_review_path_text(item.get("path"))) is None:
        return jsonify({"ok": False, "queued": False, "error": _UNTRUSTED_STORED_REVIEW_PATH}), 400
    payload = _import_review_payload_from_pending_item(item)
    eligibility = evaluate_import_eligibility(payload)
    stored_key = _s(item.get("auto_import_idempotency_key")).strip()
    key = _s(eligibility.get("idempotency_key") or stored_key).strip()
    job = _import_review_auto_job_for_submission(payload, key)
    folder_path = _review_path_text(payload.get("path"))
    state = _import_review_auto_state().get(key) if key else {}
    state_job_id = _s((state or {}).get("job_id")).strip() if isinstance(state, dict) else ""
    state_job = jobs.get(state_job_id) if state_job_id else None
    if not job and state_job:
        job = state_job
    if job and job.status == "running":
        _mark_pending_review_status(
            folder_path,
            "import_queued",
            "Import job running.",
            job_id=job.job_id,
            idempotency_key=key,
        )
        return jsonify({
            "ok": True,
            "queued": True,
            "existing_job": True,
            "reconciled": True,
            "job_id": job.job_id,
            "job_status": job.status,
            "eligibility": eligibility,
        })
    if job and job.status in {"failed", "success"}:
        note = _import_review_job_last_line(job) or f"Import job {job.status}."
        if job.status == "failed" and _is_music_format_policy_handled_error(note):
            outcome = _finalize_pending_review_format_policy_rejection(
                folder_path,
                note,
                job_id=job.job_id,
                idempotency_key=key,
            )
            _import_review_auto_update(key, status=outcome.get("status"), job_id=job.job_id, error=outcome.get("note"))
            handled_eligibility = dict(eligibility)
            handled_eligibility["blocking_reasons"] = [outcome.get("note") or _MUSIC_FORMAT_POLICY_REVIEW_NOTE]
            return jsonify({
                "ok": True,
                "queued": False,
                "existing_job": True,
                "reconciled": True,
                "handled": True,
                "job_id": job.job_id,
                "job_status": job.status,
                "retryable": False,
                "status": outcome.get("status"),
                "pending_review_exists": outcome.get("pending_review_exists"),
                "note": outcome.get("note"),
                "eligibility": handled_eligibility,
            })
        status = "remaining_files_review" if job.status == "success" else "auto_enqueue_failed"
        _mark_pending_review_status(
            folder_path,
            status,
            note,
            job_id=job.job_id,
            idempotency_key=key,
        )
        _import_review_auto_update(key, status=job.status, job_id=job.job_id, error=note)
        return jsonify({
            "ok": True,
            "queued": False,
            "existing_job": True,
            "reconciled": True,
            "job_id": job.job_id,
            "job_status": job.status,
            "retryable": job.status in ("failed", "cancelled"),
            "note": note,
            "eligibility": eligibility,
        })
    # #623: nothing was ever enqueued for this item (no stored key, no
    # auto-import state), so there is nothing to reconcile; leave its status.
    if not (stored_key or _s(item.get("auto_import_job_id")).strip() or state):
        return jsonify({
            "ok": True,
            "queued": False,
            "reconciled": False,
            "note": "No auto-import was recorded for this Review item; status unchanged.",
            "eligibility": eligibility,
        })
    if state_job_id and not state_job:
        _import_review_auto_update(
            key,
            status="stale_job_missing",
            job_id="",
            stale_job_id=state_job_id,
            error=f"Previous auto-import job is no longer in the job store; {_REVALIDATE_TO_REQUEUE}",
        )
    _mark_pending_review_status(
        folder_path,
        "auto_enqueue_failed",
        _LOST_ENQUEUE_NOTE,
        idempotency_key=key,
    )
    return jsonify({
        "ok": True,
        "queued": False,
        "reconciled": True,
        "retryable": True,
        "note": _LOST_ENQUEUE_NOTE,
        "eligibility": eligibility,
    })


@app.post("/api/import/reconcile-job")
def import_reconcile_job():
    payload = request.get_json(silent=True) or {}
    job_id = _s(payload.get("job_id")).strip()
    source_path = _s(payload.get("source_path"))  # literal paths (#565)
    review_item_id = _s(payload.get("review_item_id"))
    if not source_path.strip():
        source_path = ""
    idempotency_key = _s(payload.get("idempotency_key") or payload.get("auto_import_idempotency_key")).strip()
    if not source_path and review_item_id.startswith("pending:"):
        source_path = review_item_id[len("pending:"):]
    if source_path:
        trusted_source, source_error = _resolve_import_review_source_path(
            source_path,
            allow_music=True,
            expected_type=None,
            require_exists=False,
        )
        if source_error or trusted_source is None:
            return jsonify({"ok": False, "error": source_error or "Source path is not allowed."}), 400
        source_path = str(trusted_source)
    job = _import_review_reconcile_job_lookup(job_id, source_path, review_item_id, idempotency_key)
    if job:
        job_log = list(getattr(job, "log", []) or [])
        last = next((_s(line).strip() for line in reversed(job_log[-20:]) if _s(line).strip()), "")
        meta = getattr(job, "metadata", {}) or {}
        job_source_path = source_path or _review_path_text(meta.get("path"))
        if job.status == "failed" and job_source_path and _is_music_format_policy_handled_error(last):
            outcome = _finalize_pending_review_format_policy_rejection(
                job_source_path,
                last,
                job_id=job.job_id,
                idempotency_key=idempotency_key,
            )
            return jsonify({
                "ok": True,
                "job_id": job.job_id,
                "review_item_id": review_item_id,
                "status": outcome.get("status"),
                "handled": True,
                "reconciled": True,
                "retryable": False,
                "step": "format_policy_handled",
                "note": outcome.get("note"),
                "pending_review_exists": outcome.get("pending_review_exists"),
                "log": job_log[-20:],
            })
        return jsonify({
            "ok": True,
            "job_id": job.job_id,
            "review_item_id": review_item_id,
            "status": job.status,
            "reconciled": True,
            "step": "job_store",
            "note": f"Import job {job.status}.",
            "log": job_log[-20:],
        })
    pending = _pending_review_matches(source_path, review_item_id) if source_path else False
    source_exists = bool(source_path and Path(source_path).exists())
    if pending:
        return jsonify({
            "ok": True,
            "job_id": job_id,
            "review_item_id": review_item_id,
            "status": "returned_to_review",
            "reconciled": True,
            "retryable": True,
            "step": "pending_review_exists",
            "note": "Job missing — returned to review.",
            "pending_review_exists": True,
            "source_exists": source_exists,
        })
    if source_path and not source_exists:
        return jsonify({
            "ok": True,
            "job_id": job_id,
            "review_item_id": review_item_id,
            "status": "likely_completed",
            "reconciled": True,
            "step": "source_missing",
            "note": "Source folder is gone and no pending review remains; import likely completed.",
            "pending_review_exists": False,
            "source_exists": False,
        })
    return jsonify({
        "ok": True,
        "job_id": job_id,
        "review_item_id": review_item_id,
        "status": "import_job_missing",
        "reconciled": True,
        "retryable": True,
        "step": "job_not_found",
        "note": "No active import job was found; item can return to the review queue.",
        "pending_review_exists": False,
        "source_exists": source_exists,
    })


@app.post("/api/import-review/revalidate")
def import_review_revalidate():
    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get("review_item_ids") or ([] if not payload.get("review_item_id") else [payload.get("review_item_id")])
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    if not isinstance(raw_ids, list):
        raw_ids = []
    review_ids = {_s(value).strip() for value in raw_ids if _s(value).strip()}
    explicit_all = payload.get("all") is True or payload.get("review_all") is True
    auto_enqueue = payload.get("auto_enqueue") is True
    limit, err = _limit_arg(payload, 2000, 2000)
    if err:
        return _invalid_param(err)
    limit = limit or 2000
    if not review_ids and not explicit_all:
        return jsonify({
            "ok": False,
            "error": "review_item_ids required unless all=true",
            "reviewed_count": 0,
            "updated_count": 0,
            "queued_count": 0,
            "failed_count": 0,
            "items": [],
        }), 400
    if explicit_all:
        review_ids = set()
    if explicit_all or len(review_ids) > IMPORT_REVIEW_REVALIDATE_SYNC_MAX:
        # F10: a large revalidation is one tracked job; a second start while
        # it runs answers 409 job_already_running (DuplicateJobError handler).
        def _do(log, cancel_event=None):
            return _compact_revalidation_summary(_run_import_review_revalidation(
                review_ids, auto_enqueue=auto_enqueue, limit=limit, log=log, cancel_event=cancel_event))

        job = jobs.start_python(_do, label="Revalidate Import Review items", metadata={
            "type": IMPORT_REVIEW_REVALIDATE_JOB_TYPE,
            "category": "import",
            "mutating": auto_enqueue,
            "dedupe_key": IMPORT_REVIEW_REVALIDATE_JOB_TYPE,
            "auto_enqueue": auto_enqueue,
            "all": explicit_all,
            "item_count": len(review_ids),
        })
        return jsonify({"ok": True, "job_id": job.job_id, "mode": "job"}), 202
    return jsonify(_run_import_review_revalidation(review_ids, auto_enqueue=auto_enqueue, limit=limit))


@app.post("/api/folders/ai-suggest")
@find_match_slot
def ai_suggest_folder():
    """Identify an unimported folder using AI + MusicBrainz.
    Body: { "path": "/downloads/Artist/Album (Year)" }
    Returns: { ok, suggestion: { mb_albumid, album, albumartist, year, label, country, confidence, reason, mb_valid, mb_url } }
    """
    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    folder_path = _review_path_text(payload.get("path"))
    return jsonify(_ai_suggest_folder_internal(folder_path))


@app.post("/api/folders/import-with-id")
def import_folder_with_id():
    """Two-step import for a skipped folder:"""
    payload = request.get_json(silent=True)
    body, status = start_folder_import_with_id(payload if isinstance(payload, dict) else {}, human_review=True)
    return json_route_result(body, status)


_ai_batch_skip_event = threading.Event()


@app.get("/api/ai-pending-review")
def get_ai_pending_review():
    return jsonify({"ok": True, "items": _load_pending_reviews()})


@app.get("/api/ai-review-decisions")
def get_ai_review_decisions():
    limit, err = _limit_arg(request.args, 100, 500)
    if err:
        return _invalid_param(err)
    try:
        data = (
            json.loads(_AI_REVIEW_DECISIONS_FILE.read_text())
            if _AI_REVIEW_DECISIONS_FILE.exists() else []
        )
        if not isinstance(data, list):
            data = []
    except Exception:
        data = []
    return jsonify({"ok": True, "items": data[:limit]})


# SEC-006: fixed text, never the exception's.
_REVIEW_QUEUE_UNREADABLE = ({"ok": False, "error": "Review Queue could not be read; nothing was changed."}, 503)


@app.post("/api/ai-pending-review")
def add_ai_pending_review():
    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    if not _s(payload.get("path")).strip():
        return jsonify({"ok": False, "error": "path required"}), 400
    # Same roots as an Import Review source folder; never the library or a root itself.
    folder, path_error = _resolve_import_review_source_path(
        payload.get("path"), allow_music=False, expected_type="dir")
    if path_error or folder is None:
        return jsonify({"ok": False, "error": path_error or "Source path is not allowed."}), 400
    folder_path = str(folder)
    suggestion = _client_review_suggestion(payload.get("suggestion"))
    allow_existing = payload.get("allow_existing") is True
    origin = _review_origin_payload(folder_path, suggestion, origin=payload)
    if _normalize_review_origin_type(origin.get("origin_type")) == "unknown":
        origin = {**origin, "origin_type": "manual_import", "origin_label": "Manual", "created_by_workflow": "manual_import"}
    # Origin is display-only client text: plain strings, bounded, and the
    # folder is always the validated one (security LOW-1).
    origin = {k: _s(v)[:REVIEW_CLIENT_TEXT_MAX] for k, v in origin.items()}
    origin["source_folder"] = folder_path
    try:
        added = _add_to_pending(folder_path, suggestion, allow_existing=allow_existing, origin=origin)
    except PendingReviewLoadError:
        return _REVIEW_QUEUE_UNREADABLE
    return jsonify({"ok": True, "added": bool(added), "skipped_existing": not bool(added)})


@app.delete("/api/ai-pending-review")
def clear_ai_pending_review():
    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    folder_path = _review_path_text(payload.get("path"))
    clear_all = payload.get("all") is True
    # F15: an empty body must never wipe the whole queue; clearing all needs
    # an explicit {"all": true}.
    if not folder_path and not clear_all:
        return jsonify({"ok": False, "error": "path required (or all: true to clear every item)"}), 400
    removed_items = []
    with _ai_pending_lock:
        try:
            items = _load_pending_reviews(strict=True)
        except PendingReviewLoadError:
            return _REVIEW_QUEUE_UNREADABLE
        if folder_path:
            removed_items = [i for i in items if i.get("path") == folder_path]
            items = [i for i in items if i.get("path") != folder_path]
        else:
            removed_items = list(items)
            items = []
        _save_pending_reviews(items)
    for item in removed_items:
        _record_ai_review_decision(
            "cleared",
            item.get("path", ""),
            item.get("suggestion") or {},
            item.get("evidence") or {},
            note="manual pending review clear",
        )
    return jsonify({"ok": True})


@app.post("/api/ai-batch/reconcile-artwork")
def ai_batch_reconcile_artwork():
    """Reconcile a persisted AI-batch folder's artwork_status/artwork_retryable
    against the album's actual current artwork state. Called by the Intake
    UI after the manual artwork-retry job (POST /api/albums/<aid>/fetch-art,
    started from a folder with artwork_retryable=true) reaches a terminal
    state -- job creation alone never proves success, so this re-reads the
    album and verifies real on-disk art via the same _album_art_status()
    check the rest of the art-repair system already uses, rather than
    trusting a client-claimed outcome.

    batch_job_id, folder_id, and artwork_job_id are all required -- there is
    no "latest batch" fallback, since guessing the wrong batch or the wrong
    retry job would silently reconcile the wrong folder. The artwork job is
    validated against the job store (must exist, must be this folder's
    album, must be terminal) rather than trusted from the client, and the
    album's real on-disk artwork always wins over what the job claims: a job
    that reports failure/cancellation/timeout while art is verifiably
    present still reconciles to "fetched"."""
    payload = request.get_json(silent=True) or {}
    batch_job_id = _s(payload.get("batch_job_id")).strip()
    folder_id = _s(payload.get("folder_id")).strip()
    artwork_job_id = _s(payload.get("artwork_job_id")).strip()
    if not batch_job_id:
        return jsonify({"ok": False, "error": "batch_job_id is required", "code": "batch_job_id_required"}), 400
    if not folder_id:
        return jsonify({"ok": False, "error": "folder_id is required", "code": "folder_id_required"}), 400
    if not artwork_job_id:
        return jsonify({"ok": False, "error": "artwork_job_id is required", "code": "artwork_job_id_required"}), 400

    state = _ai_batch_find_state(batch_job_id)
    if not state:
        return jsonify({"ok": False, "error": "AI batch state not found"}), 404
    folder = (state.get("folder_states") or {}).get(folder_id)
    if not folder:
        return jsonify({"ok": False, "error": "Folder not found in this batch"}), 404

    try:
        album_id = int(folder.get("album_id") or 0)
    except Exception:
        album_id = 0

    if not album_id:
        _ai_batch_mark_folder(
            state, folder_id,
            artwork_status="skipped_no_album",
            artwork_retryable=False,
        )
        _ai_batch_write_state(state)
        return jsonify({"ok": True, "state": _ai_batch_public_state(state)})

    job = jobs.get(artwork_job_id)
    if job is None:
        return jsonify({"ok": False, "error": "Artwork job not found", "code": "artwork_job_not_found"}), 404
    job_metadata = getattr(job, "metadata", {}) or {}
    try:
        job_album_id = int(job_metadata.get("album_id") or 0)
    except Exception:
        job_album_id = 0
    if _s(job_metadata.get("type")) != "album_art_repair" or job_album_id != album_id:
        return jsonify({"ok": False, "error": "Artwork job does not match this folder's album", "code": "artwork_job_mismatch"}), 400
    if job.status == "running":
        return jsonify({"ok": False, "error": "Artwork job has not finished yet", "code": "artwork_job_not_terminal"}), 409

    try:
        art_status = _album_art_status(album_id)
        has_art = bool(art_status and art_status.get("has_local_art"))
    except Exception as ex:
        # Fail closed: verification itself failing is never treated as
        # success, and the exception text is never returned or persisted
        # raw -- only ever through the shared redaction helper.
        log_note = _redact_security_text(ex)
        has_art = False
        _ai_batch_mark_folder(state, folder_id, last_error=log_note)

    if has_art:
        artwork_status = "fetched"
        artwork_retryable = False
    else:
        job_state = getattr(job, "state", {}) or {}
        terminal_outcome = _s(job_state.get("terminal_outcome") or "")
        if terminal_outcome == "cancelled":
            artwork_status = "cancelled"
        elif terminal_outcome == "timed_out":
            artwork_status = "timed_out"
        else:
            artwork_status = "failed"
        artwork_retryable = True

    _ai_batch_mark_folder(
        state, folder_id,
        artwork_status=artwork_status,
        artwork_retryable=artwork_retryable,
    )
    _ai_batch_write_state(state)
    return jsonify({"ok": True, "state": _ai_batch_public_state(state)})


@app.post("/api/ai-batch-skip")
def ai_batch_skip():
    payload = request.get_json(silent=True) or {}
    ident = _s(payload.get("batch_job_id") or payload.get("job_id")).strip()
    state = _ai_batch_find_state(ident) if ident else _ai_batch_latest_state()
    if not state:
        _ai_batch_skip_event.set()
        return jsonify({"ok": True, "legacy": True})

    batch_job_id = state.get("batch_job_id") or ident
    control = _ai_batch_control(batch_job_id)
    folder_id = _s(payload.get("folder_id")).strip()
    if folder_id:
        control["skip_folder_ids"].add(folder_id)
    elif payload.get("skip_stale"):
        now = time.time()
        for fid, folder in (state.get("folder_states") or {}).items():
            started = float(folder.get("ai_suggest_started_at") or 0)
            if folder.get("status") == "ai_running" and started and now - started > _AI_BATCH_AI_TIMEOUT:
                control["skip_folder_ids"].add(fid)
    else:
        control["skip_current"] = True
    _ai_batch_skip_event.set()
    return jsonify({"ok": True, "batch_job_id": batch_job_id})


@app.post("/api/ai-batch-pause")
def ai_batch_pause():
    payload = request.get_json(silent=True) or {}
    ident = _s(payload.get("batch_job_id") or payload.get("job_id")).strip()
    state = _ai_batch_find_state(ident) if ident else _ai_batch_latest_state()
    if not state:
        return jsonify({"ok": False, "error": "No active AI batch found"}), 404
    control = _ai_batch_control(state.get("batch_job_id") or ident)
    control["pause"] = True
    state["status"] = "pausing"
    state["current_step"] = "pause requested"
    _ai_batch_commit(state, None)
    return jsonify({"ok": True, "batch_job_id": state.get("batch_job_id"), "state": _ai_batch_public_state(state)})


@app.post("/api/ai-batch-stop")
def ai_batch_stop():
    payload = request.get_json(silent=True) or {}
    ident = _s(payload.get("batch_job_id") or payload.get("job_id")).strip()
    state = _ai_batch_find_state(ident) if ident else _ai_batch_latest_state()
    if not state:
        return jsonify({"ok": False, "error": "No active AI batch found"}), 404
    batch_job_id = state.get("batch_job_id") or ident
    control = _ai_batch_control(batch_job_id)
    control["pause"] = True
    job_id = _s(state.get("job_id") or ident)
    job = jobs.get(job_id) if job_id else None
    if job and job.status == "running":
        try:
            job.kill()
        except Exception:
            pass
    for fid, folder in (state.get("folder_states") or {}).items():
        if folder.get("status") in _AI_BATCH_UNFINISHED_FOLDER_STATUSES:
            _ai_batch_mark_folder(state, fid, status="skipped", current_step="canceled by user", failure_reason="batch canceled")
    state["status"] = "canceled"
    state["current_step"] = "canceled by user"
    state["completed_at"] = time.time()
    state["last_error"] = ""
    _ai_batch_commit(state, getattr(job, "update_state", None) if job else None)
    return jsonify({"ok": True, "batch_job_id": batch_job_id, "state": _ai_batch_public_state(state)})


@app.get("/api/ai-batch-import/status")
def ai_batch_import_status():
    ident = _s(request.args.get("batch_job_id") or request.args.get("job_id")).strip()
    state = _ai_batch_find_state(ident) if ident else _ai_batch_latest_state()
    if not state and not ident:
        # Nothing asked for and no batch ever ran: a normal empty state,
        # not an error (Q1-D13: a 404 here logged on every Workbench load).
        return jsonify({"ok": True, "state": None})
    if not state:
        # Distinguish "the worker job is still known but its durable state is
        # gone" from "there is no trace of this batch at all" so the frontend
        # can stop showing a false Running state instead of freezing on it.
        job = jobs.get(ident) if ident else None
        if job is not None:
            return jsonify({
                "ok": False,
                "error": "Batch state incomplete. Recovery available.",
                "recoverable": False,
                "reason": "child_missing",
            }), 404
        return jsonify({
            "ok": False,
            "error": "Batch job no longer exists.",
            "recoverable": False,
            "reason": "not_found",
        }), 404
    state = _ai_batch_reconcile_state(state)
    return jsonify({"ok": True, "state": _ai_batch_public_state(state)})


@app.post("/api/ai-batch-import/recover")
def ai_batch_import_recover():
    payload = request.get_json(silent=True) or {}
    ident = _s(payload.get("batch_job_id") or payload.get("job_id")).strip()
    retry_failed = bool(payload.get("retry_failed"))
    state = _ai_batch_find_state(ident) if ident else _ai_batch_latest_state()
    if not state:
        return jsonify({"ok": False, "error": "No recoverable AI batch found"}), 404
    state = _ai_batch_reconcile_state(state)
    source_path = _s(state.get("source_path") or payload.get("path") or str(DOWNLOADS_ROOT)).strip()
    batch_job_id = state.get("batch_job_id") or ident
    # Route-level optimization, not the correctness guarantee: this early
    # return avoids the retryable/terminal-status checks and a redundant
    # _start_ai_batch_job call when a worker is already known (via the
    # process-local active-worker registry -- see _ai_batch_active_workers)
    # to be running for this batch_job_id. The actual duplicate-start
    # protection lives in _start_ai_batch_job's own _ai_batch_reserve_worker
    # call below, so it holds even if this check is ever skipped, stale, or
    # bypassed by a future caller.
    #
    # worker_alive alone is not enough to claim reconnected=True: it is
    # True for a startup-reserved-but-unpromoted entry too (see
    # _ai_batch_reconcile_state), which has no real job_id yet. Require an
    # actually-promoted job_id; an unpromoted-but-registered batch defers to
    # _ai_batch_reconnect_response's own truthful, bounded-poll response
    # instead of reporting success with batch_job_id standing in for a
    # job_id that doesn't exist.
    active_job_id = _ai_batch_active_worker_job_id(batch_job_id)
    if active_job_id:
        return jsonify({"ok": True, "job_id": active_job_id, "batch_job_id": batch_job_id, "state": _ai_batch_public_state(state), "reconnected": True})
    if _ai_batch_worker_registered(batch_job_id):
        return _ai_batch_reconnect_response(batch_job_id)
    retryable = int(state.get("folders_retryable") or 0)
    if retry_failed and retryable <= 0:
        return jsonify({"ok": True, "job_id": state.get("job_id") or batch_job_id, "batch_job_id": batch_job_id, "state": _ai_batch_public_state(state), "reconnected": True})
    if state.get("status") in _AI_BATCH_TERMINAL_STATUSES and not retry_failed:
        return jsonify({"ok": True, "job_id": state.get("job_id") or batch_job_id, "batch_job_id": batch_job_id, "state": _ai_batch_public_state(state), "reconnected": True})
    # The batch keeps its own source: a qBittorrent batch never re-walks the folder.
    return _start_ai_batch_job(source_path, recover_batch_job_id=batch_job_id, retry_failed=retry_failed,
                               source=_s(state.get("source_mode") or "local"))


_AI_BATCH_SOURCES = ("local", "qbittorrent")


@app.post("/api/ai-batch-import")
def start_ai_batch_import():
    """Start or reconnect the durable AI batch import worker."""
    payload = request.get_json(silent=True) or {}
    recover_batch_job_id = _s(payload.get("recover_batch_job_id") or payload.get("batch_job_id")).strip()
    source = _s(payload.get("source") or "local").strip().lower()
    if source not in _AI_BATCH_SOURCES:
        return jsonify({"ok": False, "code": "invalid_source",
                        "error": "source must be 'local' or 'qbittorrent'"}), 400
    if recover_batch_job_id:
        state = _ai_batch_find_state(recover_batch_job_id)
        if not state:
            return jsonify({"ok": False, "error": "AI batch state not found"}), 404
        source = _s(state.get("source_mode") or "local")  # a stored batch keeps its source
        # Stored job state is untrusted at execution time (it can be old,
        # or a recover/retry call can race a state file edited between
        # requests) -- revalidate exactly like a fresh caller-supplied path,
        # not "already validated when queued".
        scan_path = _s(state.get("source_path") or payload.get("path") or str(DOWNLOADS_ROOT)).strip()
    elif source == "qbittorrent":
        # qBittorrent decides what is imported; the path only labels the batch.
        scan_path = str(DOWNLOADS_ROOT)
    else:
        scan_path = _s(payload.get("path") or str(DOWNLOADS_ROOT)).strip()

    if source == "qbittorrent" and not _acquisition_service.QBIT_URL:
        return jsonify({"ok": False, "code": "source_verification_required",
                        "error": "qBittorrent is not configured. Set QBITTORRENT_URL (and its username "
                                 "and password) to import from qBittorrent."}), 400
    if not scan_path:
        return jsonify({"ok": False, "error": "Import source path is required"}), 400
    # Deterministic import (#288): no AI key needed. The scan root may be a
    # download root itself (F3); _start_ai_batch_job re-checks it.
    trusted_scan_path, scan_path_error = _resolve_import_scan_root(scan_path)
    if scan_path_error or trusted_scan_path is None:
        return jsonify({"ok": False, "error": scan_path_error or f"Path not found: {scan_path}"}), 400
    scan_path = str(trusted_scan_path)

    if not recover_batch_job_id:
        latest = _ai_batch_latest_state()
        if (latest and _s(latest.get("source_path")) == scan_path
                and _s(latest.get("source_mode") or "local") == source):
            latest = _ai_batch_reconcile_state(latest)
            status = _s(latest.get("status"))
            if status not in _AI_BATCH_TERMINAL_STATUSES:
                _ai_batch_commit(latest, None, heartbeat=False)
                return jsonify({
                    "ok": True,
                    "job_id": latest.get("job_id") or latest.get("batch_job_id"),
                    "batch_job_id": latest.get("batch_job_id"),
                    "state": _ai_batch_public_state(latest),
                    "reconnected": True,
                })

    return _start_ai_batch_job(scan_path, recover_batch_job_id=recover_batch_job_id, source=source)


IMPORT_NOT_MATCHED_STATUS = "not matched; left in place for review"


@app.post("/api/import")
def start_import():
    payload  = request.get_json(silent=True) or {}
    path_raw = payload.get("path", str(DOWNLOADS_ROOT))
    validated_path, path_error = _resolve_import_source_path(path_raw)
    if path_error:
        return jsonify({"ok": False, "error": path_error}), 400
    path     = str(validated_path)
    # Beets quiet_fallback is always skip: an album Beets cannot match to a
    # MusicBrainz release is left in place and listed in the Review Queue.
    # "asis" (import with existing tags, no Release Group) is accepted for
    # compatibility but never imports unverified identity (QA D3).
    fallback = _s(payload.get("fallback") or "skip").strip().lower()
    if fallback not in ("asis", "skip"):
        return jsonify({"ok": False, "error": "fallback must be 'asis' or 'skip'"}), 400
    asis_refused, fallback = fallback == "asis", "skip"
    write    = payload.get("write", True)
    move     = payload.get("move", False)
    noincremental = payload.get("reimport", False)   # "reimport" key kept for JS compat
    raw_search_id = _s(payload.get("search_id")).strip()
    search_id     = _extract_mb_uuid(raw_search_id)   # Beets --search-id (a Release ID)
    if raw_search_id and not search_id:
        return jsonify({"ok": False, "error": "search_id must be a MusicBrainz Release ID or URL"}), 400
    if payload.get("singletons") is True:
        # beet import -s: one audited, reversible singleton import per file
        # (backend/singleton_import_service). search_id is then a Recording ID
        # for one file, and naming it is the explicit human confirmation.
        # Singletons are read from the downloads root only (never the library).
        real = os.path.realpath(path)
        roots = [os.path.realpath(str(r)) for r in DOWNLOADS_ALLOWED_ROOTS]
        if not any(real.startswith(r + os.sep) for r in roots):
            return jsonify({"ok": False, "error": "Singleton import reads from inside the downloads folder."}), 400

        def _do_singletons(log, cancel_event=None):
            from backend.singleton_import_service import run_singleton_import
            return run_singleton_import(real, log, cancel_event, mb_trackid=search_id or "",
                                        human_confirmed=bool(search_id))

        job = jobs.start_python(
            job_contract.guarded(_do_singletons, workflow="singleton-import-" + job_contract.slug(path)),
            label=f"Import singletons: {Path(path).name or path}",
            metadata={"type": "singleton-import", "mutating": True, "transaction_operation": "Import",
                      "dedupe_key": f"import-source:{path}"})
        return jsonify({"ok": True, "job_id": job.job_id, "singletons": True})
    # A quality-upgrade row at, inside or above the path: Beets would import
    # the upgrade's files too.
    if _pending_review_is_quality_upgrade(path):
        return jsonify(dict(QUALITY_UPGRADE_INFORMATIONAL)), 409
    # Auto-create directory so import always starts
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    if not Path(path).exists():
        return jsonify({"ok": False, "error": f"Path not found: {path}"})
    preserve_torrent_source = _preserve_torrent_source_path(path)
    if preserve_torrent_source and move:
        return jsonify({
            "ok": False,
            "error": (
                "Refusing move import from torrent source. "
                "Use copy import or set ALLOW_TORRENT_SOURCE_MOVE=1 only if you "
                "intend to remove qBittorrent source files."
            ),
        }), 400
    label = f"Import: {Path(path).name or path}"
    if search_id:
        label += f" [{search_id[:8]}…]"

    def _do(log, cancel_event=None):
        _validate_import_source_audio(path, log, reject_downloads=True,
                                      preserve_source=preserve_torrent_source)
        if asis_refused:
            log.append("[import] Import as-is is not allowed: albums without a verified MusicBrainz "
                       "identity are left in place for the Review Queue.")
        # Beets' own importer (beet import -q): a preserved torrent source is
        # always copied; anything else is copied unless move was requested.
        beets_options = {"quiet_fallback": fallback, "copy": preserve_torrent_source or not move,
                         "move": bool(move) and not preserve_torrent_source, "write": write}
        if search_id:
            beets_options["search_id"] = search_id
        log.append(f"[import] Beets import ({'move' if beets_options['move'] else 'copy'}, "
                   f"quiet fallback {fallback}{', search id ' + search_id if search_id else ''})")
        res = composite_workflows.reimport_source(path, beets_options=beets_options, timeout=300.0)
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "Beets import failed.")
        # History (F9). An older plugin does not report the album IDs; those
        # imports stay out of History.
        for album_id in res.get("imported_album_ids") or []:
            _record_recent_import_for_album(album_id, log)
        _invalidate_lib_cache()
        not_matched = [{"path": r["path"], "status": IMPORT_NOT_MATCHED_STATUS, "reason": r["reason"]}
                       for r in res.get("skipped")
                       or [{"path": p, "reason": "not_matched"} for p in res.get("not_matched") or []]]
        for row in not_matched:
            log.append(f"[import] {row['path']}: {IMPORT_NOT_MATCHED_STATUS} ({row['reason']})")
        if not res.get("not_matched_known", True):
            log.append("[import] Beets did not report which folders it skipped; "
                       f"check {path} for folders left in place.")
        else:
            # The Review Queue's Skipped source lists these (one row per folder).
            try:
                _record_import_skips(path, not_matched)
            except RuntimeError as ex:
                log.append(f"[import] WARN {ex} They are not in the Review Queue; see the list above.")
        return {"albums_imported": res.get("albums_imported"), "quiet_fallback": fallback, "asis_refused": asis_refused,
                "not_matched": not_matched, "not_matched_known": res.get("not_matched_known", True)}

    # D2: one import per source folder at a time. albums_imported is the
    # library album-count delta, so a second concurrent import of the same
    # folder would count the first one's albums as its own.
    job = jobs.start_python(_do, label=label, metadata={"dedupe_key": f"import-source:{path}"})
    return jsonify({"ok": True, "job_id": job.job_id})


@app.post("/api/import/preflight")
def import_preflight():
    payload = request.get_json(silent=True) or {}
    path_raw = (payload.get("path") or str(DOWNLOADS_ROOT)).strip()
    scan_path, path_error = _resolve_import_source_path(path_raw)
    if path_error:
        return jsonify({"ok": False, "error": path_error}), 400
    if not scan_path.exists() or not scan_path.is_dir():
        return jsonify({"ok": False, "error": f"Path not found: {scan_path}"})

    root_res = scan_path
    total_audio = 0
    unsupported = 0
    empty_dirs = 0

    # S4 / N2: both walks below are bounded. Past a cap the preview refuses
    # (incomplete) instead of reporting a guess.
    count_budget = WalkBudget()

    def too_large(covered: int) -> str:
        # #894 QA F1: say plainly what the preview covered, and what to do.
        return (f"The preview stopped after {covered:,} files and folders (the limit is "
                f"{count_budget.entries:,} entries and {int(count_budget.seconds)} seconds, "
                "IMPORT_SCAN_MAX_ENTRIES / IMPORT_SCAN_MAX_SECONDS), so it did not see the whole folder "
                "and nothing was counted. Preview a smaller folder inside it, or raise the limit.")
    # Containment again, in a form static analysis recognises, right before
    # the walks (_resolve_import_source_path already checked it).
    scan_dir = _contained_real_dir(scan_path)
    if scan_dir is None:
        return jsonify({"ok": False, "error": "This folder is not inside an approved import folder."}), 400
    # Informational counts only; the folder rows come from the import units
    # below. Hidden entries are skipped, as discovery and Beets skip them (F4).
    try:
        for dirpath, dirnames, filenames in count_budget.walk(scan_dir):
            dirnames[:] = [d for d in dirnames if not is_hidden_entry(d)]
            visible = [f for f in filenames if f and not is_hidden_entry(f)]
            total_audio += sum(1 for f in visible if Path(f).suffix.lower() in AUDIO_EXT)
            unsupported += sum(1 for f in visible if Path(f).suffix.lower() not in AUDIO_EXT)
            if not visible and not dirnames:
                empty_dirs += 1
    except Exception as ex:
        _app_logger.warning("Could not scan path: %s", type(ex).__name__)
        return jsonify({"ok": False, "error": "Could not scan path."})
    if count_budget.incomplete:
        return jsonify({"ok": False, "incomplete": True, "path": str(scan_path),
                        "covered_entries": count_budget.seen, "error": too_large(count_budget.seen)})

    # Q1b-D06 / INVARIANT D (N1): one row per import unit, from the batch's
    # own walk and classification (ai_service._ai_batch_walk_units, over the
    # path validated above), so the preview and Import All always agree on
    # what is a folder and how many files it has.
    # A unit with a layout conflict (several editions or media, or an
    # ambiguous layout) is one Review decision, never several "new folders".
    # N-f: a grouping failure is an error, never "ok" with no folders.
    unit_budget = WalkBudget()
    unreadable: List[str] = []
    try:
        units = _ai_batch_walk_units(scan_dir, unreadable=unreadable, budget=unit_budget)
    except ScanRootUnreadable as ex:  # #894 F4/F6: never "ok" with 0 folders
        return jsonify({"ok": False, "incomplete": True, "path": str(scan_path),
                        "covered_entries": ex.covered,
                        "error": too_large(ex.covered) if ex.too_large else
                        "This folder could not be read completely, or it changed while it was previewed, "
                        "so nothing was counted. Check that it can be read, then preview it again."})
    except Exception as ex:
        _app_logger.warning("Could not group import folders: %s", type(ex).__name__)
        return jsonify({"ok": False, "path": str(scan_path),
                        "error": "Could not work out the album folders here. Check that the folder "
                                 "can be read, then preview it again."})
    # N-e: the batch's per-folder skip (recovery carriers) applies here too.
    units = [u for u in units if not _ai_batch_unit_refusal(u["path"], validated=u.get("validated", False))]
    folder_rows: List[Dict[str, Any]] = []
    for unit in units:
        layout = unit["layout"]
        row = {"path": unit["path"], "name": Path(unit["path"]).name,
               "audio_files": int(layout["root_audio_files"]) + sum(int(x["audio_files"]) for x in layout["parts"])}
        if layout.get("conflict"):
            row.update({"edition_group": unit["path"], "conflict": layout["conflict"],
                        "reason": layout["reason"], "parts": layout["parts"][:50],
                        "parts_total": len(layout["parts"]),
                        "root_audio_files": layout["root_audio_files"]})
        folder_rows.append(row)
    unit_audio = sum(r["audio_files"] for r in folder_rows)

    tracked_dirs: set = set()
    try:
        paths = composite_workflows.list_distinct_item_paths()
        root_s = str(root_res)
        # Only the resolved folder is used, so each folder is resolved once
        # (resolving all 19,200 file paths took about 25 s). A file that is
        # itself a symlink is still resolved on its own.
        resolved_dirs: Dict[str, Path] = {}
        for raw_path in paths:
            p = _s(raw_path)
            if p and not p.startswith("/"):
                p = str(MUSIC_ROOT / p)
            try:
                raw = Path(p)
                if raw.is_symlink():
                    item_dir = raw.resolve(strict=False).parent
                else:
                    key = str(raw.parent)
                    item_dir = resolved_dirs.get(key)
                    if item_dir is None:
                        item_dir = resolved_dirs[key] = raw.parent.resolve(strict=False)
            except Exception:
                continue
            try:
                item_dir.relative_to(root_res)
            except Exception:
                continue
            cur = item_dir
            while True:
                tracked_dirs.add(str(cur))
                if str(cur) == root_s or cur == cur.parent:
                    break
                cur = cur.parent
    except Exception:
        tracked_dirs = set()

    already = 0
    for row in folder_rows:
        if str(Path(row["path"]).resolve(strict=False)) in tracked_dirs:
            row["already_in_library"] = True
            already += 1
        else:
            row["already_in_library"] = False

    pending = 0
    try:
        for item in _load_pending_reviews():
            p = Path(item.get("path") or "").resolve(strict=False)
            try:
                p.relative_to(root_res)
                pending += 1
            except Exception:
                pass
    except Exception:
        pass

    artist_groups = []
    try:
        artist_groups = _scan_artist_folder_groups(str(scan_path))
    except Exception:
        artist_groups = []

    edition_groups = [{k: r[k] for k in ("path", "name", "conflict", "reason", "root_audio_files", "parts")}
                      for r in folder_rows if r.get("conflict")][:100]
    edition_review_folders = sum(1 for r in folder_rows if r.get("conflict") and not r.get("already_in_library"))

    folder_rows = sorted(
        folder_rows,
        key=lambda r: (not r.get("already_in_library", False), r["path"].casefold())
    )
    return jsonify({
        "ok": True,
        "path": str(scan_path),
        "audio_files": unit_audio,
        "audio_folders": len(folder_rows),
        # Audio the import leaves where it is: loose in an approved root or in
        # a folder holding one (INVARIANT D boundaries).
        "audio_files_left_in_place": max(0, total_audio - unit_audio),
        "already_in_library_folders": already,
        "pending_review": pending,
        "unsupported_files": unsupported,
        "empty_dirs": empty_dirs,
        "artist_folder_groups": len(artist_groups),
        # Q1b-D06 / N1: import units Import All sends to Review as one decision
        # each (counted in audio_folders, not importable as is).
        "edition_groups": edition_groups,
        "edition_review_folders": edition_review_folders,
        "folders": folder_rows[:100],
    })


def _ai_batch_reconnect_response(batch_job_id: str):
    """Build a response for a caller that lost the race to
    _ai_batch_reserve_worker. The winner may not have been promoted to a
    real job_id yet (a brief window between winning the reservation and
    _ai_batch_persist_job_association/_ai_batch_promote_worker). Poll the
    active-worker registry -- not stale batch JSON -- briefly, so a losing
    caller's response carries the real job_id whenever this call directly
    observes a promoted registry entry.

    Successful reconnection requires directly observing a promoted, live
    registry entry for this batch during the bounded poll below.
    Persisted state["job_id"], JobStore job existence, or a JobStore
    status of "success" do NOT prove a given JobStore job is *this*
    startup attempt: any of those could be a stale association left by an
    older successful run of the same batch_job_id, or a job that belongs
    to a different batch entirely if state ever got crossed. Proving
    current-attempt identity would need a durable per-start token --
    a larger persistence/CAS change tracked as future debt (see
    ARCH-010), not implemented here. So this function never infers success
    from anything persisted; it only trusts what it directly observes in
    the live registry.

    Three distinct outcomes:
      - job_id observed within the bound: ok=True, reconnected=True.
      - still startup-reserved (unpromoted) when the bound expires: a
        truthful, retryable "still starting" response.
      - the registry entry disappeared before this call ever observed a
        promoted job_id: this attempt's outcome cannot be proven from
        here, so a truthful, retryable "unconfirmed" response -- the
        caller should refresh normal batch status to resolve it, rather
        than being told either a false success or a false failure."""
    job_id = ""
    startup_disappeared = False
    deadline = time.time() + 2.0
    while time.time() < deadline:
        job_id = _ai_batch_active_worker_job_id(batch_job_id)
        if job_id:
            break
        if not _ai_batch_worker_registered(batch_job_id):
            startup_disappeared = True
            break
        time.sleep(0.02)

    if job_id:
        existing = _ai_batch_find_state(batch_job_id)
        if existing:
            existing = _ai_batch_reconcile_state(existing)
        return jsonify({
            "ok": True,
            "job_id": job_id,
            "batch_job_id": batch_job_id,
            "state": _ai_batch_public_state(existing) if existing else {},
            "reconnected": True,
        })
    if startup_disappeared:
        startup_message = (
            "The startup reservation ended before an active worker could be confirmed. "
            "Refresh batch status and retry if needed."
        )
        return jsonify({
            "ok": False,
            "reconnected": False,
            "retryable": True,
            "startup_unconfirmed": True,
            "batch_job_id": batch_job_id,
            "message": startup_message,
            "error": startup_message,
        }), 409
    return jsonify({
        "ok": False,
        "reconnected": False,
        "retryable": True,
        "startup_in_progress": True,
        "batch_job_id": batch_job_id,
        "error": "AI batch worker is still starting; retry shortly.",
    }), 409


def _start_ai_batch_job(scan_path: str, recover_batch_job_id: str = "", *, retry_failed: bool = False,
                        source: str = "local"):
    # Authoritative gate, not merely a route-level convenience: scan_path
    # reaches _ai_batch_find_audio_dirs(), which queues every folder the
    # engine discovers for AI-driven import review. Both callers of this
    # function (a fresh /api/ai-batch-import request and
    # /api/ai-batch-import/recover, which can source scan_path from a
    # stored job-state file rather than the current request) must go
    # through this check -- stored state is untrusted at execution time
    # just like a fresh request body. The scan itself checks existence.
    trusted_scan_path, scan_path_error = _resolve_import_scan_root(scan_path)
    if scan_path_error or trusted_scan_path is None:
        return jsonify({"ok": False, "error": scan_path_error or f"Path not found: {scan_path}"}), 400
    scan_path = str(trusted_scan_path)

    batch_job_id = recover_batch_job_id or uuid.uuid4().hex

    # Atomic check-then-start protection: _ai_batch_reserve_worker is the
    # sole arbiter of "is a worker already starting/running for this batch,"
    # independent of any (possibly stale) state-file read, and remains
    # authoritative for the worker's entire lifetime (see
    # _ai_batch_active_workers' docstring). Two threads calling this
    # function concurrently for the same batch_job_id -- e.g. a
    # double-clicked retry, a retried frontend request, or a second recover
    # arriving after this call already returned but before the worker it
    # started has reconciled/committed anything -- must result in exactly
    # one jobs.start_python() call; every loser reconnects instead.
    if not _ai_batch_reserve_worker(batch_job_id):
        return _ai_batch_reconnect_response(batch_job_id)
    # Every qBittorrent batch stages a unit into the same per-unit stage and
    # cleans it, so a second one (a resumed older batch, or a new one) must
    # not run alongside the first.
    # ponytail: in-process slot (the app runs one process); add a durable
    # job_contract key if batch workers ever run in several processes.
    busy = _ai_batch_claim_qbit_slot(batch_job_id) if source == "qbittorrent" else ""
    if busy:
        _ai_batch_release_worker(batch_job_id, None)
        return jsonify({"ok": False, "error_code": "qbittorrent_batch_active", "code": "qbittorrent_batch_active",
                        "active_batch_job_id": busy,
                        "error": "Another qBittorrent import batch is running. Wait for it to finish or "
                                 "pause it, then try again."}), 409

    # Explicit startup handoff state, owned by this one _start_ai_batch_job
    # invocation and closed over by its worker thread below. Two separate
    # events rather than a single flag: handoff_ready alone can't
    # distinguish "the wait timed out" from "the wait was signaled because
    # startup succeeded" from "the wait was signaled because startup was
    # explicitly aborted" -- the worker must tell all three apart before it
    # is ever allowed to call _run_ai_batch_import. job_id_holder carries
    # the allocated job_id (set once, immediately after jobs.start_python()
    # returns) -- its mere presence is NOT proof that startup succeeded
    # (startup can still fail after this point); the worker separately
    # re-checks the registry itself (_ai_batch_active_worker_job_id) as the
    # actual proof that this job_id was durably promoted.
    job_id_holder: Dict[str, str] = {}
    handoff_ready = threading.Event()
    startup_aborted = threading.Event()
    # Optional QBITTORRENT_IMPORT_CATEGORY/_TAG: read once, sent to
    # qBittorrent and recorded in the batch's source report.
    qbit_filter = _acquisition_service.qbit_import_filter() if source == "qbittorrent" else None

    def _do(log, cancel_event=None, update_state=None):
        signaled = handoff_ready.wait(timeout=10)
        owned_job_id = job_id_holder.get("job_id", "")
        try:
            _ai_batch_validate_worker_handoff(
                batch_job_id, owned_job_id,
                signaled=signaled, aborted=startup_aborted.is_set(),
            )
            # After the in-process reservation: one worker per batch across
            # processes and restarts too.
            with job_contract.held("ai-batch-" + job_contract.slug(batch_job_id), log=log,
                                   cancel_event=cancel_event, update_state=update_state):
                return _run_ai_batch_import(
                    batch_job_id, scan_path, log, cancel_event, update_state,
                    recover=bool(recover_batch_job_id), retry_failed=retry_failed, job_id=owned_job_id,
                    source=source, qbit_inventory=lambda ce: _acquisition_service.qbit_import_inventory(ce, qbit_filter),
                    qbit_filter=qbit_filter, stage_cleanup=_delete_staged_import_folder,
                )
        finally:
            # Ownership-safe regardless of which startup outcome applies:
            # releases whichever token (the promoted job_id, or the
            # unpromoted None reservation) this worker actually holds. See
            # _ai_batch_release_worker_any.
            _ai_batch_release_worker_any(batch_job_id, owned_job_id)

    worker_spawned = False
    startup_committed = False
    try:
        with _ai_batch_control_lock:
            _ai_batch_controls[batch_job_id] = {"pause": False, "skip_current": False, "skip_folder_ids": set()}
        if not recover_batch_job_id:
            state = _ai_batch_initial_state(batch_job_id, scan_path)
            state["source_mode"] = source
            _ai_batch_commit(state, None)

        # jobs.start_python() spawns its worker thread before returning, and
        # the JobStore job_id doesn't exist until that call returns — so the
        # worker waits here rather than racing the main thread for it. The
        # worker must not be unblocked (and allowed to write batch state)
        # until the job_id association below is durably persisted and the
        # registry has been promoted to the real job_id, or an immediate
        # status poll (by job_id) could miss the batch entirely, and a
        # concurrent reconnecting caller could observe a reservation with no
        # job_id for longer than necessary.
        job = jobs.start_python(
            _do,
            label=("Import: qBittorrent" if source == "qbittorrent" else f"Import: {Path(scan_path).name or scan_path}")
            + (" retry" if retry_failed else ""),
            metadata={"type": "ai-batch-import", "workflow": "import-batch",
                      "batch_job_id": batch_job_id, "source_path": scan_path, "source": source},
        )
        # From this point on, a worker thread exists and is blocked waiting
        # for handoff_ready. Cleanup responsibility transfers to it
        # immediately: any failure below must abort+signal so the worker
        # exits right away, instead of this function popping the registry
        # itself and leaving the worker to block for up to 10s and then run
        # unregistered, unvalidated batch work (see _AiBatchStartupAbortedError).
        worker_spawned = True
        job_id_holder["job_id"] = job.job_id
        if recover_batch_job_id:
            # Targeted job_id association only -- not a full _ai_batch_commit.
            # The worker thread (still blocked below) owns the reconcile ->
            # commit cycle inside _run_ai_batch_import; a second independent
            # commit here would race it with a stale pre-reconciliation
            # snapshot (see _ai_batch_persist_job_association's docstring).
            _ai_batch_persist_job_association(batch_job_id, job.job_id)
            state = _ai_batch_load_state(batch_job_id) or _ai_batch_initial_state(batch_job_id, scan_path)
        else:
            state = _ai_batch_load_state(batch_job_id) or _ai_batch_initial_state(batch_job_id, scan_path)
            state["job_id"] = job.job_id
            state["status"] = "running"
            _ai_batch_commit(state, job.update_state)
        if not _ai_batch_promote_worker(batch_job_id, job.job_id):
            # Should not happen in normal operation (we are the sole owner
            # of our own reservation); treat as a startup failure so the
            # except block below aborts the already-spawned worker cleanly.
            raise RuntimeError(f"failed to promote AI batch worker registration for {batch_job_id}")
        # The worker must not be unblocked before the registry reflects its
        # real job_id, so a concurrent reconnect never observes a
        # startup-reserved-but-unpromoted entry for longer than necessary.
        #
        # Build the complete response *before* signaling handoff_ready:
        # once the worker is authorized it may immediately start real batch
        # work concurrently with the rest of this function, so nothing
        # failure-prone (state serialization, jsonify, etc.) may remain
        # after that point -- otherwise a failure here would report a
        # startup failure to the caller while the worker keeps running.
        response = jsonify({"ok": True, "job_id": job.job_id, "batch_job_id": batch_job_id, "state": _ai_batch_public_state(state)})
        # Once startup_committed is True the handoff is irrevocable: the
        # worker is authorized, the caller will receive success, and the
        # except block below must not abort a worker that may already be
        # running.
        startup_committed = True
        handoff_ready.set()
        return response
    except Exception:
        if not worker_spawned:
            # No worker thread was ever created (jobs.start_python() itself
            # raised, or something before it did) -- nothing to hand off
            # to, so this function retains sole ownership of releasing the
            # still-unpromoted reservation.
            _ai_batch_release_worker(batch_job_id, expected=None)
        elif not startup_committed:
            # A worker thread already exists and startup has not yet been
            # committed: abort it immediately rather than leaving it to
            # block on handoff_ready for up to 10s and then proceed
            # regardless. The worker's own finally releases whichever token
            # applies (see _do above) -- this function must not also pop
            # the registry here, or a third request could reserve and
            # start a second worker before the aborted one actually exits
            # and releases.
            startup_aborted.set()
            handoff_ready.set()
        # else: startup_committed is True -- the handoff is irrevocable, the
        # worker is authorized and may already be running; do not abort it.
        raise
