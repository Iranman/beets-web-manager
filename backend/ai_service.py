"""AI-assisted identification: evidence, batch queue and decisions (ARCH-001).
"""

from __future__ import annotations
from backend.json_state import atomic_write_json

import backend.provider_boundary as provider_boundary
import functools, hashlib, json, os, re, shutil, stat, threading, time, unicodedata, uuid
import urllib.error
from backend.matching import similarity as _canonical_similarity
from backend.matching.duplicate_identity import duplicate_is_already_in_library
from backend.matching.quality_upgrade import quality_upgrade
from backend.matching import (
    DETERMINISTIC_SLOT_ARTIST_TEXT_FLOOR as _SLOT_ARTIST_TEXT_FLOOR,
    candidate_is_unrelated as _candidate_is_unrelated,
)
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from backend.app_runtime import _app_logger, AUDIO_EXT, MUSIC_ROOT, WEB_MANAGER_DATA_DIR, _AI_CONF_ORDER, _AI_REPAIR_MIN_CONF, _AI_USE_CASE_THRESHOLDS, _env_int, _s
from backend.library_service import _app_managed_download_path, _in_app_private_root, _apply_artist_folder_groups, _build_folder_evidence, _preserve_torrent_source_path, _scan_artist_folder_groups
from backend.pending_review_store import PendingReviewLoadError, _add_to_pending, _remove_pending_review_for_path
from backend.pending_review_store import QUALITY_UPGRADE_INFORMATIONAL, _pending_review_is_quality_upgrade
from backend.playlist_service import _music_format_preferences
from backend.ai_batch_state_service import _AI_BATCH_FAILED_FOLDER_STATUSES, _AI_BATCH_IMPORTED_FOLDER_STATUSES, _AI_BATCH_MAX_AI_WORKERS, _AI_BATCH_POLICY_WARNING_STATUSES, _AI_BATCH_QUEUED_FOLDER_STATUSES, _AI_BATCH_REPLACEMENT_FOLDER_STATUSES, _AI_BATCH_RETRYABLE_FOLDER_STATUSES, _AI_BATCH_REVIEW_FOLDER_STATUSES, _AI_BATCH_SKIPPED_FOLDER_STATUSES, _AI_BATCH_SOURCE_MISSING_FOLDER_STATUSES, _AI_BATCH_TERMINAL_STATUSES, _AI_BATCH_UNFINISHED_FOLDER_STATUSES, _MUSIC_FORMAT_POLICY_HANDLED_MESSAGE, _ai_batch_active_workers, _ai_batch_commit, _ai_batch_effective_folder_status, _ai_batch_mark_folder, _ai_batch_public_state, _ai_batch_recalculate_batch_state, _ai_batch_state_lock, _ai_batch_terminal_summary, _ai_batch_worker_lock, _ai_batch_worker_registered, _ai_batch_write_state, _get_ai_batch_store, _is_music_format_policy_handled_error, _music_format_policy_review_note
from backend.import_reconciliation_service import _ai_batch_reconcile_state
from backend.app_runtime import _MB_UUID_RE, _extract_mb_uuid, _path_is_under, _redact_security_text, DOWNLOADS_ALLOWED_ROOTS, TORRENT_SOURCE_ROOTS, validated_downloads_root
from backend.slskd import APP_DOWNLOAD_MARKER, RECOVERY_ORIGINAL_NAMES_SIDECAR, app_download_marker_valid, stage_selected_audio_files as _stage_selected_audio_files_impl
from backend.audio_preferences import AudioInspectionIncomplete, mark_needs_replacement as _mark_music_format_needs_replacement, validate_audio_tree as _validate_audio_tree_preferences, handle_rejected_download as _handle_rejected_audio_download
from helpers_mb import _mb_release_search, _fetch_mb_release_candidate, acoustid_api_key
from backend.beets_adapter import lib, beets_adapter, BeetsError, BeetsUnavailableError, BeetsAuthError
from backend.import_identity import SIBLING_MEDIA_REASON, WalkBudget, verify_disc_set, _recursive_audio, audio_tree, folder_edition_layout, identify_import_folder, is_hidden_entry, sibling_media_folders, tree_layout, tree_totals
import backend.composite_workflows as composite_workflows
from backend.acoustid_service import _acoustid_lookup_cached_outcome, _acoustid_multi_file, acoustid_failure_status, _album_track_norm, _audio_identity_score, _playlist_artist_name_score
from backend.artwork_service import _fetch_artwork_after_retag
from backend.slskd_service import _normalise_wanted_tracks, _slskd_file_wanted_match_score
from backend.matching_service import _ai_api_key, _ai_model_and_endpoint, _album_preflight_folder, _best_album_track_match, _compact_preflight, _fetch_mb_release_tracklist, _folder_release_preflight, _invalidate_lib_cache, _preflight_match_ratio, _preflight_oversized_subset_complete, _preflight_identity_refused_text, _preflight_tracklist_gate_ok
from backend.app_runtime import jobs
from backend.musicbrainz_service import _artist_folder_key, _discogs_release_fallback_candidate, _mb_release_search_by_folder_tracks
from backend.serializers import _compact_mb_candidate, _import_review_cleanup_roots, _resolve_import_review_source_path, _resolve_import_scan_root, import_root_guard
from backend.pending_review_store import _import_review_folder_signature, _pending_review_has_path, _pending_review_path_key, _pending_review_path_set
from backend.plex_service import _trigger_plex_refresh

# ── ARCH-001 extracted code ──


def _ai_thresholds_for(use_case: str) -> Dict[str, Any]:
    """Return a copy of the threshold settings used for this decision type."""
    return dict(_AI_USE_CASE_THRESHOLDS.get(use_case) or _AI_USE_CASE_THRESHOLDS["fresh_import"])


def _music_format_policy_rejection_error(rejected_count: int,
                                         handled_results: Optional[List[Dict[str, Any]]] = None,
                                         prefs: Optional[Dict[str, Any]] = None) -> str:
    handled = _music_format_policy_handled_summary(rejected_count, handled_results, prefs)
    return (
        f"{_MUSIC_FORMAT_POLICY_HANDLED_MESSAGE} {handled}. "
        "Import stopped; choose another source or update Music Format Preferences before retrying."
    )


def _music_format_inspection_incomplete_error(deferred_count: int, rejected_count: int = 0,
                                              handled_results: Optional[List[Dict[str, Any]]] = None,
                                              prefs: Optional[Dict[str, Any]] = None) -> AudioInspectionIncomplete:
    """The retryable error for a batch with uninspected files. A mixed batch
    also says what happened to the rejected ones, without the policy-handled
    prefix: the folder is not terminal, the uninspected files were kept."""
    message = (f"Audio inspection did not complete for {deferred_count} file(s) (ffprobe could not finish, "
               "often because storage or the host was busy). They were kept in place; retry the import later.")
    if rejected_count:
        handled = _music_format_policy_handled_summary(rejected_count, handled_results, prefs)
        message += f" Separately, {handled} for not matching Music Format Preferences."
    return AudioInspectionIncomplete(message)


def _music_format_policy_handled_summary(rejected_count: int,
                                         handled_results: Optional[List[Dict[str, Any]]] = None,
                                         prefs: Optional[Dict[str, Any]] = None) -> str:
    results = list(handled_results or [])
    try:
        count = int(rejected_count or len(results) or 0)
    except Exception:
        count = len(results)
    handling = _s((prefs or {}).get("rejected_download_handling") or "").strip().casefold()
    action = "deleted" if handling == "delete" else "quarantined"
    kept = sum(1 for result in results if (result or {}).get("handling") == "kept")
    failed = sum(1 for result in results if (result or {}).get("handling") != "kept"
                 and ((result or {}).get("error") or not (result or {}).get("removed")))
    if kept:
        reasons = sorted({_s((r or {}).get("reason")) for r in results if (r or {}).get("handling") == "kept"} - {""})
        why = f" ({'; '.join(reasons)})" if reasons else ""
        handled = (f"{kept} rejected file(s) left in place{why}" if kept >= count and not failed else
                   f"{max(count - kept - failed, 0)}/{count} rejected file(s) were {action}; "
                   f"{kept} left in place{why}")
        if failed:
            handled += f"; {failed} need manual cleanup"
    elif count <= 0:
        handled = f"Rejected files were {action}"
    elif failed:
        handled = f"{max(count - failed, 0)}/{count} rejected file(s) were {action}; {failed} need manual cleanup"
    elif count == 1:
        handled = f"1 rejected file was {action}"
    else:
        handled = f"{count} rejected files were {action}"
    return handled


def _validate_import_source_audio(path_value: str, log: list, *, reject_downloads: bool = True,
                                  preserve_source: Optional[bool] = None) -> Dict[str, Any]:
    """``preserve_source``: the caller's folder-level torrent-source decision, so a
    rejected file is kept/moved consistently with the import mode. ``None`` lets
    ``handle_rejected_download`` apply the shared rule to each file."""
    prefs = _music_format_preferences()
    root = Path(path_value)
    try:
        root_is_library = _path_is_under(root.resolve(strict=False), MUSIC_ROOT.resolve(strict=False))
    except Exception:
        root_is_library = False
    report = _validate_audio_tree_preferences(path_value, prefs, AUDIO_EXT)
    for row in report.get("accepted") or []:
        msg = row.get("message") or "Accepted: audio matches Music Format Preferences"
        log.append(f"  [audio] {msg}")
    # Uninspected files are never moved, deleted or marked: keep them for a retry.
    deferred = list(report.get("deferred") or [])
    for row in deferred:
        log.append(f"  [audio] {row.get('message')}: {Path(row.get('path') or '').name}")
    rejected = list(report.get("rejected") or [])
    handled_results: List[Dict[str, Any]] = []
    if not rejected:
        if deferred:
            raise _music_format_inspection_incomplete_error(len(deferred))
        return report
    for row in rejected:
        msg = row.get("message") or "Rejected download: audio does not match Music Format Preferences"
        log.append(f"  [audio] {msg}: {Path(row.get('path') or '').name}")
        if reject_downloads and not root_is_library and row.get("path"):
            handled_results.append(_handle_rejected_audio_download(row["path"], prefs, log=log,
                                                                   preserve_source=preserve_source))
    if root_is_library:
        _mark_music_format_needs_replacement([
            {
                "path": row.get("path"),
                "status": "Needs replacement",
                "reason": "; ".join(row.get("reasons") or ["does not match Music Format Preferences"]),
                "audio": row.get("properties") or {},
                "queued_retry": True,
            }
            for row in rejected
        ])
        raise RuntimeError(
            "Existing library audio does not match Music Format Preferences. "
            "Current files were kept and marked Needs replacement."
        )
    if deferred:
        # Mixed batch: the uninspected files are still in the folder, so the
        # caller must keep it (no folder cleanup) and the user retries.
        raise _music_format_inspection_incomplete_error(len(deferred), len(rejected), handled_results, prefs)
    raise RuntimeError(_music_format_policy_rejection_error(len(rejected), handled_results, prefs))


def _ai_match_evidence_packet(use_case: str, *, folder_path: str = "",
                              suggestion: Optional[Dict[str, Any]] = None,
                              folder_evidence: Optional[Dict[str, Any]] = None,
                              selected_candidate: Optional[Dict[str, Any]] = None,
                              candidates: Optional[List[Dict[str, Any]]] = None,
                              preflight: Optional[Dict[str, Any]] = None,
                              wanted_tracks: Optional[List[Dict[str, Any]]] = None,
                              reason: str = "",
                              acoustid_status: str = "") -> Dict[str, Any]:
    """Compact, JSON-safe evidence for Review UI and decision history."""
    suggestion = suggestion or {}
    folder_evidence = folder_evidence or {}
    top_candidates = [_compact_mb_candidate(c) for c in (candidates or [])[:5]]
    try:
        candidate_index = int(suggestion.get("candidate_index", -1))
    except Exception:
        candidate_index = -1
    return {
        "use_case": use_case,
        "created_at": int(time.time()),
        "thresholds": _ai_thresholds_for(use_case),
        "confidence": suggestion.get("confidence", ""),
        "reason": reason or suggestion.get("reason", ""),
        "candidate_index": candidate_index,
        "mb_albumid": suggestion.get("mb_albumid", ""),
        "mb_valid": bool(suggestion.get("mb_valid")),
        "folder": {
            "path": folder_path or folder_evidence.get("folder_path", ""),
            "guessed_artist": folder_evidence.get("guessed_artist", ""),
            "guessed_album": folder_evidence.get("guessed_album", ""),
            "guessed_year": folder_evidence.get("guessed_year", ""),
            "track_count": int(folder_evidence.get("folder_track_count") or 0),
            "nested_audio_count": int(folder_evidence.get("nested_audio_count") or 0),
            "track_titles": (folder_evidence.get("track_titles") or [])[:12],
            "filenames": (folder_evidence.get("filenames") or [])[:12],
        },
        "selected_candidate": _compact_mb_candidate(selected_candidate) if selected_candidate else {},
        "top_candidates": top_candidates,
        "preflight": _compact_preflight(preflight),
        "fingerprint": {
            # QA D11: not checked (acoustid_status set) is "unavailable", never "no_result".
            "status": ("matched" if preflight and int(preflight.get("acoustid_target_hits") or 0)
                       else "unavailable" if acoustid_status else "no_result"),
            "unavailable_reason": acoustid_status,
            "acoustid_mismatch": bool((preflight or {}).get("acoustid_mismatch")),
            "target_hits": int((preflight or {}).get("acoustid_target_hits") or 0),
            "top_release": _s((preflight or {}).get("acoustid_top_release") or ""),
        },
        "wanted_tracks": _normalise_wanted_tracks(wanted_tracks)[:20],
    }


def _ai_conf_at_least(confidence: str, required: str) -> bool:
    """Return whether an AI confidence label satisfies a named threshold."""
    return _AI_CONF_ORDER.get(_s(confidence).lower(), -1) >= _AI_CONF_ORDER.get(_s(required).lower(), 99)


def _ai_auto_import_allowed(use_case: str, confidence: str,
                            preflight: Optional[Dict[str, Any]],
                            mb_valid: bool, mb_id: str) -> bool:
    """Central gate for automated import/repair decisions."""
    thresholds = _ai_thresholds_for(use_case)
    if thresholds.get("requires_mb_release", True) and (not mb_valid or not mb_id):
        return False
    if not preflight or not preflight.get("ok"):
        return False
    if _ai_conf_at_least(confidence, thresholds.get("auto_confidence", "high")):
        return True
    review_conf = thresholds.get("review_confidence")
    medium_ratio = float(thresholds.get("medium_preflight_ratio") or 0)
    if review_conf and _ai_conf_at_least(confidence, review_conf):
        return _preflight_match_ratio(preflight) >= medium_ratio
    return False
def _compact_track_ai_candidate(candidate: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    c = candidate or {}
    # Use the sanitized score_breakdown written by the matching contract
    # (build_recording_matching_decision), never the raw candidate["_match_score"]
    # -- the raw dict is untrusted and must never reach browser-visible JSON.
    score = c.get("score_breakdown") or {}
    try:
        candidate_index = int(c.get("candidate_index", -1))
    except Exception:
        candidate_index = -1
    selected_release = c.get("selected_release") or {}
    decision = c.get("decision") if isinstance(c.get("decision"), dict) else {}
    return {
        "candidate_index": candidate_index,
        "candidate_type": _s(c.get("candidate_type") or "recording"),
        "mb_trackid": _s(c.get("mb_trackid", "")),
        "mb_url": _s(c.get("mb_url") or c.get("musicbrainz_url") or ""),
        "musicbrainz_url": _s(c.get("musicbrainz_url") or c.get("mb_url") or ""),
        "title": _s(c.get("title", "")),
        "artist": _s(c.get("artist", "")),
        "recording_title": _s(c.get("recording_title") or c.get("title") or ""),
        "recording_artist": _s(c.get("recording_artist") or c.get("artist") or ""),
        "album": _s(c.get("album", "")),
        "year": _s(c.get("year", "")),
        "release_title": _s(c.get("release_title") or c.get("album") or ""),
        "release_artist": _s(c.get("release_artist") or selected_release.get("artist") or ""),
        "release_date": _s(c.get("release_date") or selected_release.get("date") or ""),
        "release_year": _s(c.get("release_year") or c.get("year") or ""),
        "country": _s(c.get("country", "")),
        "medium_format": _s(c.get("medium_format") or c.get("media_format") or ""),
        "track_number": _s(c.get("track_number") or c.get("track") or ""),
        "medium_position": c.get("medium_position"),
        "duration": _s(c.get("duration", "")),
        "source": _s(c.get("source") or score.get("source") or "mb"),
        "match_method": _s(c.get("match_method") or c.get("source") or score.get("source") or "mb"),
        "score": c.get("score") or 0,
        "match_total": round(float(score.get("total") or c.get("confidence_score") or 0), 3),
        "confidence": _s(c.get("confidence") or ""),
        "confidence_score": c.get("confidence_score"),
        "score_breakdown": score,
        "decision": c.get("decision") or {},
        "conflicts": c.get("conflicts") or decision.get("conflicts") or [],
        "warnings": c.get("warnings") or decision.get("warnings") or [],
        "review_required": bool(c.get("review_required") or decision.get("review_required")),
        "action_eligibility": decision.get("action_eligibility") or c.get("action_eligibility") or {},
        "eligibility_reason": _s(decision.get("eligibility_reason") or c.get("eligibility_reason") or ""),
        "recommended_action": _s(c.get("recommended_action") or decision.get("recommended_action") or ""),
        # Absent means enrichment failed and no decision exists: that still needs confirming.
        "requires_confirmation": bool(c.get("requires_confirmation", True)),
        "safety_result": _s(c.get("safety_result") or ""),
        "safety_key": _s(c.get("safety_key") or ""),
        "reason": _s(c.get("reason") or ""),
        "acoustid_score": c.get("acoustid_score"),
        "mb_albumid": _s(c.get("mb_albumid", "")),
        "release_id": _s(c.get("release_id") or c.get("mb_albumid", "")),
        "mb_albumids": c.get("mb_albumids", []) or [],
        "mb_releasegroupid": _s(c.get("mb_releasegroupid", "")),
        "release_group_id": _s(c.get("release_group_id") or c.get("mb_releasegroupid", "")),
        "mb_releasegroupurl": _s(c.get("mb_releasegroupurl", "")),
        "selected_release": selected_release,
        "linked_releases": (c.get("linked_releases") or [])[:12],
        "same_recording_release_count": c.get("same_recording_release_count") or len(c.get("linked_releases") or []),
        "matching_local_release_found": bool(c.get("matching_local_release_found")),
        "matching_contract": c.get("matching_contract") or {},
        "decision_version": _s(c.get("decision_version") or ""),
    }


def _track_ai_evidence_packet(iid: int, *, filename: str,
                              current: Dict[str, Any],
                              search_title: str,
                              search_artist: str,
                              suggestions: Dict[str, Any],
                              selected_candidate: Optional[Dict[str, Any]],
                              candidates: List[Dict[str, Any]],
                              acoustid_candidates: List[Dict[str, Any]],
                              discogs_candidates: List[Dict[str, Any]],
                              acoustid_status: str = "") -> Dict[str, Any]:
    mb_trackid = _s(suggestions.get("mb_trackid", "")).strip().lower()
    try:
        selected_index = int((selected_candidate or {}).get("candidate_index", -1))
    except Exception:
        selected_index = -1
    top_acoustid = acoustid_candidates[0] if acoustid_candidates else {}
    # QA D11: not checked (acoustid_status set) is "unavailable", never "no_result".
    fingerprint_status = "matched" if acoustid_candidates else "unavailable" if acoustid_status else "no_result"
    return {
        "use_case": "track_retag",
        "created_at": int(time.time()),
        "item_id": int(iid),
        "filename": filename,
        "current": dict(current),
        "search": {
            "title": search_title,
            "artist": search_artist,
        },
        "confidence": suggestions.get("confidence", ""),
        "reason": suggestions.get("reason", ""),
        "mb_trackid": mb_trackid,
        "mb_albumid": _s(suggestions.get("mb_albumid", "")).strip().lower(),
        "mb_valid": bool(suggestions.get("mb_valid")),
        "mb_candidate_valid": bool(selected_candidate),
        "candidate_index": selected_index,
        "selected_candidate": (
            _compact_track_ai_candidate(selected_candidate) if selected_candidate else {}
        ),
        "selected_recording_candidate": (
            _compact_track_ai_candidate(selected_candidate) if selected_candidate else {}
        ),
        "top_candidates": [_compact_track_ai_candidate(c) for c in candidates[:8]],
        "recording_candidates": [_compact_track_ai_candidate(c) for c in candidates[:8]],
        "missing_id_type": "Recording ID",
        "source_counts": {
            "acoustid": len(acoustid_candidates),
            "musicbrainz": max(0, len(candidates) - len(acoustid_candidates)),
            "discogs": len(discogs_candidates),
        },
        "fingerprint": {
            "status": fingerprint_status,
            "acoustid_status": "candidate" if acoustid_candidates else fingerprint_status,
            "unavailable_reason": acoustid_status,
            "score": _audio_identity_score(top_acoustid) if top_acoustid else 0.0,
            "acoustid_id": _s(top_acoustid.get("acoustid_id") or "") if top_acoustid else "",
            "mb_trackid": _s(top_acoustid.get("mb_trackid") or "") if top_acoustid else "",
            "mb_releasegroupid": _s(top_acoustid.get("mb_releasegroupid") or "") if top_acoustid else "",
        },
        "validation": {
            "returned_track_in_candidates": bool(selected_candidate) if mb_trackid else False,
            "acoustid_available": bool(acoustid_candidates),
            "fingerprint_status": fingerprint_status,
            "trusted_for_apply": bool(selected_candidate and suggestions.get("mb_trusted", True)),
        },
    }


def _ai_reply_object(content: Any) -> Dict[str, Any]:
    """The keys the album/folder prompt asks for, validated; anything else in the
    reply is dropped, so scores and identity can only come from evidence. A reply
    of the wrong shape is a failed reply, like unparseable text.
    """
    reply = json.loads(content)
    if not isinstance(reply, dict):
        raise ValueError("AI reply is not a JSON object")
    clean: Dict[str, Any] = {}
    for key in ("album", "albumartist", "year", "label", "country", "confidence", "reason"):
        value = reply.get(key)
        if value is None:
            continue
        if key == "year":
            if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit() and len(value.strip()) <= 4:
                value = int(value)  # a non-strict provider's "2012"
            if type(value) is not int or not 0 <= value < 10000:
                raise ValueError("AI reply field year is not a year")
            clean[key] = value
        elif isinstance(value, str) and len(value) <= 1000:
            clean[key] = value.strip()
        else:
            raise ValueError(f"AI reply field {key} has the wrong type or size")
    if "confidence" in clean:
        clean["confidence"] = clean["confidence"].lower()
        if clean["confidence"] not in ("high", "medium", "low"):
            raise ValueError("AI reply confidence is not high, medium or low")
    if "candidate_index" in reply:
        clean["candidate_index"] = reply["candidate_index"]  # _ai_bind_selected_release validates it
    return clean


def _ai_bind_selected_release(sug: Dict[str, Any], mb_candidates: List[Dict[str, Any]]) -> tuple:
    """Resolve the suggestion's candidate_index to that candidate's Release and
    Release Group, in place; returns (selected candidate or None, release id).

    The AI only picks an index, so the identity always comes from the evidence.
    An out-of-range index selects nothing and cannot stay high confidence. The
    selected candidate's Release is surfaced as is: never swapped for a Release
    in another Release Group (a single stays a single).
    """
    if not isinstance(sug, dict):
        return None, ""
    for forged in ("mb_artistid", "requires_confirmation", "safety_result", "selected_release"):
        sug.pop(forged, None)
    raw_idx = sug.get("candidate_index", -1)
    cand_idx = raw_idx if type(raw_idx) is int else -1
    selected_candidate = None
    if 0 <= cand_idx < len(mb_candidates):
        selected_candidate = mb_candidates[cand_idx]
        mb_id = _s(selected_candidate.get("mb_albumid", "")).strip()
    else:
        mb_id = ""
        if sug.get("confidence") == "high":
            sug["confidence"] = "low"
        sug["reason"] = sug.get("reason") or "No matching candidate selected"
        cand_idx = -1
    sug["candidate_index"] = cand_idx
    sug["mb_albumid"] = mb_id
    sug["representative_mb_albumid"] = mb_id
    rg_id = _s((selected_candidate or {}).get("mb_releasegroupid", "")).strip().lower()
    rg_url = _s((selected_candidate or {}).get("mb_releasegroupurl", "")).strip()
    rg_type = _s((selected_candidate or {}).get("release_group_primary_type", "")).strip()
    if mb_id and (
        not rg_id
        or mb_id != _s((selected_candidate or {}).get("mb_albumid", "")).strip().lower()
    ):
        mb_meta = _fetch_mb_release_tracklist(mb_id, [])
        if mb_meta.get("ok"):
            rg_id = _s(mb_meta.get("release_group", "")).strip().lower()
            rg_type = _s(mb_meta.get("release_group_primary_type", "")).strip()
    sug["mb_releasegroupid"] = rg_id
    sug["mb_releasegroupurl"] = rg_url or (
        f"https://musicbrainz.org/release-group/{rg_id}" if rg_id else ""
    )
    sug["release_group_primary_type"] = rg_type
    sug["mb_valid"] = bool(_MB_UUID_RE.match(mb_id))
    if sug["mb_valid"]:
        sug["mb_url"] = f"https://musicbrainz.org/release/{mb_id}"
    if not sug.get("confidence"):
        sug["confidence"] = "medium"
    if not sug.get("reason"):
        sug["reason"] = ""
    return selected_candidate, mb_id


# Compared after _va_key(): punctuation, spaces and invisible characters removed.
_VARIOUS_ARTISTS_ALIASES = frozenset({"variousartists", "various", "va"})


def _va_key(name: str) -> str:
    # NFKD + casefold, then drop everything that isn't a letter or digit, so
    # "V.A.", "V-A", "V⁠A", "VÁ" and "Various Artists." reach the
    # alias check. NFKD (not NFKC) so combining marks decompose and get
    # stripped, matching what the fuzzy scorer's _norm() does with them.
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKD", name).casefold())


def _ai_artist_mismatch_reason(candidate: Optional[Dict[str, Any]], source_artist: str) -> str:
    """Reject a candidate whose artist doesn't match the source's own artist,
    whatever its album title (2026-07-16, Voyager/Vitalic: "same title,
    different artist"). Empty string = no rejection."""
    source_artist = _s(source_artist).strip()
    cand_artist = _s((candidate or {}).get("artist", "")).strip()
    if not source_artist or not cand_artist:
        return ""
    # "VA - Title" folders name MusicBrainz's "Various Artists" by its usual short forms.
    # Either side being a VA alias means both must be: "VAST" / "Various
    # Cruelties" must not fuzzy-match "VA" / "Various" below.
    source_va = _va_key(source_artist) in _VARIOUS_ARTISTS_ALIASES
    cand_va = _va_key(cand_artist) in _VARIOUS_ARTISTS_ALIASES
    if source_va and cand_va:
        return ""
    if not (source_va or cand_va) and _playlist_artist_name_score(source_artist, cand_artist) >= 0.45:
        return ""
    return (
        "Rejected: artist mismatch. Album title matched, but "
        f"candidate artist is {cand_artist} and source artist is {source_artist}."
    )


def _ai_artist_identity_verdict(candidate: Optional[Dict[str, Any]],
                                source_artist: str) -> Tuple[Optional[bool], str]:
    """``(identity_validated, rejection)`` from the AI artist gate. A missing
    artist on either side proves nothing (#579): ``None`` = unresolved, so
    the batch cache and Missing IDs (which need ``is True``) don't trust it."""
    reason = _ai_artist_mismatch_reason(candidate, source_artist)
    if reason:
        return False, reason
    if not (_s(source_artist).strip() and _s((candidate or {}).get("artist", "")).strip()):
        return None, ""
    return True, ""


def _classify_openai_error(exc: Exception) -> str:
    """Classify an OpenAI request failure into a short, human-readable reason.

    AI is an optional enhancement everywhere it's used for matching: a missing
    key, invalid key, timeout, rate limit, or any other provider failure must
    degrade gracefully to MusicBrainz/AcoustID-only matching rather than abort
    the caller. Callers use this text as the "AI unavailable: ..." suffix.
    """
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (401, 403):
            return "the AI provider rejected the API key (invalid or unauthorized)"
        if exc.code == 429:
            return "the AI provider rate-limited this request"
        if exc.code == 404:
            return "the configured AI model was not found"
        return f"the AI provider returned HTTP {exc.code}"
    if isinstance(exc, TimeoutError):
        return "the AI provider request timed out"
    if isinstance(exc, urllib.error.URLError):
        return "the AI provider is unreachable"
    _app_logger.warning("Unclassified AI provider error: %s", type(exc).__name__)
    return f"the AI provider request failed unexpectedly ({type(exc).__name__})"


def _ai_suggest_album_internal(
    album,
    log: List[str],
    *,
    existing_album_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Run AI + MusicBrainz suggestion for a library album that lacks an mb_albumid.

    Returns the same shape as the /api/albums/<id>/ai-suggest JSON response
    but as a plain dict (not a Flask response). AI is optional here: a
    missing/invalid key or any provider failure falls back to the top-ranked
    MusicBrainz/AcoustID candidate instead of returning ok=False, so light-
    confirm repair keeps working without AI configured.
    """
    api_key = _ai_api_key()
    ai_available = bool(api_key)

    aid = existing_album_id or int(getattr(album, "id", 0) or 0)
    tracks = sorted(album.items(), key=lambda t: t.track or 0)
    track_count = len(tracks)
    album_year  = str(album.year or "")
    track_list = "\n".join(
        f"{t.track or i+1}. {t.title or '(unknown)'}"
        for i, t in enumerate(tracks)
    )
    album_dir = _album_preflight_folder(album, tracks)
    track_paths: List[str] = []
    for t in tracks:
        path_text = _s(getattr(t, "path", "")).strip()
        if not path_text:
            continue
        try:
            p = Path(path_text)
            if not p.is_absolute():
                p = MUSIC_ROOT / p
            if p.exists():
                track_paths.append(str(p))
        except Exception:
            continue
    album_ev = {
        "folder_path": album_dir,
        "audio_files": track_paths,
        "folder_track_count": track_count,
        "nested_audio_count": 0,
        "guessed_artist": album.albumartist or "",
        "guessed_album": album.album or "",
        "guessed_year": album_year,
        "track_titles": [_s(getattr(t, "title", "")).strip() for t in tracks if _s(getattr(t, "title", "")).strip()],
        "track_lines": [
            f"  {t.track or i+1}. {t.title or '(unknown)'}"
            for i, t in enumerate(tracks)
        ],
        "filenames": [Path(p).name for p in track_paths[:30]],
    }
    acoustid_release_hits: Dict[str, int] = {}
    try:
        acoustid_release_hits = _acoustid_multi_file(track_paths) if track_paths else {}
    except Exception:
        acoustid_release_hits = {}
    acoustid_cands: List[Dict[str, Any]] = []
    # #297 N4 / #252 NF-2: "not checked" (no key, rejected key, outage) is
    # reported as acoustid_status, never as "no fingerprint candidates".
    acoustid_status = ""
    for path in track_paths:
        lookup = _acoustid_lookup_cached_outcome(path)
        acoustid_status = acoustid_failure_status(lookup)
        acoustid_cands = list(lookup.data or [])
        if acoustid_cands or acoustid_status:
            break

    # #252 NF-1: a MusicBrainz outage keeps the AcoustID evidence already
    # gathered and is reported, as the folder and track routes do.
    # ARCH-030 2.5: a carrier-bound recovery pins the canonical Release Group
    # (never reconstructed from folder/tag/filename text). SEED the candidate
    # pool from that RG's own releases so generic MusicBrainz title matching
    # can't replace a known target album (requirement 4). No carrier RG -> the
    # unchanged text search (genuine new-album import). Composes with the
    # Step-1 relatedness veto below: an unrelated RG is never seeded here, so
    # the veto has nothing to demote.
    _target_rg = _extract_mb_uuid(_s(getattr(album, "mb_releasegroupid", "")).strip())
    mb_unavailable = False
    try:
        if _target_rg:
            mb_candidates = _mb_release_search("", "", limit=8, year=album_year,
                                               track_count=track_count,
                                               release_group_id=_target_rg)
            if not mb_candidates and (track_paths or aid):
                # RG binding still holds on an empty rgid search (index lag):
                # scope the folder-track recording search to the RG instead of
                # a free title match that could land on another Release Group.
                mb_candidates = _mb_release_search_by_folder_tracks(
                    album_dir or "", existing_album_id=aid,
                    artist=album.albumartist or "", limit=8,
                    release_group_id=_target_rg)
        else:
            mb_candidates = _mb_release_search(album.album or "", album.albumartist or "", limit=8,
                                               year=album_year, track_count=track_count)
    except provider_boundary.ProviderError:
        mb_unavailable, mb_candidates = True, []
    provider_flags = {"musicbrainz_unavailable": mb_unavailable,
                      "acoustid_status": acoustid_status,
                      "acoustid_unavailable": bool(acoustid_status)}
    for c in mb_candidates:
        c["acoustid_release_hits"] = acoustid_release_hits.get(c.get("mb_albumid", ""), 0)
        c["_match_score"] = _score_mb_release_candidate(album_ev, c)
    mb_candidates.sort(key=lambda c: c["_match_score"]["total"], reverse=True)
    # ARCH-030 item 5: when the target album's canonical Release Group is known
    # (a recovery/repair pins identity -- it is NOT reconstructed from the
    # folder/tag title), apply the Step-1 relatedness veto so a title-collision
    # release on an UNRELATED Release Group (e.g. FLEUR "FOREVER FOREVER" vs
    # 112 "Forever") can never sort first as the primary suggestion. A stable
    # partition keeps the scorer's order within each group and is a strict
    # no-op when no target RG is known (text-only suggestion ranking unchanged).
    if _target_rg and mb_candidates:
        _target_artist_id = _s(getattr(album, "mb_albumartistid", "")).strip()
        _target_artist = _s(getattr(album, "albumartist", "")).strip()

        def _unrelated(c: Dict[str, Any]) -> bool:
            try:
                return _candidate_is_unrelated(
                    c, target_release_group_id=_target_rg,
                    target_artist_id=_target_artist_id, target_artist=_target_artist,
                    artist_text_floor=_SLOT_ARTIST_TEXT_FLOOR)
            except Exception:
                return False

        mb_candidates.sort(key=_unrelated)  # stable: unrelated RGs sink below related/unknown
    if not mb_candidates:
        sug = {
            "candidate_index": -1,
            "album": album.album or "",
            "albumartist": album.albumartist or "",
            "year": int(album.year or 0) if album.year else None,
            "label": "",
            "country": "",
            "confidence": "low",
            "reason": (
                "MusicBrainz could not be reached, so no release candidates were looked up. "
                "Try again later; the AcoustID evidence below is kept."
                if mb_unavailable else
                "No MusicBrainz release candidates were found for this album. "
                "Manual review or adding the release to MusicBrainz is required."
            ),
            "mb_albumid": "",
            "mb_valid": False,
            "mb_url": "",
        }
        if album.albumartist:
            sug["mb_artist_search_url"] = (
                "https://musicbrainz.org/search?"
                + urllib.parse.urlencode({"query": album.albumartist, "type": "artist"}))
        evidence = _ai_match_evidence_packet(
            "light_confirm",
            acoustid_status=acoustid_status,
            folder_path=album_dir,
            suggestion=sug,
            folder_evidence=album_ev,
            candidates=[],
        )
        sug["review_evidence"] = evidence
        log.append(f"  No MB candidates {'(MusicBrainz unavailable) ' if mb_unavailable else ''}found for "
                   f"{album.albumartist or '?'} — {album.album or '?'}")
        return {
            "ok": True,
            "suggestion": sug,
            "mb_candidates": [],
            "acoustid_candidates": acoustid_cands,
            "acoustid_release_hits": acoustid_release_hits,
            "evidence": evidence,
            **provider_flags,
        }

    acoustid_section = ""
    if acoustid_cands:
        lines = ["AcoustID fingerprint candidates (score / title / artist / album / year / mb_trackid):"]
        for c in acoustid_cands:
            lines.append(
                f"  [{c['score']:3d}] {c['title']} — {c['artist']} / {c['album']} ({c['year']}) [{c['mb_trackid']}]"
            )
        acoustid_section = "\n\n" + "\n".join(lines)

    mb_section = ""
    if mb_candidates:
        lines = [
            "MusicBrainz release candidates (idx / match / mb_score / album / artist / date / tracks / "
            "country / format / label+catalog / barcode / cover art / alternate editions / mb_albumid):"
        ]
        for i, c in enumerate(mb_candidates):
            ms = c.get("_match_score", {})
            fmt_str = "+".join(c.get("formats", [])) or "?"
            vinyl_flag = " [VINYL]" if c.get("is_vinyl") else ""
            aid_str = f" [AcoustID:{c['acoustid_release_hits']}]" if c.get("acoustid_release_hits") else ""
            catalog = ",".join(c.get("catalog_numbers") or []) or "?"
            barcode = c.get("barcode") or "?"
            cover = (
                f"cover:{c.get('cover_art_count', 0)}"
                if c.get("cover_art") else "cover:none")
            alt_count = max(0, int(c.get("edition_count") or 0) - 1)
            alt_note = f" alt_editions:{alt_count}" if alt_count else ""
            lines.append(
                f"  [{i}] match={ms.get('total', 0):.2f} mb={c['score']:3d} "
                f"{c['album']} - {c['artist']} ({c.get('date') or c['year']}) "
                f"{c['tracks']}trk {c['country']} {fmt_str}{vinyl_flag}{aid_str} / "
                f"{c['label']} [{catalog}] / barcode:{barcode} / {cover}{alt_note} "
                f"[{c['mb_albumid']}]"
            )
        mb_section = "\n\n" + "\n".join(lines)

    prompt = (
        "You are a music metadata expert with comprehensive MusicBrainz and AcoustID knowledge.\n\n"
        + acoustid_section +
        mb_section +
        "\n\n"
        "An album was imported without MusicBrainz identification. Identify the correct release.\n\n"
        f"Album:   {album.album or '(unknown)'}\n"
        f"Artist:  {album.albumartist or '(unknown)'}\n"
        f"Year:    {album_year or '(unknown)'}\n"
        f"Tracks ({track_count}):\n{track_list}"
        + "\n\n"
        "MATCHING RULES — apply in order:\n"
        "1. ARTIST + ALBUM match is required. Reject any candidate with a different artist or album title.\n"
        f"2. TRACK COUNT: album has {track_count} tracks. Strongly prefer candidates with exactly {track_count} tracks.\n"
        + (f"3. YEAR: album year is {album_year}. Prefer candidates from {album_year} (±1 year acceptable).\n"
           if album_year else "3. YEAR: unknown — use earliest matching release.\n")
        + "4. COUNTRY: strongly prefer US (country=US). If no equally strong US candidate exists, prefer Worldwide (country=XW) before other countries.\n"
        "5. FORMAT: prefer CD or Digital Media. Reject vinyl (marked [VINYL]) unless no other option exists.\n"
        "6. CONFIDENCE rules:\n"
        "   - high:   artist, album, track titles, track count, year all match\n"
        "   - medium: artist + album match but year/tracks differ slightly\n"
        "   - low:    uncertain or only partial match\n\n"
        "Return a JSON object with these keys:\n"
        f"  candidate_index — 0-based index into the candidates list above (0 to {max(0, len(mb_candidates)-1)})\n"
        "                    Use -1 if no candidate matches.\n"
        "  album           — correct album title\n"
        "  albumartist     — correct artist name\n"
        "  year            — release year as integer, or null if unknown\n"
        "  label           — record label (empty string if unknown)\n"
        "  country         — release country code (US, GB, XW, etc.; empty string if unknown)\n"
        "  confidence      — high | medium | low\n"
        "  reason          — one sentence explaining your match and why you chose this pressing\n"
    )
    _album_match_schema = {
        "type": "object",
        "properties": {
            "candidate_index": {"type": "integer"},
            "album":           {"type": "string"},
            "albumartist":     {"type": "string"},
            "year":            {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "label":           {"type": "string"},
            "country":         {"type": "string"},
            "confidence":      {"type": "string", "enum": ["high", "medium", "low"]},
            "reason":          {"type": "string"},
        },
        "required": ["candidate_index", "album", "albumartist", "year",
                     "label", "country", "confidence", "reason"],
        "additionalProperties": False,
    }
    _ai_model, _ai_endpoint = _ai_model_and_endpoint("gpt-4o", api_key)
    oai_payload = json.dumps({
        "model": _ai_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "album_match", "strict": True, "schema": _album_match_schema},
        },
    }).encode()
    ai_unavailable_reason = "" if ai_available else "OPENAI_API_KEY not configured"
    sug: Optional[Dict[str, Any]] = None
    if ai_available:
        try:
            req = urllib.request.Request(
                _ai_endpoint,
                data=oai_payload,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            )
            with provider_boundary.opened("ai", req, timeout=30) as r:
                data = json.loads(r.read())
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            if msg.get("refusal"):
                ai_available = False
                ai_unavailable_reason = f"AI refusal: {msg['refusal'][:200]}"
            else:
                sug = _ai_reply_object(msg["content"])
        except Exception as exc:
            ai_available = False
            ai_unavailable_reason = _classify_openai_error(exc)

    if sug is None:
        # AI unavailable/failed -- fall back to the top-ranked MusicBrainz/
        # AcoustID candidate instead of returning ok=False. The MB search and
        # AcoustID work above already ran unconditionally.
        top = mb_candidates[0]
        top_score = float((top.get("_match_score") or {}).get("total", 0) or 0)
        sug = {
            "candidate_index": 0,
            "album": top.get("album", "") or (album.album or ""),
            "albumartist": top.get("artist", "") or (album.albumartist or ""),
            "year": int(top["year"]) if str(top.get("year", "")).isdigit() else None,
            "label": top.get("label", ""),
            "country": top.get("country", ""),
            "confidence": "medium" if top_score >= 0.75 else "low",
            "reason": f"Matched using MusicBrainz and AcoustID (AI unavailable: {ai_unavailable_reason}).",
        }

    try:
        selected_candidate, mb_id = _ai_bind_selected_release(sug, mb_candidates)
        selected_preflight = None
        if sug["mb_valid"]:
            selected_preflight = _run_ai_release_preflight(
                album_dir,
                mb_id,
                existing_album_id=aid,
            )
            _apply_ai_preflight_to_suggestion(sug, selected_preflight)
        _aa = (sug.get("albumartist") or "").strip()
        if _aa:
            sug["mb_artist_search_url"] = (
                "https://musicbrainz.org/search?"
                + urllib.parse.urlencode({"query": _aa, "type": "artist"}))
        # Same artist gate as the folder path. Album consumers (Missing IDs,
        # batch cache) read confidence, so a rejection also drops it to low.
        sug["identity_validated"], identity_rejection_reason = _ai_artist_identity_verdict(
            selected_candidate, album.albumartist)
        sug["candidate_identity_error"] = identity_rejection_reason
        if identity_rejection_reason:
            sug["confidence"] = "low"
            sug["reason"] = f"{identity_rejection_reason} {_s(sug.get('reason'))}".strip()
        sug["ai_available"] = ai_available
        sug["ai_unavailable_reason"] = ai_unavailable_reason
        evidence = _ai_match_evidence_packet(
            "light_confirm",
            acoustid_status=acoustid_status,
            folder_path=album_dir,
            suggestion=sug,
            folder_evidence=album_ev,
            selected_candidate=selected_candidate,
            candidates=mb_candidates,
            preflight=selected_preflight,
        )
        sug["review_evidence"] = evidence
        return {
            "ok": True,
            "suggestion": sug,
            "mb_candidates": mb_candidates,
            "acoustid_candidates": acoustid_cands,
            "acoustid_release_hits": acoustid_release_hits,
            "evidence": evidence,
            **provider_flags,
        }
    except Exception as exc:
        _app_logger.warning("AI album suggestion failed: %s", type(exc).__name__)
        return {"ok": False, "error": "Could not generate suggestions."}


# ── AI review / history state files ─────────────────────────────────────────
# ARCH-034: these are Web Manager application state (import history, AI match
# history, legacy review decisions), never authoritative Beets library state,
# so they live under WEB_MANAGER_DATA_DIR -- the root this container owns --
# like _AI_BATCH_STATE_DIR and recovery_carrier, not under /config (the Beets
# config mount). WEB_MANAGER_DATA_DIR itself is the configurable knob; no
# per-file override (mirrors recovery_carrier).
#
# Older deployments wrote these under /config. _migrate_legacy_config_state()
# moves each one to its new home ONCE, on first import, with no data loss:
#   old exists, new absent -> move (shutil.move handles a cross-device mount);
#   both exist             -> keep the new file (newer data wins), old untouched;
#   neither                -> nothing, the feature just starts empty.
# A move failure is logged and leaves the old file in place -- never deleted.
def _migrate_legacy_config_state(old: Path, new: Path) -> None:
    try:
        if new.exists() or not old.exists():
            return
        new.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(old), str(new))
        _app_logger.info("ARCH-034: migrated %s to %s", old, new)
    except Exception as exc:
        _app_logger.warning(
            "ARCH-034 state migration skipped for %s: %s", old.name, type(exc).__name__
        )


# ── AI Match history ──────────────────────────────────────────────────────────

_AI_MATCH_HISTORY_FILE = WEB_MANAGER_DATA_DIR / "ai_match_history.json"
_migrate_legacy_config_state(Path("/config/ai_match_history.json"), _AI_MATCH_HISTORY_FILE)


_ai_match_history_lock = threading.Lock()


def _ai_suggestion_names_import(suggestion: Optional[Dict[str, Any]], release_id: str,
                                release_group_id: str) -> bool:
    """True when a suggestion proposed what was imported: the same Release
    Group (the canonical identity) or, if it named none, the same Release.
    An import of anything else was the operator's choice, not a suggested match."""
    suggestion = suggestion or {}
    proposed_rg = _extract_mb_uuid(_s(suggestion.get("mb_releasegroupid")))
    if proposed_rg:
        return proposed_rg == _extract_mb_uuid(release_group_id)
    imported = _extract_mb_uuid(release_id)
    proposed = {_extract_mb_uuid(_s(suggestion.get(k))) for k in ("mb_albumid", "representative_mb_albumid")}
    return bool(imported) and imported in proposed


def _record_ai_match(original_path: str, suggestion: dict):
    """Persist a successful AI-matched import to the history file."""
    entry = {
        "matched_at":      int(time.time()),
        "original_path":   original_path,
        "original_folder": Path(original_path).name,
        "artist":          suggestion.get("albumartist", ""),
        "album":           suggestion.get("album", ""),
        "year":            suggestion.get("year", ""),
        "mb_albumid":      suggestion.get("mb_albumid", ""),
        "mb_releasegroupid": suggestion.get("mb_releasegroupid", ""),
        "mb_url":          suggestion.get("mb_url", "") or (
            f"https://musicbrainz.org/release/{suggestion['mb_albumid']}"
            if suggestion.get("mb_albumid") else ""),
        "confidence":      suggestion.get("confidence", ""),
        "reason":          suggestion.get("reason", ""),
        "evidence":        suggestion.get("review_evidence") or {},
    }
    with _ai_match_history_lock:
        try:
            existing = json.loads(_AI_MATCH_HISTORY_FILE.read_text()) \
                       if _AI_MATCH_HISTORY_FILE.exists() else []
        except Exception:
            existing = []
        if not isinstance(existing, list):
            existing = []
        existing.insert(0, entry)
        # A crash mid-write must not leave a torn file the next read discards.
        atomic_write_json(_AI_MATCH_HISTORY_FILE, existing[:200], indent=2)


_CANDIDATE_COUNTRY_RANK = {"US": 0, "XW": 1, "GB": 2, "CA": 3, "AU": 4}


def _score_mb_release_candidate(
    folder_evidence: Dict[str, Any], candidate: Dict[str, Any]
) -> Dict[str, Any]:
    """Score a MusicBrainz release candidate against folder evidence. No network calls.

    Returns component scores and a combined total (higher = better match).
    Pass acoustid_release_hits (int) in candidate if available.
    """
    guessed_artist     = folder_evidence.get("guessed_artist", "")
    guessed_album      = folder_evidence.get("guessed_album", "")
    guessed_year       = folder_evidence.get("guessed_year", "")
    folder_track_count = int(folder_evidence.get("folder_track_count") or 0)

    cand_artist   = _s(candidate.get("artist", ""))
    cand_album    = _s(candidate.get("album", ""))
    cand_year     = _s(candidate.get("year", ""))
    cand_tracks   = int(candidate.get("tracks", 0) or 0)
    cand_country  = _s(candidate.get("country", "")).upper()
    mb_score      = int(candidate.get("score", 0) or 0)
    acoustid_hits = int(candidate.get("acoustid_release_hits", 0) or 0)

    if guessed_artist and cand_artist:
        artist_sim = _canonical_similarity(guessed_artist, cand_artist)
    else:
        artist_sim = 0.5

    if guessed_album and cand_album:
        album_sim = _canonical_similarity(guessed_album, cand_album)
    else:
        album_sim = 0.5

    year_delta = 999
    if guessed_year and cand_year and guessed_year.isdigit() and cand_year[:4].isdigit():
        year_delta = abs(int(guessed_year) - int(cand_year[:4]))
    if year_delta == 999:
        year_score = 0.5
    elif year_delta == 0:
        year_score = 1.0
    elif year_delta == 1:
        year_score = 0.85
    elif year_delta <= 3:
        year_score = 0.60
    else:
        year_score = max(0.0, 0.50 - (year_delta - 3) * 0.05)

    track_count_delta = 999
    if folder_track_count and cand_tracks:
        track_count_delta = abs(folder_track_count - cand_tracks)
    if not folder_track_count:
        track_count_score = 0.5  # nothing to compare with: neutral for every candidate
    elif not cand_tracks:
        track_count_score = 0.0  # unknown count: never above a valid edition, however far off
    elif track_count_delta == 0:
        track_count_score = 1.0
    elif track_count_delta == 1:
        track_count_score = 0.80
    elif track_count_delta <= 3:
        track_count_score = 0.50
    else:
        track_count_score = max(0.0, 0.40 - track_count_delta * 0.05)

    country_rank   = _CANDIDATE_COUNTRY_RANK.get(cand_country, 9)
    country_score  = max(0.0, 1.0 - country_rank * 0.1)
    acoustid_bonus = min(0.30, acoustid_hits * 0.10)
    vinyl_penalty  = -0.20 if candidate.get("is_vinyl") else 0.0

    total = (
        artist_sim          * 0.32
        + album_sim         * 0.28
        + year_score        * 0.10
        + track_count_score * 0.14
        + country_score     * 0.05
        + (mb_score / 100.0) * 0.05
        + acoustid_bonus    * 0.06
        + vinyl_penalty
    )

    return {
        "artist_sim":         round(artist_sim, 3),
        "album_sim":          round(album_sim, 3),
        "year_score":         round(year_score, 3),
        "year_delta":         year_delta,
        "track_count_score":  round(track_count_score, 3),
        "track_count_delta":  track_count_delta,
        "country_score":      round(country_score, 3),
        "country_rank":       country_rank,
        "mb_score":           mb_score,
        "acoustid_hits":      acoustid_hits,
        "vinyl_penalty":      vinyl_penalty,
        "total":              round(max(0.0, total), 4),
    }


def _ai_preflight_note(preflight: Optional[Dict[str, Any]]) -> str:
    if not preflight:
        return ""
    status = "passed" if preflight.get("ok") and not preflight.get("acoustid_mismatch") else "failed"
    matches = int(preflight.get("matches") or 0)
    expected = int(preflight.get("expected") or 0)
    audio_count = int(preflight.get("audio_count") or 0)
    min_required = int(preflight.get("min_required") or 0)
    release_title = _s(preflight.get("release_title")).strip()
    release_artist = _s(preflight.get("release_artist")).strip()
    release_name = " - ".join(v for v in (release_artist, release_title) if v)
    target = f" for {release_name}" if release_name else ""

    counts = f"{matches}/{expected or '?'} release track(s) matched"
    if preflight.get("tracklist_ok") and not preflight.get("ok") \
            and not _s(preflight.get("error")).strip():
        # The tracklist passed; the identity decision refused it. Say so, and
        # never present "needs at least N" (already met) as the blocker.
        # Same sentence as the review queue (_preflight_review_reason).
        label = f"selected MusicBrainz release ({release_name})" if release_name else "selected MusicBrainz release"
        return f"Preflight failed. {_preflight_identity_refused_text(preflight, label)}"

    parts = [f"Preflight {status}{target}: {counts}"]
    if audio_count:
        parts.append(f"{audio_count} audio file(s) checked")
    if min_required and not preflight.get("ok"):
        parts.append(f"needs at least {min_required}")
    if preflight.get("artist_ok") is False:
        parts.append("artist check failed")
    if preflight.get("acoustid_mismatch"):
        parts.append("AcoustID points to a different release")
    error = _s(preflight.get("error")).strip()
    if error:
        parts.append(error)
    return "; ".join(parts) + "."


def _run_ai_release_preflight(folder_path: str, mb_albumid: str,
                              existing_album_id: int = 0,
                              wanted_tracks: Optional[List[Dict[str, Any]]] = None,
                              *, fingerprint_evidence: bool = False) -> Optional[Dict[str, Any]]:
    # `fingerprint_evidence` (#303/#813 confirm-import): only the interactive
    # Import Review validate/revalidation callers set it, so each staged file's
    # answered AcoustID hits reach the canonical evaluator. That makes a genuine
    # NO_RESULT ([] hits) read as no_result instead of the fingerprint-blind
    # UNAVAILABLE default -- the difference between the accurate "confirm the
    # match manually" message and the false "set ACOUSTID_API_KEY" one. It never
    # widens any gate: automatic import still needs real confirmed/complete
    # recording-level proof (this wrapper only gathers evidence).
    folder_path = _s(folder_path).strip()
    mb_albumid = _s(mb_albumid).strip()
    if not folder_path or not mb_albumid:
        return None
    try:
        return _folder_release_preflight(
            folder_path,
            mb_albumid,
            existing_album_id=existing_album_id,
            log=None,
            wanted_tracks=wanted_tracks or None,
            fingerprint_evidence=fingerprint_evidence,
        )
    except Exception as ex:
        _app_logger.warning("Preflight failed to run: %s", type(ex).__name__)
        return {
            "ok": False,
            "matches": 0,
            "expected": 0,
            "audio_count": 0,
            "min_required": 0,
            "match_ratio": 0,
            "source_match_ratio": 0,
            "artist_ok": True,
            "artist_score": 0,
            "too_many_extras": False,
            "oversized_subset_complete": False,
            "acoustid_mismatch": False,
            "acoustid_target_hits": 0,
            "acoustid_top_release": "",
            "acoustid_top_hits": 0,
            "acoustid_release_hits": {},
            "release_title": "",
            "release_artist": "",
            "release_group": "",
            "error": "Preflight failed to run.",
            "examples": [],
        }


def _apply_ai_preflight_to_suggestion(suggestion: Dict[str, Any],
                                      preflight: Optional[Dict[str, Any]]) -> None:
    if not preflight:
        return

    suggestion["preflight"] = _compact_preflight(preflight)
    note = _ai_preflight_note(preflight)
    if not note:
        return

    # A passing tracklist does not outweigh fingerprints that name another
    # release: the mismatch still drops the suggestion to low (Review).
    if preflight.get("ok") and not preflight.get("acoustid_mismatch"):
        suggestion["preflight_note"] = note
        return

    matches = int(preflight.get("matches") or 0)
    min_required = int(preflight.get("min_required") or 0)
    severe = (
        bool(preflight.get("acoustid_mismatch"))
        or matches == 0
        or (preflight.get("artist_ok") is False and matches < max(1, min_required))
    )
    current_conf = _s(suggestion.get("confidence")).strip().lower()
    if severe:
        suggestion["confidence"] = "low"
    elif current_conf == "high":
        suggestion["confidence"] = "medium"

    reason = _s(suggestion.get("reason")).strip()
    if note not in reason:
        suggestion["reason"] = f"{note} {reason}".strip()


# Find Match (the folder, album and item AI-suggest routes) runs synchronously
# in a Waitress worker for seconds: fingerprints, rate-limited MusicBrainz, the
# AI call. Unbounded, a Review page stepping through items or a second tab can
# hold every worker (WEBCONTROL_THREADS, default 8) and stall the whole UI.
_FIND_MATCH_MAX_CONCURRENT = max(1, min(2, _env_int("WEBCONTROL_THREADS", 8, minimum=1, maximum=64) // 4))
_FIND_MATCH_WAIT_SECONDS = 0.5
_find_match_slots = threading.BoundedSemaphore(_FIND_MATCH_MAX_CONCURRENT)
FIND_MATCH_BUSY = {
    "ok": False,
    "code": "suggest_busy",
    "retryable": True,
    "error": "Find Match is already running for other items; try again in a moment.",
}


def find_match_slot(view):
    """Route decorator: run a Find Match only when a slot is free; otherwise
    answer 503 ``suggest_busy`` at once, having started nothing."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not _find_match_slots.acquire(timeout=_FIND_MATCH_WAIT_SECONDS):
            return dict(FIND_MATCH_BUSY), 503, {"Retry-After": "5"}
        try:
            return view(*args, **kwargs)
        finally:
            _find_match_slots.release()
    return wrapped


def _ai_suggest_folder_internal(folder_path: str, existing_album_id: int = 0,
                                wanted_tracks: Optional[List[Dict[str, Any]]] = None) -> dict:
    """Identify an unimported folder using AI + MusicBrainz.
    Returns: { ok, suggestion: { mb_albumid, album, albumartist, year, label, country, confidence, reason, mb_valid, mb_url }, mb_candidates }

    `existing_album_id` / `wanted_tracks` (Import All repairing a library
    album): the release preflight judges the folder against that album, and
    a missing-track fill against its per-recording proof, the same way the
    repair job's own preflight does, so a partial repair folder is not
    refused here for lacking tracks the album already has.

    AI is an enhancement, not a requirement: a missing/invalid OpenAI key or
    any provider failure (401/403/timeout/rate limit/refusal/etc.) must not
    block MusicBrainz/AcoustID matching. `ai_available` below gates only the
    actual OpenAI call further down -- folder evidence gathering, AcoustID
    fingerprinting, and MusicBrainz search all run unconditionally.
    """
    if not folder_path:
        return {"ok": False, "error": "path required"}
    api_key = _ai_api_key()
    ai_available = bool(api_key)
    # Taken before the evidence: a folder that changes while it is being
    # fingerprinted then reads as stale, never as matching the new contents.
    folder_signature = _import_review_folder_signature(folder_path)

    # ── gather folder evidence ────────────────────────────────────────────────
    ev = _build_folder_evidence(folder_path)
    audio_files        = ev["audio_files"]
    folder_track_count = ev["folder_track_count"]
    nested_audio_count = ev["nested_audio_count"]
    guessed_artist     = ev["guessed_artist"]
    guessed_artist_mbid = ev.get("guessed_artist_mbid", "")
    guessed_album      = ev["guessed_album"]
    guessed_year       = ev["guessed_year"]
    track_lines        = ev["track_lines"]
    filenames          = ev["filenames"]

    # Detect whether direct (root-level) audio was found for the nested-file note.
    folder_obj, err = _resolve_import_review_source_path(folder_path, allow_music=True, expected_type="dir")
    if err or not folder_obj:
        return {"ok": False, "error": err or "Invalid folder path."}

    direct_audio_count = sum(
        1 for p in (folder_obj.iterdir() if folder_obj.is_dir() else [])
        if not p.is_symlink() and p.is_file() and p.suffix.lower() in AUDIO_EXT
    )

    # ── AcoustID fingerprinting (multi-file, cached) ──────────────────────────
    acoustid_release_hits = _acoustid_multi_file(audio_files)
    # #252 NF-2: an AcoustID that was not asked (no key, rejected key,
    # outage) is reported as such, never as "no fingerprint candidates".
    acoustid_lookup = _acoustid_lookup_cached_outcome(audio_files[0]) if audio_files else None
    acoustid_status = acoustid_failure_status(acoustid_lookup) if acoustid_lookup else ""
    acoustid_cands: List[Dict[str, Any]] = list(acoustid_lookup.data or []) if acoustid_lookup else []

    # ── carrier-bound canonical Release Group (ARCH-030 2.5, finding F4) ───────
    # A staged folder bound to a recovery carrier is a single-track recovery for
    # a KNOWN album; its canonical identity comes ONLY from the carrier's stored
    # mb_releasegroupid (recovery_carrier.load_for_folder) -- NEVER reconstructed
    # from the folder/filename/tag text. When present it pins the MB candidate
    # pool (seed) and vetoes unrelated-RG title collisions (e.g. FLEUR
    # "FOREVER FOREVER" can't replace a 112 "Forever" recovery), exactly as
    # _ai_suggest_album_internal does. No carrier -> genuine new-album import:
    # _target_rg is "" and both the seed and the veto are strict no-ops.
    _target_rg = ""
    try:
        from backend import recovery_carrier
        _carrier = recovery_carrier.load_for_folder(folder_path)
        if _carrier:
            _target_rg = _extract_mb_uuid(_s(_carrier.get("mb_releasegroupid", "")).strip())
    except Exception:
        _target_rg = ""

    # ── MusicBrainz release search ─────────────────────────────────────────────
    # When the artist folder is MBID-stamped, prefer arid: lookup over artist name
    # search — more reliable for non-ASCII or unusual artist names (e.g. ¥$).
    # mb_search_log captures real lookup failures (network/API errors) so they
    # surface as "MusicBrainz lookup failed: ..." instead of being silently
    # indistinguishable from a genuine no-candidates result.
    mb_search_log: List[str] = []
    mb_unavailable = False
    try:
        if _target_rg:
            # Carrier-pinned: seed the pool from the canonical Release Group's
            # own releases (rgid:-bound), so generic title matching can't pull in
            # another Release Group. Empty rgid search (index lag) -> RG-scoped
            # folder-track recording search, never a free title match.
            mb_candidates = _mb_release_search("", "", limit=8,
                                               year=guessed_year, track_count=folder_track_count,
                                               release_group_id=_target_rg, log=mb_search_log)
            if not mb_candidates:
                mb_candidates = _mb_release_search_by_folder_tracks(
                    folder_path, artist=guessed_artist, log=mb_search_log, limit=8,
                    release_group_id=_target_rg)
        else:
            mb_candidates = _mb_release_search(guessed_album, guessed_artist, limit=8,
                                               year=guessed_year, track_count=folder_track_count,
                                               artist_mbid=guessed_artist_mbid, log=mb_search_log)
            if not mb_candidates and guessed_artist:
                mb_candidates = _mb_release_search(guessed_album, "", limit=8,
                                                   year=guessed_year, track_count=folder_track_count,
                                                   artist_mbid=guessed_artist_mbid, log=mb_search_log)
            if not mb_candidates and guessed_album:
                short = " ".join(guessed_album.split()[:3])
                mb_candidates = _mb_release_search(short, guessed_artist, limit=8,
                                                   year=guessed_year, track_count=folder_track_count,
                                                   artist_mbid=guessed_artist_mbid, log=mb_search_log)
            if not mb_candidates:
                # Last resort: search MB by track titles extracted from the audio files.
                # Useful when folder/tag names are badly mangled but track metadata is intact.
                mb_candidates = _mb_release_search_by_folder_tracks(
                    folder_path, artist=guessed_artist, log=mb_search_log, limit=8)
    except provider_boundary.ProviderError as exc:
        # An outage is not "no candidates": keep going with AcoustID/Discogs
        # evidence and report the lookup failure below.
        mb_unavailable, mb_candidates = True, []
        mb_search_log.append(f"WARN: MusicBrainz lookup failed: {exc}")
    discogs_fallback: Dict[str, Any] = {}
    if not mb_candidates and not _target_rg:
        # MusicBrainz text search exhausted every variant it knows; Discogs'
        # larger catalog and cleaner "Artist - Album" parsing can sometimes
        # succeed where the raw folder-name guess didn't. Skipped for a
        # carrier-bound recovery: the canonical RG is pinned, so a free-text
        # Discogs/MB retry must not pull in an unrelated Release Group.
        discogs_fallback = _discogs_release_fallback_candidate(guessed_artist, guessed_album)
        if discogs_fallback:
            mb_search_log.append(
                f"Discogs match found: {discogs_fallback.get('artist')} - {discogs_fallback.get('album')}"
            )
            retry_artist = _s(discogs_fallback.get("artist")) or guessed_artist
            retry_album = _s(discogs_fallback.get("album")) or guessed_album
            if not mb_unavailable and (retry_artist != guessed_artist or retry_album != guessed_album):
                try:
                    mb_candidates = _mb_release_search(retry_album, retry_artist, limit=8,
                                                       year=guessed_year, track_count=folder_track_count,
                                                       artist_mbid=guessed_artist_mbid, log=mb_search_log)
                except provider_boundary.ProviderError as exc:
                    mb_unavailable, mb_candidates = True, []
                    mb_search_log.append(f"WARN: MusicBrainz lookup failed: {exc}")
    # The failure decision comes from the search calls themselves: the helpers
    # raise ProviderError when MusicBrainz could not be asked (outage, timeout,
    # 429, 5xx, malformed reply). A 4xx refusal of one query is an empty answer
    # by the helpers' contract. Never decided from mb_search_log text, which
    # also quotes album/artist names (e.g. "Mission Failed").
    mb_search_failed = mb_unavailable
    if mb_search_failed:
        # Fixed text only: the lookup lines can quote a provider body.
        _app_logger.warning("MusicBrainz lookup failed during Find Match (provider unavailable)")

    # ── AcoustID winner injection ─────────────────────────────────────────────
    # If 3+ independently fingerprinted tracks agree on a release not yet in
    # mb_candidates (text search missed it), fetch it from MB and prepend it
    # so the shortcut and the AI prompt can both see it.
    if acoustid_release_hits:
        _top_aid_id, _top_aid_hits = max(
            acoustid_release_hits.items(), key=lambda kv: kv[1]
        )
        # Editions share recordings, so several releases can tie on hits: any
        # candidate already holding the top count is the winner.
        _already_present = any(
            acoustid_release_hits.get(c.get("mb_albumid", ""), 0) >= _top_aid_hits
            for c in mb_candidates
        )
        if _top_aid_hits >= 3 and not _already_present:
            _fetched = _fetch_mb_release_candidate(_top_aid_id)
            if _fetched:
                mb_candidates.insert(0, _fetched)

    # ── score and rank candidates ─────────────────────────────────────────────
    for c in mb_candidates:
        c["acoustid_release_hits"] = acoustid_release_hits.get(c.get("mb_albumid", ""), 0)
        c["_match_score"] = _score_mb_release_candidate(ev, c)
    mb_candidates.sort(key=lambda c: c["_match_score"]["total"], reverse=True)
    # ARCH-030 2.5 / finding F4: when the folder is bound to a recovery carrier
    # whose canonical Release Group is known, apply the Step-1 relatedness veto
    # so a title-collision release on an UNRELATED Release Group (FLEUR
    # "FOREVER FOREVER" vs 112 "Forever") can never sort first as the primary
    # suggestion. The target RG is the carrier's (never folder/filename text).
    # Stable partition -> preserves the scorer's order within each group; a
    # strict no-op when no carrier RG is known (text-only ranking unchanged).
    if _target_rg and mb_candidates:
        def _unrelated(c: Dict[str, Any]) -> bool:
            try:
                return _candidate_is_unrelated(c, target_release_group_id=_target_rg)
            except Exception:
                return False

        mb_candidates.sort(key=_unrelated)  # stable: unrelated RGs sink below related/unknown

    # ── AcoustID shortcut (skip AI when fingerprints strongly agree) ──────────
    # 2+ tracks fingerprinted to the same release that's already in candidates
    # → use it directly without paying for an OpenAI call.
    if acoustid_release_hits and mb_candidates:
        _, _top_aid_hits = max(
            acoustid_release_hits.items(), key=lambda kv: kv[1]
        )
        if _top_aid_hits >= 2:
            # Best-ranked candidate among the releases tied on the top count.
            _aid_cand = next(
                (c for c in mb_candidates
                 if int(c.get("acoustid_release_hits") or 0) >= _top_aid_hits),
                None,
            )
            # F7ai (req-4/req-6): the relatedness veto above only SORTS the
            # candidate list; the AcoustID shortcut looks the winner up by
            # release id, so without this guard a foreign fingerprint-matched
            # release on an UNRELATED Release Group could still become the PRIMARY
            # suggestion. The carrier/target RG is the identity constraint: an
            # unrelated winner is refused the shortcut and falls through to the AI
            # path (where the vetoed candidate is already sunk below related ones).
            if _aid_cand is not None and _target_rg:
                try:
                    if _candidate_is_unrelated(_aid_cand, target_release_group_id=_target_rg):
                        _aid_cand = None
                except Exception:
                    pass
            if _aid_cand is not None:
                _aid_conf = "high" if _top_aid_hits >= 3 else "medium"
                _aid_id = _s(_aid_cand.get("mb_albumid", "")).strip()
                sug = {
                    "candidate_index": mb_candidates.index(_aid_cand),
                    "album":       _aid_cand.get("album", ""),
                    "albumartist": _aid_cand.get("artist", ""),
                    "year": (int(_aid_cand["year"])
                             if str(_aid_cand.get("year", "")).isdigit() else None),
                    "label":       _aid_cand.get("label", ""),
                    "country":     _aid_cand.get("country", ""),
                    "confidence":  _aid_conf,
                    "reason": (
                        f"AcoustID fingerprint: {_top_aid_hits} track(s) "
                        "independently matched this release — skipped AI."
                    ),
                    "mb_albumid": _aid_id,
                    "mb_valid":   bool(re.match(
                        r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
                        _aid_id, re.I,
                    )),
                }
                # Release hits rank and suggest only: editions and compilations
                # share recordings, so they never prove the album alone. The
                # same artist gate as the AI path decides identity_validated;
                # anything but True leaves it to Review or a manual import.
                sug["identity_validated"], sug["candidate_identity_error"] = (
                    _ai_artist_identity_verdict(_aid_cand, guessed_artist))
                if sug["identity_validated"] is False:
                    sug["confidence"] = "low"
                if sug["mb_valid"]:
                    sug["mb_url"] = f"https://musicbrainz.org/release/{_aid_id}"
                    _pf = _run_ai_release_preflight(folder_path, _aid_id, existing_album_id, wanted_tracks)
                    _apply_ai_preflight_to_suggestion(sug, _pf)
                else:
                    _pf = None
                if _aa := (sug.get("albumartist") or "").strip():
                    sug["mb_artist_search_url"] = (
                        "https://musicbrainz.org/search?"
                        + urllib.parse.urlencode({"query": _aa, "type": "artist"})
                    )
                evidence = _ai_match_evidence_packet(
                    "fresh_import",
                    acoustid_status=acoustid_status,
                    folder_path=folder_path,
                    suggestion=sug,
                    folder_evidence=ev,
                    selected_candidate=_aid_cand,
                    candidates=mb_candidates,
                    preflight=_pf,
                )
                sug["folder_signature"] = folder_signature
                sug["review_evidence"] = evidence
                return {
                    "ok": True,
                    "suggestion": sug,
                    "mb_candidates": mb_candidates,
                    "acoustid_candidates": acoustid_cands,
                    "acoustid_release_hits": acoustid_release_hits,
                    "evidence": evidence,
                    "acoustid_unavailable": bool(acoustid_status),
                    "acoustid_status": acoustid_status,
                }

    if not mb_candidates:
        if mb_search_failed:
            # The stored reason is shown in the Review Queue: fixed words only.
            # The lookup errors stay in the job log (mb_search_log).
            no_candidates_reason = (
                "MusicBrainz lookup failed: MusicBrainz was unavailable or rate-limited, so no release "
                "could be searched for this folder. Try Find Match again in a few minutes, or enter a "
                "MusicBrainz Release Group ID."
            )
        elif not guessed_artist and not guessed_album:
            no_candidates_reason = (
                "No artist/album could be parsed from the folder name/tags; "
                "manual review is required."
            )
        elif discogs_fallback:
            no_candidates_reason = (
                "No MusicBrainz release candidates were found, but a possible match exists on Discogs: "
                f"{discogs_fallback.get('artist')} - {discogs_fallback.get('album')} "
                f"({discogs_fallback.get('discogs_url') or 'no URL'}). Consider submitting it to MusicBrainz."
            )
        else:
            no_candidates_reason = "No MusicBrainz release candidates were found; manual review is required."
        sug = {
            "candidate_index": -1,
            "album": guessed_album,
            "albumartist": guessed_artist,
            "year": int(guessed_year) if str(guessed_year).isdigit() else None,
            "label": "",
            "country": "",
            "confidence": "low",
            "reason": no_candidates_reason,
            "mb_albumid": "",
            "mb_valid": False,
            # During a MusicBrainz failure "MB has no match" is unproven, so no
            # Discogs fallback is offered (it would invite a duplicate submission).
            "discogs_candidate": (discogs_fallback or None) if not mb_search_failed else None,
        }
        evidence = _ai_match_evidence_packet(
            "fresh_import",
            acoustid_status=acoustid_status,
            folder_path=folder_path,
            suggestion=sug,
            folder_evidence=ev,
            candidates=[],
        )
        sug["folder_signature"] = folder_signature
        sug["review_evidence"] = evidence
        return {
            "ok": True,
            "suggestion": sug,
            "mb_candidates": [],
            "acoustid_candidates": acoustid_cands,
            "acoustid_release_hits": acoustid_release_hits,
            "evidence": evidence,
            "musicbrainz_unavailable": mb_unavailable,
            "acoustid_unavailable": bool(acoustid_status),
            "acoustid_status": acoustid_status,
        }

    # ── build prompt sections ─────────────────────────────────────────────────
    acoustid_section = ""
    if acoustid_release_hits:
        top_hits = sorted(acoustid_release_hits.items(), key=lambda x: -x[1])[:6]
        lines = ["AcoustID fingerprint hit counts by MB release (sampled tracks that matched each release):"]
        for mb_id, hits in top_hits:
            lines.append(f"  {hits} hit(s): [{mb_id}]")
        acoustid_section = "\n\n" + "\n".join(lines)
    elif acoustid_cands:
        lines = ["AcoustID fingerprint candidates (score / title / artist / album / year / mb_trackid):"]
        for c in acoustid_cands:
            lines.append(
                f"  [{c['score']:3d}] {c['title']} — {c['artist']} / {c['album']} ({c['year']}) [{c['mb_trackid']}]"
            )
        acoustid_section = "\n\n" + "\n".join(lines)

    mb_section = ""
    if mb_candidates:
        lines = [
            "MusicBrainz release candidates (idx / match / mb_score / album / artist / year / "
            "tracks / country / format / label+catalog / barcode / cover art / alternate editions / mb_albumid):"
        ]
        for i, c in enumerate(mb_candidates):
            ms     = c.get("_match_score", {})
            fmt_str = "+".join(c.get("formats", [])) or "?"
            vinyl_flag = " [VINYL]" if c.get("is_vinyl") else ""
            aid_str = f" [AcoustID:{c['acoustid_release_hits']}]" if c.get("acoustid_release_hits") else ""
            catalog = ",".join(c.get("catalog_numbers") or []) or "?"
            barcode = c.get("barcode") or "?"
            cover = (
                f"cover:{c.get('cover_art_count', 0)}"
                if c.get("cover_art") else "cover:none")
            alt_count = max(0, int(c.get("edition_count") or 0) - 1)
            alt_note = f" alt_editions:{alt_count}" if alt_count else ""
            lines.append(
                f"  [{i}] match={ms.get('total', 0):.2f} mb={c['score']:3d} {c['album']} — {c['artist']} "
                f"({c['year']}) {c['tracks']}trk {c['country']} {fmt_str}{vinyl_flag}{aid_str} "
                f"/ {c['label']} [{catalog}] / barcode:{barcode} / {cover}{alt_note} [{c['mb_albumid']}]"
            )
        mb_section = "\n\n" + "\n".join(lines)

    track_section = ""
    if track_lines:
        track_section = f"\n\nTracks in folder ({folder_track_count} audio files):\n" + "\n".join(track_lines)
    elif filenames:
        track_section = f"\n\nAudio filenames ({folder_track_count} files):\n" + "\n".join(f"  {fn}" for fn in filenames)

    nested_note = (
        f" used for matching ({nested_audio_count} nested duplicate/candidate file(s) ignored)"
        if direct_audio_count > 0 and nested_audio_count > 0 else ""
    )

    prompt = (
        "You are a music metadata expert with comprehensive MusicBrainz and AcoustID knowledge.\n\n"
        "If AcoustID fingerprint candidates exist, prefer them and use them as the primary basis for matching.\n"
        "A folder of music files was skipped during import — beets could not auto-match it.\n"
        "Identify the correct MusicBrainz release so it can be imported.\n\n"
        f"Folder path:    {folder_path}\n"
        f"Guessed artist: {guessed_artist or '(unknown)'}\n"
        f"Guessed album:  {guessed_album or '(unknown)'}\n"
        f"Guessed year:   {guessed_year or '(unknown)'}\n"
        f"Folder has {folder_track_count} audio file(s){nested_note}"
        + track_section
        + acoustid_section
        + mb_section
        + "\n\n"
        "MATCHING RULES — apply in order:\n"
        "1. ARTIST + ALBUM match is required. Reject any candidate with a different artist or album title.\n"
        f"2. TRACK COUNT: folder has {folder_track_count} tracks used for matching. "
        "High confidence requires the candidate track count to match exactly; "
        "if track counts differ, confidence must be medium or low.\n"
        + (f"3. YEAR: folder year is {guessed_year}. Prefer candidates from {guessed_year} (±1 year acceptable).\n"
           if guessed_year else "3. YEAR: unknown — use earliest matching release.\n")
        + "4. COUNTRY: strongly prefer US (country=US). If no equally strong US candidate exists, prefer Worldwide (country=XW) before other countries.\n"
        "5. FORMAT: prefer CD or Digital Media. Reject vinyl (marked [VINYL]) unless no other option exists.\n"
        "6. CONFIDENCE rules:\n"
        "   - high:   artist, album, exact track count, year, country all match\n"
        "   - medium: artist + album match but year/country differ slightly; track count may differ only if explained\n"
        "   - low:    uncertain match or only partial name match\n\n"
        "Return a JSON object with these keys:\n"
        f"  candidate_index — 0-based index into the candidates list above (0 to {max(0, len(mb_candidates)-1)})\n"
        "                    Use -1 if no candidate matches. DO NOT invent an index.\n"
        "  album           — correct album title\n"
        "  albumartist     — correct artist name\n"
        "  year            — release year as integer, or null if unknown\n"
        "  label           — record label (empty string if unknown)\n"
        "  country         — release country code (US, GB, XW, etc.; empty string if unknown)\n"
        "  confidence      — high | medium | low\n"
        "  reason          — one sentence explaining your match and why you chose this pressing\n"
    )
    _folder_match_schema = {
        "type": "object",
        "properties": {
            "candidate_index": {"type": "integer"},
            "album":           {"type": "string"},
            "albumartist":     {"type": "string"},
            "year":            {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "label":           {"type": "string"},
            "country":         {"type": "string"},
            "confidence":      {"type": "string", "enum": ["high", "medium", "low"]},
            "reason":          {"type": "string"},
        },
        "required": ["candidate_index", "album", "albumartist", "year",
                     "label", "country", "confidence", "reason"],
        "additionalProperties": False,
    }
    _ai_model, _ai_endpoint = _ai_model_and_endpoint("gpt-4o", api_key)
    req_payload = json.dumps({
        "model": _ai_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name":   "folder_match",
                "strict": True,
                "schema": _folder_match_schema,
            },
        },
    }).encode()
    ai_unavailable_reason = "" if ai_available else "OPENAI_API_KEY not configured"
    sug: Optional[Dict[str, Any]] = None
    if ai_available:
        try:
            req = urllib.request.Request(
                _ai_endpoint,
                data=req_payload,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            )
            with provider_boundary.opened("ai", req, timeout=30) as r:
                data = json.loads(r.read())
            # Check for refusal
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            if msg.get("refusal"):
                ai_available = False
                ai_unavailable_reason = f"AI refusal: {msg['refusal'][:200]}"
            else:
                sug = _ai_reply_object(msg["content"])
        except Exception as exc:
            ai_available = False
            ai_unavailable_reason = _classify_openai_error(exc)

    if sug is None:
        # AI unavailable/failed -- fall back to the top-ranked MusicBrainz/
        # AcoustID candidate instead of returning ok=False. Folder evidence,
        # AcoustID fingerprinting, and MusicBrainz search above already ran
        # unconditionally, so this still completes the match.
        top = mb_candidates[0]
        top_score = float((top.get("_match_score") or {}).get("total", 0) or 0)
        sug = {
            "candidate_index": 0,
            "album": top.get("album", "") or guessed_album,
            "albumartist": top.get("artist", "") or guessed_artist,
            "year": int(top["year"]) if str(top.get("year", "")).isdigit() else None,
            "label": top.get("label", ""),
            "country": top.get("country", ""),
            "confidence": "medium" if top_score >= 0.75 else "low",
            "reason": f"Matched using MusicBrainz and AcoustID (AI unavailable: {ai_unavailable_reason}).",
        }

    try:
        selected_candidate, mb_id = _ai_bind_selected_release(sug, mb_candidates)
        selected_preflight = None
        if sug["mb_valid"]:
            selected_preflight = _run_ai_release_preflight(folder_path, mb_id, existing_album_id, wanted_tracks)
            _apply_ai_preflight_to_suggestion(sug, selected_preflight)
        _aa = (sug.get("albumartist") or "").strip()
        if _aa:
            sug["mb_artist_search_url"] = (
                "https://musicbrainz.org/search?"
                + urllib.parse.urlencode({"query": _aa, "type": "artist"}))
        # Backend identity gate: reject a candidate whose artist doesn't
        # match the folder's own evidence, independent of album title —
        # a matching album title must never rescue a wrong-artist candidate
        # (2026-07-16, Voyager/Vitalic fix: "same title, different artist"
        # was slipping through an earlier AND-based version of this check).
        sug["identity_validated"], identity_rejection_reason = _ai_artist_identity_verdict(
            selected_candidate, guessed_artist)
        sug["candidate_identity_error"] = identity_rejection_reason
        sug["ai_available"] = ai_available
        sug["ai_unavailable_reason"] = ai_unavailable_reason
        evidence = _ai_match_evidence_packet(
            "fresh_import",
            acoustid_status=acoustid_status,
            folder_path=folder_path,
            suggestion=sug,
            folder_evidence=ev,
            selected_candidate=selected_candidate,
            candidates=mb_candidates,
            preflight=selected_preflight,
        )
        sug["folder_signature"] = folder_signature
        sug["review_evidence"] = evidence
        return {
            "ok": True,
            "suggestion": sug,
            "mb_candidates": mb_candidates,
            "acoustid_candidates": acoustid_cands,
            "acoustid_release_hits": acoustid_release_hits,
            "evidence": evidence,
            "acoustid_unavailable": bool(acoustid_status),
            "acoustid_status": acoustid_status,
        }
    except Exception as exc:
        _app_logger.warning("AI folder suggestion failed: %s", type(exc).__name__)
        return {"ok": False, "error": "Could not generate suggestions."}


def _run_ai_matching_regressions() -> Dict[str, Any]:
    """Read-only regression checks for import matching heuristics."""
    cases: List[Dict[str, Any]] = []

    def _case(name: str, ok: bool, details: Optional[Dict[str, Any]] = None) -> None:
        cases.append({"name": name, "ok": bool(ok), "details": details or {}})

    wanted = [
        {"disc": 1, "track": 1, "title": "Life of the Party", "mb_trackid": "trk-life"},
        {"disc": 1, "track": 2, "title": "Come to Life", "mb_trackid": "trk-come"},
    ]
    exact = _slskd_file_wanted_match_score("01 - Life of the Party.flac", wanted)
    fuzzy = _slskd_file_wanted_match_score("Kanye West - Come To Life (Explicit).mp3", wanted)
    miss = _slskd_file_wanted_match_score("03 - We Don't Care.flac", wanted)
    _case("missing-track exact number/title match", exact.get("ok") and exact.get("score", 0) >= 0.98, exact)
    _case("missing-track fuzzy title match", fuzzy.get("ok") and fuzzy.get("score", 0) >= 0.86, fuzzy)
    _case("missing-track rejects unrelated file", not miss.get("ok"), miss)

    glued_ft = _best_album_track_match(
        {"title": "Light It Upft Pop Smoke", "path": ""},
        [{"disc": 1, "track": 1, "title": "Light It Up", "title_norm": _album_track_norm("Light It Up")}],
    )
    glued_feat = _best_album_track_match(
        {"title": "Malibufeat Polo G", "path": ""},
        [{"disc": 1, "track": 2, "title": "Malibu", "title_norm": _album_track_norm("Malibu")}],
    )
    _case("album matcher strips glued ft suffix", glued_ft.get("score", 0) >= 0.98, glued_ft)
    _case("album matcher strips glued feat suffix", glued_feat.get("score", 0) >= 0.98, glued_feat)

    oversized_pre = {
        "audio_count": 10,
        "expected": 77,
        "matches": 10,
        "artist_ok": True,
    }
    weak_pre = {
        "audio_count": 10,
        "expected": 77,
        "matches": 3,
        "artist_ok": True,
    }
    _case("oversized-release subset accepts complete source", _preflight_oversized_subset_complete(oversized_pre), oversized_pre)
    _case("oversized-release subset rejects weak source", not _preflight_oversized_subset_complete(weak_pre), weak_pre)
    _case(
        "preflight gate accepts clean partial oversized release",
        _preflight_tracklist_gate_ok(
            matches=8,
            min_required=12,
            artist_gate=True,
            too_many_extras=False,
            oversized_subset=_preflight_oversized_subset_complete(oversized_pre),
        ),
        oversized_pre,
    )
    _case(
        "preflight gate rejects weak oversized release",
        not _preflight_tracklist_gate_ok(
            matches=3,
            min_required=12,
            artist_gate=True,
            too_many_extras=False,
            oversized_subset=_preflight_oversized_subset_complete(weak_pre),
        ),
        weak_pre,
    )

    folder_ev = {
        "guessed_artist": "Prince",
        "guessed_album": "20Ten",
        "guessed_year": "2010",
        "folder_track_count": 10,
    }
    sized = _score_mb_release_candidate(folder_ev, {
        "artist": "Prince", "album": "20Ten", "year": "2010",
        "tracks": 10, "country": "US", "score": 95,
    })
    oversized = _score_mb_release_candidate(folder_ev, {
        "artist": "Prince", "album": "20Ten", "year": "2010",
        "tracks": 77, "country": "US", "score": 95,
    })
    _case(
        "candidate scorer prefers source-sized release",
        sized.get("total", 0) > oversized.get("total", 0),
        {"source_sized": sized, "oversized": oversized},
    )

    strong_pf = {"ok": True, "matches": 8, "expected": 10}
    weak_pf = {"ok": True, "matches": 7, "expected": 10}
    _case(
        "fresh-import medium requires configured preflight ratio",
        _ai_auto_import_allowed("fresh_import", "medium", strong_pf, True, "x")
        and not _ai_auto_import_allowed("fresh_import", "medium", weak_pf, True, "x"),
        {
            "strong_ratio": _preflight_match_ratio(strong_pf),
            "weak_ratio": _preflight_match_ratio(weak_pf),
            "thresholds": _ai_thresholds_for("fresh_import"),
        },
    )
    _case(
        "light-confirm threshold is separate from fresh import",
        _ai_thresholds_for("light_confirm")["auto_confidence"] == _AI_REPAIR_MIN_CONF,
        {"thresholds": _ai_thresholds_for("light_confirm")},
    )

    ok = all(c["ok"] for c in cases)
    return {"ok": ok, "case_count": len(cases), "cases": cases}


# Wave 26 correction: this is Web Manager application state (which batches
# are running, AI review decisions, suggestion cache) -- never authoritative
# Beets library/media state -- so it belongs under WEB_MANAGER_DATA_DIR
# (/web-manager-data), the root this container actually owns and creates
# (see Dockerfile: only /web-manager-data is mkdir'd/chowned/declared as a
# VOLUME; the image runs as non-root USER beets). The previous default,
# /config/ai_batch_jobs, is the Beets ENGINE's own config mount -- it does
# not exist in the beets-web-manager container in either documented
# two-service compose topology, so AiBatchStateStore's constructor-time
# `self.db_path.parent.mkdir(parents=True, exist_ok=True)` raised
# PermissionError creating /config itself at MODULE IMPORT time, before
# Waitress/Flask ever bound a port -- the container never became healthy.
_AI_BATCH_STATE_DIR = Path(os.environ.get("AI_BATCH_STATE_DIR", str(WEB_MANAGER_DATA_DIR / "ai_batch_jobs")))


_AI_BATCH_AI_TIMEOUT = max(30, int(os.environ.get("AI_BATCH_AI_TIMEOUT", "180") or "180"))


_ai_batch_control_lock = threading.Lock()


_ai_batch_controls: Dict[str, Dict[str, Any]] = {}


_AI_BATCH_WORKER_MISSING = object()


def _ai_batch_reserve_worker(batch_job_id: str) -> bool:
    """Atomically claim the right to start a worker for batch_job_id.

    Returns True if the caller may proceed to call jobs.start_python(); False
    if another worker is already reserved-starting or active for this batch.
    On True, the caller owns the entry and must eventually call either
    _ai_batch_promote_worker (handing ownership to the worker thread, which
    then owns the eventual _ai_batch_release_worker call) or
    _ai_batch_release_worker(batch_job_id, expected=None) itself if startup
    fails before a worker thread can take ownership."""
    with _ai_batch_worker_lock:
        if batch_job_id in _ai_batch_active_workers:
            return False
        _ai_batch_active_workers[batch_job_id] = None
        return True


def _ai_batch_promote_worker(batch_job_id: str, job_id: str) -> bool:
    """Atomically move a reservation from "startup reserved" to "active with
    job_id", once jobs.start_python() has returned and the job_id
    association has been durably persisted. Must happen before the worker
    thread is unblocked to do real work. Returns False if the entry is no
    longer present (defensive; should not happen in normal operation since
    only the reserving caller promotes its own reservation)."""
    with _ai_batch_worker_lock:
        if batch_job_id not in _ai_batch_active_workers:
            return False
        _ai_batch_active_workers[batch_job_id] = job_id
        return True


#: The qBittorrent batch that last claimed the qBittorrent slot. It holds the
#: slot exactly while its worker is registered, so no release is needed.
_ai_batch_qbit_slot: Dict[str, str] = {}


def _ai_batch_claim_qbit_slot(batch_job_id: str) -> str:
    """Claim the one qBittorrent batch slot for an already-reserved
    ``batch_job_id``; returns "" on success, else the batch holding it.
    Every batch stages a unit into the same per-unit stage (and cleans it),
    so two qBittorrent batches must never run at once. Atomic with
    ``_ai_batch_reserve_worker``: both reserve first, so one claim sees the other."""
    with _ai_batch_worker_lock:
        owner = _ai_batch_qbit_slot.get("batch_job_id", "")
        if owner and owner != batch_job_id and owner in _ai_batch_active_workers:
            return owner
        _ai_batch_qbit_slot["batch_job_id"] = batch_job_id
        return ""


def _ai_batch_release_worker(batch_job_id: str, expected: Optional[str]) -> None:
    """Release batch_job_id's registry entry, but only if it still equals
    `expected` -- an ownership check so a stale worker's cleanup (e.g. an old
    job_id from a previous, already-superseded reservation) can never remove
    a newer worker's registration. Pass expected=None to release an
    unpromoted startup reservation (a failed start); pass the real job_id to
    release a promoted, completed/failed worker."""
    with _ai_batch_worker_lock:
        if _ai_batch_active_workers.get(batch_job_id, _AI_BATCH_WORKER_MISSING) == expected:
            _ai_batch_active_workers.pop(batch_job_id, None)


def _ai_batch_active_worker_job_id(batch_job_id: str) -> str:
    """Return the promoted job_id for batch_job_id, or "" if no worker is
    registered at all, or if a worker is startup-reserved but not yet
    promoted (job_id not allocated yet)."""
    if not batch_job_id:
        return ""
    with _ai_batch_worker_lock:
        return _ai_batch_active_workers.get(batch_job_id) or ""


def _ai_batch_release_worker_any(batch_job_id: str, owned_job_id: str) -> None:
    """Release batch_job_id's registry entry regardless of which startup
    outcome actually applies to this worker: tries the promoted-token
    release first (the common case, once _ai_batch_promote_worker
    succeeded), then the unpromoted-reservation release (startup aborted,
    timed out, or failed before promotion). Both calls are the same
    ownership-safe compare-and-pop as _ai_batch_release_worker -- at most
    one of the two expected values can ever match the live registry entry
    for this batch_job_id at a given moment (reservation is exclusive, so
    no other caller's entry can be sitting in between), so trying both in
    sequence is safe and idempotent regardless of outcome, without needing
    a separate mutable "was this promoted" flag shared between threads."""
    if owned_job_id:
        _ai_batch_release_worker(batch_job_id, expected=owned_job_id)
    _ai_batch_release_worker(batch_job_id, expected=None)


class _AiBatchStartupAbortedError(Exception):
    """Raised inside the AI batch worker wrapper (_do, in
    _start_ai_batch_job) when the startup handoff was never validly
    completed -- the handoff wait timed out, _start_ai_batch_job explicitly
    aborted after the worker thread was already spawned, no job_id was
    ever assigned, or the active-worker registry does not (yet, or no
    longer) show this worker's own job_id as promoted. In every such case
    the worker must exit without calling _run_ai_batch_import: there was
    no durable, registry-confirmed authorization to do real batch work.
    Caught by the wrapper's own try/finally; PythonJob._run's existing
    exception handling records this as a normal job failure (a concise
    message in the job log, not a traceback) -- never as successful batch
    processing."""


def _ai_batch_validate_worker_handoff(
    batch_job_id: str, owned_job_id: str, *, signaled: bool, aborted: bool,
) -> None:
    """Raise _AiBatchStartupAbortedError unless every part of the startup
    handoff was validly completed. Extracted from the worker wrapper (_do,
    in _start_ai_batch_job) as a small, directly unit-testable function --
    exercising the handoff-timeout and startup-abort paths behaviorally
    would otherwise require either a real 10-second wait on
    threading.Event.wait's timeout, or patching internals of a closure that
    isn't otherwise reachable from outside _start_ai_batch_job. Not pure:
    it reads live process-local active-worker registry state
    (_ai_batch_active_worker_job_id) to confirm ownership.

    Does not use timing or the mere presence of owned_job_id as proof that
    startup succeeded: `signaled` must be the actual return value of
    handoff_ready.wait(...) (True only when _start_ai_batch_job explicitly
    signaled a decision, never inferred from a timeout), and ownership is
    confirmed by re-reading the live active-worker registry rather than
    trusting owned_job_id's mere presence (which is set well before
    promotion is attempted, and stays set even if promotion later fails)."""
    if not signaled:
        # _start_ai_batch_job never completed a handoff decision within the
        # bound (e.g. its own thread died unexpectedly mid-startup) -- do
        # not assume success from silence.
        raise _AiBatchStartupAbortedError("AI batch startup handoff timed out")
    if aborted:
        raise _AiBatchStartupAbortedError("AI batch startup was aborted")
    if not owned_job_id:
        raise _AiBatchStartupAbortedError("AI batch startup has no job ID")
    if _ai_batch_active_worker_job_id(batch_job_id) != owned_job_id:
        raise _AiBatchStartupAbortedError("AI batch worker ownership was not promoted")


_AI_BATCH_MAX_FOLDER_RETRIES = 3


def _ai_batch_folder_id(source_folder: str) -> str:
    raw = _s(source_folder).strip().replace("\\", "/").rstrip("/")
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _ai_batch_state_file(batch_job_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", _s(batch_job_id).strip()) or "unknown"
    return _AI_BATCH_STATE_DIR / f"{safe}.json"


def _ai_batch_json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _ai_batch_json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_ai_batch_json_safe(v) for v in value]
    if isinstance(value, tuple):
        return [_ai_batch_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return _s(value)


def _ai_batch_persist_job_association(batch_job_id: str, job_id: str) -> None:
    with _ai_batch_state_lock:
        state = _ai_batch_load_state(batch_job_id) or _ai_batch_initial_state(batch_job_id, "")
        state["job_id"] = job_id
        state["batch_job_id"] = batch_job_id
        _ai_batch_write_state(state)


def _ai_batch_load_state(identifier: str) -> Optional[Dict[str, Any]]:
    ident = _s(identifier).strip()
    if not ident:
        return None
    with _ai_batch_state_lock:
        return _get_ai_batch_store().get_batch_state(ident)


def _ai_batch_latest_state() -> Optional[Dict[str, Any]]:
    states = _get_ai_batch_store().list_batch_states()
    return states[0] if states else None


def _ai_batch_find_state(ident: str) -> Optional[Dict[str, Any]]:
    ident = _s(ident).strip()
    if not ident:
        return None
    return _get_ai_batch_store().get_batch_state(ident)


def _ai_batch_control(batch_job_id: str) -> Dict[str, Any]:
    with _ai_batch_control_lock:
        control = _ai_batch_controls.setdefault(batch_job_id, {})
        control.setdefault("pause", False)
        control.setdefault("skip_current", False)
        control.setdefault("skip_folder_ids", set())
        return control


def _ai_batch_initial_state(batch_job_id: str, source_path: str, job_id: str = "") -> Dict[str, Any]:
    now = time.time()
    return {
        "batch_job_id": batch_job_id,
        "job_id": job_id,
        "source_path": source_path,
        "status": "queued",
        "current_step": "queued",
        "total_folders_found": 0,
        "folders_processed": 0,
        "folders_queued": 0,
        "folders_running": 0,
        "folders_completed": 0,
        "folders_failed": 0,
        "folders_skipped": 0,
        "heartbeat_at": now,
        "started_at": now,
        "updated_at": now,
        "completed_at": None,
        "current_folder_names": [],
        "last_completed_folder": "",
        "last_failed_folder": "",
        "last_failed_reason": "",
        "last_error": "",
        "retry_count": 0,
        "ai_max_parallel": _AI_BATCH_MAX_AI_WORKERS,
        "ai_timeout_seconds": _AI_BATCH_AI_TIMEOUT,
        "folder_states": {},
    }


def _ai_batch_discover_units(root: str, log: Optional[List[str]] = None,
                             unreadable: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """INVARIANT D: the import units under a validated scan root, as
    ``[{"path", "layout"}]`` sorted by path. Shared by the batch
    (``_ai_batch_find_audio_dirs``) and the import preview, so both always
    agree. ``layout`` is ``backend.matching.edition_layout.classify_unit``
    for the unit; a non-empty ``layout["conflict"]`` is what Stage 1 refuses
    it as (``mixed_editions`` / ``ambiguous_layout``) and sends to Review.

    - Units never overlap: a unit holds every file below it, and no folder
      below a unit is another unit.
    - A folder where more than one grouping is plausible (medium or format
      subfolders, those next to other subfolders, loose audio next to
      subfolders) is ONE unit, never split and never dropped.
    - A lone ``CD 1`` / ``Tape 2`` / ``FLAC`` subfolder with nothing else
      beside it is its own unit; an artist folder (only plain album
      subfolders) is not a unit, each album is.
    - A folder the import checks refuse as a folder (an approved root such as
      Downloads) is never a unit: its loose files are logged and left in
      place, and its subfolders are decided on their own.

    A local walk: Web Manager mounts the downloads root. Hidden folders and
    links are never followed; a linked file or folder counts as content of its
    folder, so that folder is a unit Stage 1 refuses as ``symlinked_audio``,
    and each link is logged by name (QA-N4). A folder the walk cannot read is
    logged and appended to ``unreadable``. An app-managed download folder
    (playlist/acquisition output) nested under the scan root is logged and
    skipped: its own workflow imports it."""
    base, err = _resolve_import_scan_root(root)  # callers check too; stored state is untrusted
    if err or base is None:
        raise RuntimeError(f"Import source folder refused: {err}")
    if not base.is_dir():
        raise RuntimeError(f"Import source folder not found: {root}")
    return _ai_batch_walk_units(base, log, unreadable)


def _ai_batch_walk_units(base: Path, log: Optional[List[str]] = None,
                         unreadable: Optional[List[str]] = None,
                         budget: Optional[WalkBudget] = None) -> List[Dict[str, Any]]:
    """Walk an ALREADY VALIDATED folder (``_ai_batch_discover_units`` checks a
    batch scan root; the import preview checks its own source path, which
    may be the music library) and classify it into INVARIANT D units.

    A walk that did not finish (S3: the folder changed or became a link
    during it; S4: ``budget`` reached) yields no units: ``base`` is
    reported unreadable and nothing is guessed. The preview passes a budget;
    the batch job walks its whole scan root."""
    skipped_unreadable = unreadable if unreadable is not None else []

    def _on_walk_error(exc: OSError) -> None:
        skipped_unreadable.append(str(exc.filename))
        if log is not None:
            log.append(f"folder not readable, skipped: {exc.filename} ({type(exc).__name__})")

    # Scanning inside an app-managed root on purpose walks it normally. The
    # app's private roots stay out of a user scan even without ownership proof
    # (#566): skipping moves nothing.
    skip_managed = not (_app_managed_download_path(base) or _in_app_private_root(base))

    def prune(path: Path) -> bool:
        if skip_managed and (_app_managed_download_path(path) or _in_app_private_root(path)):
            if log is not None:
                log.append(f"app-managed download folder skipped: {path}")
            return True
        return False

    linked: List[Path] = []
    tree = audio_tree(base, _on_walk_error, prune, linked, budget)
    if tree.incomplete:
        too_large = bool(budget is not None and budget.incomplete)
        why = ("it holds more than the scan limit of files and folders, or took too long to read"
               if too_large else "it could not be read completely, or it changed during the scan")
        if log is not None:
            log.append(f"ERROR: folder not checked completely ({why}); nothing imported from it: {base}")
        raise ScanRootUnreadable(f"The folder {base} was not checked completely ({why}), so nothing was "
                                 "queued.", too_large=too_large, covered=budget.seen if budget else 0)
    for p in linked:
        if log is not None:
            log.append(f"symlink not followed, never imported: {p}")
    return _ai_batch_units_from_tree(tree, base, log)


class ScanRootUnreadable(RuntimeError):
    """#894 F4/F6: a scan root that could not be walked completely (its top
    folder cannot be listed or changed during the walk, the walk budget ran
    out, or the approved roots could not be checked). The batch fails with
    this message and the preview reports it: never "ok" with 0 folders."""

    def __init__(self, message: str, *, too_large: bool = False, covered: int = 0):
        super().__init__(message)
        self.too_large, self.covered = too_large, covered


def _ai_batch_units_from_tree(tree: Dict[Path, Tuple[int, List[str]]], base: Path,
                              log: Optional[List[str]] = None,
                              extra_roots: Any = ()) -> List[Dict[str, Any]]:
    """INVARIANT D units of an ``import_identity.audio_tree`` below ``base``:
    the ONE classification every source uses (the local walk, the qBittorrent
    source over its torrent-owned files, the import preview), so they always
    agree. Top-down, a folder ``classify_unit`` calls a unit is one (it holds
    everything below it); otherwise its subfolders are decided on their own.

    Approved roots are discovery boundaries (F2/F3): a folder that is, or
    holds below it, an approved root (``_import_review_cleanup_roots`` plus
    ``extra_roots``) is never a unit, and neither is a folder the import
    checks refuse as a folder. Their loose files are logged and left in
    place; their subfolders are decided on their own. "Is or holds a root"
    is decided by folder identity (S1, ``import_root_guard``), built once.

    B1: a folder with an unreadable subfolder (``tree.unreadable``) is the
    unit, whatever its layout, so Stage 1 refuses it as
    ``unverifiable_folder`` instead of importing the readable part alone.

    Each unit carries ``validated``: it passed the source-folder checks
    here, so ``_ai_batch_unit_refusal`` need not repeat them (N-d)."""
    try:
        guard = import_root_guard(allow_music=True, extra_roots=extra_roots)
    except OSError as exc:
        if log is not None:
            log.append(f"ERROR: approved roots could not be checked, nothing imported ({type(exc).__name__})")
        raise ScanRootUnreadable(f"The approved import folders could not be checked ({type(exc).__name__}), "
                                 "so nothing was queued.") from exc
    blocked = getattr(tree, "unreadable", set())
    sibling_cache: Dict[Path, Any] = {}  # one scan per parent folder (#894 QA F3)
    tag_budget = WalkBudget()  # every disc-set tag read of this discovery (#894 N4)
    totals = tree_totals(tree)
    units: List[Dict[str, Any]] = []
    stack = [base]
    while stack:
        d = stack.pop()
        if d not in tree:
            continue
        loose, kids = tree[d]
        layout = tree_layout(tree, d, totals)
        if d in blocked:
            continue  # unreadable itself: logged and counted, never a unit
        if any(d / k in blocked for k in kids):
            layout = {**layout, "action": "unit"}
        if layout["action"] == "none":
            continue
        if layout["action"] == "unit":
            # One check per unit (N-d): the resolver also refuses a folder that
            # is or holds an approved root, by identity (S1).
            _ok, refused = _resolve_import_review_source_path(str(d), allow_music=True, expected_type="dir",
                                                              guard=guard)
            if not refused:
                # N-h: one disc, medium or format folder whose siblings on disk
                # are the other parts (a torrent owning only "CD1", or discs
                # loose in a root). Stage 1 refuses it; the preview shows it.
                if not layout.get("conflict") and sibling_media_folders(d, sibling_cache):
                    layout = {**layout, "conflict": "mixed_editions", "mixed": True,
                              "reason": SIBLING_MEDIA_REASON}
                # #894 F2: a multi-disc set is one album only when its tags
                # agree (as Stage 1 checks again), so the preview says so too.
                if not layout.get("conflict") and layout.get("verify"):
                    refused_set = verify_disc_set(d, layout, tag_budget)
                    if refused_set:
                        layout = {**layout, "conflict": "ambiguous_layout", "mixed": True,
                                  "reason": refused_set}
                units.append({"path": str(d), "layout": layout, "validated": True})
                continue
            if loose and log is not None:
                log.append(f"folder left in place (not importable as a folder: {refused}): {d}")
        stack.extend(d / k for k in kids if totals.get(d / k, 0))
    return sorted(units, key=lambda u: u["path"])


def _ai_batch_find_audio_dirs(root: str, log: Optional[List[str]] = None,
                              unreadable: Optional[List[str]] = None) -> List[str]:
    """The batch's album folders (F1): the INVARIANT D units of
    ``_ai_batch_discover_units``, minus the ones the per-folder checks skip
    (``_ai_batch_unit_refusal``, logged). A unit with a layout conflict is
    kept: Stage 1 refuses it and sends it to Review."""
    return [u["path"] for u in _ai_batch_discover_units(root, log, unreadable)
            if not _ai_batch_unit_refusal(u["path"], log, validated=u.get("validated", False))]


def _ai_batch_unit_refusal(folder: str, log: Optional[List[str]] = None, validated: bool = False) -> str:
    """Reason code when a discovered album folder must not be queued, else "".
    Shared by the local walk, the qBittorrent source and the import preview.
    ``validated``: discovery already ran the source-folder checks (N-d)."""
    err = None
    if not validated:
        _ok, err = _resolve_import_review_source_path(folder, allow_music=True, expected_type="dir")
    if err:
        if log is not None:
            log.append(f"folder left in place (not importable as a folder: {err}): {folder}")
        return "protected_location"
    # HOOK(music-identity): a discovered folder with a recovery carrier
    # (backend.recovery_carrier.load_for_folder) is a single-track recovery
    # for a KNOWN album, not an unknown new-album. Its canonical identity
    # (existing album + canonical mb_releasegroupid) comes from the carrier
    # store, never re-derived from the folder name (ADR-0002, Phase-1 root
    # cause). The generic new-album batch must not import it as a new
    # album; its own guarded recovery workflow owns it (carrier-driven),
    # so it is consumed here and left out of the new-album scan.
    carrier = None
    try:
        from backend import recovery_carrier
        carrier = recovery_carrier.load_for_folder(folder)
    except Exception:
        carrier = None
    if carrier and _s(carrier.get("mb_releasegroupid")).strip():
        if log is not None:
            log.append(
                "recovery carrier folder skipped (single-track recovery for "
                f"album_id {int(carrier.get('existing_album_id') or 0)}, "
                f"Release Group {_s(carrier.get('mb_releasegroupid'))}); "
                f"handled by the missing-track recovery workflow, not re-imported "
                f"as a new album: {folder}"
            )
        return "recovery_carrier"
    return ""


class QbitSourceUnverified(RuntimeError):
    """The qBittorrent inventory could not be read or trusted. The batch fails
    closed: no folder states, and never a filesystem walk instead."""


_QBIT_SOURCE_SAMPLES_PER_REASON = 20


def _qbit_rel_name_unsafe(name: Any) -> bool:
    """A torrent-relative file name that could point outside its torrent:
    blank, NUL, absolute (POSIX, UNC or drive letter) or a ``..`` part."""
    text = _s(name).replace("\\", "/")
    return (not text.strip() or "\x00" in text or text.startswith("/")
            or bool(re.match(r"^[A-Za-z]:", text)) or ".." in text.split("/"))


def _qbit_source_roots() -> List[str]:
    """Torrent/downloads roots in both their configured and resolved form."""
    roots: List[str] = []
    for r in (TORRENT_SOURCE_ROOTS or DOWNLOADS_ALLOWED_ROOTS):
        for form in (os.path.abspath(str(r)), os.path.realpath(str(r))):
            if form not in roots:
                roots.append(form)
    return roots


def _qbit_source_dir_reason(d: str, roots: List[str]) -> tuple:
    """``(root, reason)`` for a torrent file's folder; reason is "" when files
    there may be imported: under a torrent/downloads root (also once
    resolved), no link between the root and it, not in the library and not
    app-managed. Used at discovery and again right before processing (F2)."""
    root = next((r for r in roots if d == r or d.startswith(r.rstrip(os.sep) + os.sep)), "")
    if not root:
        return "", "outside_allowed_root"
    # Library first (resolved): a link into the library is protected_location.
    if _path_is_under(Path(d), MUSIC_ROOT):
        return root, "protected_location"
    p = Path(d)
    while str(p) != root and len(str(p)) > len(root):
        if p.is_symlink() or os.path.isjunction(p):
            return root, "symlink"
        p = p.parent
    real, real_root = os.path.realpath(d), os.path.realpath(root)
    if real != real_root and not real.startswith(real_root.rstrip(os.sep) + os.sep):
        return root, "symlink"
    if _app_managed_download_path(Path(d)) or _in_app_private_root(Path(d)):
        return root, "app_managed"
    return root, ""


def _ai_batch_qbit_units(inventory, log: List[str], cancel_event=None,
                         file_ids: Optional[Dict[str, Dict[str, list]]] = None):
    """``(units, report)`` from a qBittorrent inventory (``(torrent, files)``
    pairs, see ``acquisition_service.qbit_import_inventory``): ``units`` maps
    an album folder to the torrent-owned audio in it (names relative to the
    folder), ``report`` counts every file left out by reason. Only files
    qBittorrent reports complete and selected, that exist as regular files
    under a torrent/downloads root (no link below the root), are non-empty
    audio, not app-managed, not in the library, and not already taken by an
    earlier torrent (same device+inode; torrents in hash order) are kept. Reads
    only lstat; no directory is listed. ``file_ids``, when given, receives
    each unit's ``{relative name: [st_dev, st_ino, st_size]}`` from that
    lstat, re-checked when the unit is processed (F2). The units are the
    INVARIANT D units (``_ai_batch_units_from_tree``) of the tree those files
    form, the rule of the local walk; dot-named files and folders are left
    out (``hidden``), as on the local walk."""
    roots = _qbit_source_roots()
    counts: Dict[str, int] = {}
    samples: List[Dict[str, str]] = []
    report: Dict[str, Any] = {"source": "qbittorrent", "torrents": 0, "torrents_complete": 0,
                              "audio_files": 0, "ownership_verified": 0, "eligible_files": 0,
                              "units": 0, "exclusions": counts, "exclusion_samples": samples}

    def exclude(reason: str, path: str, torrent: str) -> None:
        counts[reason] = counts.get(reason, 0) + 1
        if counts[reason] <= _QBIT_SOURCE_SAMPLES_PER_REASON:
            samples.append({"reason": reason, "path": path, "torrent": torrent})

    dir_cache: Dict[str, tuple] = {}

    def dir_info(d: str) -> tuple:
        """(root, reason) for a file's folder; reason "" when files there may be kept."""
        hit = dir_cache.get(d)
        if hit is None:
            hit = dir_cache[d] = _qbit_source_dir_reason(d, roots)
        return hit

    seen: set = set()
    found: Dict[str, List[str]] = {}
    owned: Dict[str, list] = {}
    for torrent, files in inventory:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        report["torrents"] += 1
        tname = _s(torrent.get("name"))[:200]
        if files is None:
            exclude("incomplete_torrent", "", tname)
            continue
        report["torrents_complete"] += 1
        for row in files:
            name = _s(row.get("name"))
            if _qbit_rel_name_unsafe(name):
                exclude("unsafe_path", name[:300], tname)
                continue
            if Path(name).suffix.lower() not in AUDIO_EXT:
                counts["not_audio"] = counts.get("not_audio", 0) + 1
                continue
            report["audio_files"] += 1
            try:
                priority = int(row.get("priority") if row.get("priority") is not None else 1)
                progress = float(row.get("progress") or 0)
            except (TypeError, ValueError):
                exclude("unsafe_path", name[:300], tname)
                continue
            if priority == 0:
                exclude("not_selected", name[:300], tname)
                continue
            if progress < 1:
                exclude("incomplete_torrent", name[:300], tname)
                continue
            chosen = None
            reason = "missing"
            outside = True
            for raw in row.get("paths") or []:
                raw = _s(raw)
                if "\x00" in raw or ".." in Path(raw).parts or not os.path.isabs(raw):
                    reason = "unsafe_path"
                    break
                path = os.path.abspath(raw)
                root, dreason = dir_info(os.path.dirname(path))
                if dreason == "outside_allowed_root":
                    continue
                outside = False
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                chosen = (path, st, root, dreason)
                break
            if chosen is None:
                if reason != "unsafe_path" and outside and row.get("paths"):
                    reason = "outside_allowed_root"
                exclude(reason, name[:300], tname)
                continue
            path, st, root, dreason = chosen
            if dreason:
                exclude(dreason, path, tname)
                continue
            if stat.S_ISLNK(st.st_mode):
                exclude("symlink", path, tname)
                continue
            if not stat.S_ISREG(st.st_mode):
                exclude("unsafe_path", path, tname)
                continue
            report["ownership_verified"] += 1
            if st.st_size <= 0:
                exclude("empty_file", path, tname)
                continue
            key = (st.st_dev, st.st_ino)
            if key in seen:
                exclude("duplicate", path, tname)
                continue
            seen.add(key)
            if any(is_hidden_entry(part) for part in Path(path).relative_to(root).parts):
                exclude("hidden", path, tname)  # F4: Beets skips dot-entries too
                continue
            owned.setdefault(root, []).append((path, [st.st_dev, st.st_ino, st.st_size], tname))
    # F1 / INVARIANT D: the units come from the SAME classification as the
    # local walk, over the tree of torrent-owned files only.
    for root, files in owned.items():
        tree: Dict[Path, Tuple[int, List[str]]] = {}
        known: set = set()  # N-d: folders already linked to their parent
        for path, _ident, _t in files:
            folder = Path(path).parent
            chain = [folder] + [a for a in folder.parents if a == Path(root) or Path(root) in a.parents]
            for child, parent in zip(chain, chain[1:]):
                if child in known:
                    break  # its ancestors are linked already
                known.add(child)
                tree.setdefault(parent, (0, []))[1].append(child.name)
            loose, kids = tree.setdefault(folder, (0, []))
            tree[folder] = (loose + 1, kids)
        unit_paths = {Path(u["path"]) for u in _ai_batch_units_from_tree(tree, Path(root), log, roots)}
        for path, ident, tname in files:
            unit = next((u for u in Path(path).parents if u in unit_paths), None)
            if unit is None:
                exclude("protected_location", path, tname)  # loose in a root, or in a folder holding one
                continue
            found.setdefault(str(unit), []).append((path, ident))
    units: Dict[str, List[str]] = {}
    for unit in sorted(found):
        entries = found.pop(unit)
        refusal = _ai_batch_unit_refusal(unit, log, validated=True)  # validated by discovery
        if refusal:
            for path, _ident in entries:
                exclude(refusal, path, "")
            continue
        rels = {Path(p).relative_to(unit).as_posix(): ident for p, ident in entries}
        units[unit] = sorted(rels)
        if file_ids is not None:
            file_ids[unit] = rels
        report["eligible_files"] += len(entries)
    report["units"] = len(units)
    audio = report["audio_files"]
    report["ownership_verified_pct"] = round(100.0 * report["ownership_verified"] / audio, 1) if audio else 0.0
    return units, report


def _ai_batch_source_summary_line(report: Dict[str, Any]) -> str:
    counts = report.get("exclusions") or {}
    if report.get("source") == "local":
        return (f"source summary: source=local discovered={report.get('units', 0)} queued={report.get('units', 0)}"
                + (f" unreadable={counts['unreadable']}" if counts.get("unreadable") else ""))
    other = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())
                      if k not in {"app_managed", "duplicate", "missing"})
    return (f"source summary: source={report.get('source')} torrents={report.get('torrents', 0)} "
            f"ownership_verified={report.get('ownership_verified_pct', 0.0)}% "
            f"discovered={report.get('audio_files', 0)} eligible={report.get('eligible_files', 0)} "
            f"excluded_app_managed={counts.get('app_managed', 0)} "
            f"excluded_duplicates={counts.get('duplicate', 0)} missing={counts.get('missing', 0)} "
            f"queued={report.get('units', 0)} "
            f"filter={','.join(f'{k}:{v}' for k, v in sorted((report.get('filter') or {}).items())) or 'all'}"
            + (f"; other exclusions: {other}" if other else ""))


def _ai_batch_already_in_library(folder_path: str) -> bool:
    """True when library items already live under this folder (a folder inside
    the music root). ``resolve_folder_to_albums`` returns the album ids."""
    try:
        return bool(composite_workflows.resolve_folder_to_albums(folder_path))
    except BeetsUnavailableError:
        raise
    except Exception:
        return False


def _ai_batch_albums_present(album_ids: List[Any]) -> bool:
    """True when at least one of these album ids is still a library album
    (ARCH-033 N1). A folder Beets already imported (albums moved out of the
    source folder, so ``_ai_batch_already_in_library`` no longer sees them)
    must not be re-imported on retry merely because its Review row could not
    be written."""
    for aid in album_ids:
        try:
            if composite_workflows.get_album(int(aid)):
                return True
        except BeetsUnavailableError:
            raise
        except Exception:
            continue
    return False


class _QbitUnitGone(Exception):
    """None of a qBittorrent unit's files is left in its folder."""


class _QbitSourceChanged(Exception):
    """A qBittorrent unit's source is not the one discovery verified (F2), or
    changed while it was imported (B3). ``code`` is the reason code stored
    on the folder: ``source_unsafe`` (now behind a link, outside the torrent
    roots, in the library or app-managed), ``source_changed`` (another file
    or another size than at discovery) or ``source_modified_during_import``.
    The unit is never imported from, reviewed or retried."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def _qbit_source_file_record(path: str, expected: Any, *, with_hash: bool) -> Dict[str, Any]:
    """Open one torrent file without following a link and return its
    ``dev/ino/size/mtime_ns`` (and ``sha256`` when asked) from the open
    descriptor, after checking it is still the regular file discovery saw
    (same ``[dev, ino, size]``). Where the platform has no O_NOFOLLOW
    (Windows) it lstats, opens and compares the two identities, and fails
    closed when the platform reports no inode. A missing file raises
    FileNotFoundError; anything else wrong raises _QbitSourceChanged."""
    name = os.path.basename(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        before = None if nofollow else os.lstat(path)
        if before is not None and not stat.S_ISREG(before.st_mode):
            raise _QbitSourceChanged("source_unsafe", f"{name} is no longer a regular file (link or other)")
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as ex:
        if os.path.islink(path):
            raise _QbitSourceChanged("source_unsafe", f"{name} is now a symbolic link") from ex
        raise _QbitSourceChanged("source_changed", f"{name} could not be opened ({type(ex).__name__})") from ex
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _QbitSourceChanged("source_unsafe", f"{name} is no longer a regular file")
        if not st.st_ino or (before is not None and (before.st_dev, before.st_ino) != (st.st_dev, st.st_ino)):
            raise _QbitSourceChanged("source_changed", f"{name}: file identity cannot be verified here")
        try:
            same = [int(v) for v in expected] == [st.st_dev, st.st_ino, st.st_size]
        except (TypeError, ValueError):
            same = False
        if not same:
            raise _QbitSourceChanged("source_changed", f"{name} is not the file discovery saw (replaced or resized)")
        rec: Dict[str, Any] = {"dev": st.st_dev, "ino": st.st_ino, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
        if with_hash:
            h = hashlib.sha256()
            while chunk := os.read(fd, 1 << 20):
                h.update(chunk)
            rec["sha256"] = h.hexdigest()
        return rec
    finally:
        os.close(fd)


def _qbit_source_changes(folder: str, records: Dict[str, Dict[str, Any]]) -> List[str]:
    """Torrent files whose sha256, inode, size or mtime differ from
    ``records`` (taken right before the import), or that are gone (B3)."""
    changed: List[str] = []
    for rel, rec in records.items():
        try:
            now = _qbit_source_file_record(os.path.join(folder, *rel.split("/")),
                                           [rec["dev"], rec["ino"], rec["size"]], with_hash=True)
        except (OSError, _QbitSourceChanged):
            changed.append(rel)
            continue
        if now != rec:
            changed.append(rel)
    return changed


def _sha256_file(path: Any) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _ai_batch_tree_entries(root: str) -> set:
    """Every non-directory entry under ``root`` (symlinked dirs included, never
    followed) as a ``/``-joined relative name. An unreadable subfolder raises,
    so an unlisted file can never hide behind it."""
    out: set = set()

    def fail(err):
        raise err

    for dirpath, dirnames, filenames in os.walk(root, onerror=fail):
        rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
        prefix = "" if rel == "." else rel + "/"
        out.update(prefix + n for n in filenames)
        out.update(prefix + d for d in dirnames if os.path.islink(os.path.join(dirpath, d)))
    return out


def _ai_batch_qbit_stage_prefix(fid: str) -> str:
    """The stage-name prefix of one qBittorrent unit (its folder id), the same
    in every batch."""
    return hashlib.sha256(f"qbit-unit\0{fid}".encode("utf-8")).hexdigest()[:16]


def _ai_batch_qbit_stage_dirs(fid: str) -> List[str]:
    """This unit's staged copies under ``_beets_missing_import`` (links never
    followed or listed)."""
    prefix = _ai_batch_qbit_stage_prefix(fid) + "-"
    try:
        root = validated_downloads_root() / "_beets_missing_import"
        # A linked stage root would list (and let cleanup remove) folders
        # outside the downloads root: none are ours then.
        if root.is_symlink() or os.path.isjunction(root):
            return []
        with os.scandir(root) as entries:
            return sorted(e.path for e in entries
                          if e.name.startswith(prefix) and e.is_dir(follow_symlinks=False))
    except (OSError, ValueError, RuntimeError):
        return []


def _ai_batch_qbit_stage_in_review(fid: str) -> bool:
    return any(_pending_review_has_path(d) for d in _ai_batch_qbit_stage_dirs(fid))


def _ai_batch_qbit_stage_cleanup(fid: str, stage_cleanup, log: list) -> None:
    """Remove this unit's staged copies through the app's staging cleanup
    (``import_service._delete_staged_import_folder``, injected: a higher
    layer), which keeps any copy a Review row points at and any copy whose
    Review state cannot be read. The torrent's own files are never touched."""
    if stage_cleanup is None:
        return
    for d in _ai_batch_qbit_stage_dirs(fid):
        stage_cleanup(d, log)


def _ai_batch_qbit_unit_folder(folder_state: Dict[str, Any], fid: str, batch_id: str,
                               log: list, *, with_hash: bool = False) -> tuple:
    """``(folder, files, records)`` a qBittorrent unit is imported or
    reviewed from: its source folder when that holds nothing but the
    torrent's own listed files, otherwise our staged copy of exactly those
    files, checked after staging so a file left in the stage by an earlier
    attempt is never imported. Every folder and file is re-checked first as
    at discovery (F2) and must be the file discovery recorded; ``records``
    maps each present file to its identity (with ``sha256`` when
    ``with_hash``), and a staged copy must hash the same. The torrent's files
    are only ever read. Raises ``_QbitUnitGone`` when none of them is left,
    ``_QbitSourceChanged`` when any is unsafe or not the discovered file."""
    folder = _s(folder_state.get("source_folder"))
    ids = folder_state.get("source_file_ids")
    listed = list(folder_state.get("source_files") or [])
    if not isinstance(ids, dict) or not listed:
        raise _QbitSourceChanged("source_changed", "no discovery record for this unit; start a new batch")
    roots = _qbit_source_roots()
    # The folder's own link/root/library check first: the generic refusal
    # below reports every resolver error (a link included) as protected_location.
    reason = _qbit_source_dir_reason(os.path.abspath(folder), roots)[1]
    if reason:
        raise _QbitSourceChanged("source_unsafe", f"the folder is no longer importable ({reason})")
    refusal = _ai_batch_unit_refusal(folder, log)
    if refusal:
        raise _QbitSourceChanged("source_unsafe", f"the folder is no longer importable ({refusal})")
    dir_reasons: Dict[str, str] = {}
    wanted: Dict[str, Path] = {}
    records: Dict[str, Dict[str, Any]] = {}
    for rel in listed:
        if _qbit_rel_name_unsafe(rel) or rel not in ids:
            raise _QbitSourceChanged("source_changed", "the stored file list is not the discovered one")
        p = Path(folder, *rel.split("/"))
        d = os.path.abspath(str(p.parent))
        if d not in dir_reasons:
            dir_reasons[d] = _qbit_source_dir_reason(d, roots)[1]
        if dir_reasons[d]:
            raise _QbitSourceChanged("source_unsafe", f"{rel}: {dir_reasons[d]}")
        try:
            records[rel] = _qbit_source_file_record(str(p), ids[rel], with_hash=with_hash)
        except FileNotFoundError:
            continue
        wanted[rel] = p
    if not wanted:
        raise _QbitUnitGone("none of the torrent's files are in the folder any more")
    if len(wanted) < len(listed):
        log.append(f"  {len(listed) - len(wanted)} torrent file(s) gone since discovery; "
                   f"importing the {len(wanted)} still present")
    if _ai_batch_tree_entries(folder) == set(wanted):
        return folder, list(wanted.values()), records
    # Any other entry (audio, sidecar, app marker, link) means a copy of only
    # the torrent's files, in the unit's one stage: every batch reuses it
    # (deterministic prefix, files replaced in place), so re-runs never pile up copies.
    prefix = _ai_batch_qbit_stage_prefix(fid)
    staged = _stage_selected_audio_files_impl(
        validated_downloads_root(), AUDIO_EXT, folder, list(wanted.values()), Path(folder).parent.name,
        Path(folder).name, log, stage_prefix=prefix, force_stage=True,
        source_ids={str(p): ids[rel] for rel, p in wanted.items()})
    # The stage's own ownership marker (#566) is the app's, not stale content.
    own = {RECOVERY_ORIGINAL_NAMES_SIDECAR} | ({APP_DOWNLOAD_MARKER} if app_download_marker_valid(staged) else set())
    if os.path.normcase(os.path.abspath(staged)) == os.path.normcase(os.path.abspath(folder)) or \
            _ai_batch_tree_entries(staged) - own != set(wanted):
        raise RuntimeError("the staged copy does not hold exactly the torrent's files "
                           "(left over from an earlier attempt?); import refused")
    staged_files = [Path(staged, *rel.split("/")) for rel in wanted]
    if with_hash:
        for rel, f in zip(wanted, staged_files):
            if _sha256_file(f) != records[rel]["sha256"]:
                raise _QbitSourceChanged("source_modified_during_import",
                                         f"{rel} changed while it was copied for import")
    folder_state["staged_folder"] = staged
    return staged, staged_files, records


def _ai_batch_folder_state(batch_job_id: str, source_folder: str) -> Dict[str, Any]:
    return {
        "folder_id": _ai_batch_folder_id(source_folder),
        "batch_job_id": batch_job_id,
        "source_folder": source_folder,
        "status": "queued",
        "current_step": "queued",
        "ai_suggest_status": "not_started",
        "ai_suggest_started_at": None,
        "ai_suggest_completed_at": None,
        "ai_suggest_error": "",
        "review_item_id": "",
        "detected_artist": "",
        "detected_album": "",
        "suggested_release_group_id": "",
        "failure_reason": "",
        "retry_count": 0,
    }


def _ai_batch_queue_pending_review(folder: str, suggestion: Dict[str, Any], evidence: Optional[Dict[str, Any]] = None, batch_job_id: str = "") -> str:
    batch_id = _s(batch_job_id or (evidence or {}).get("batch_job_id") or suggestion.get("source_batch_id") or suggestion.get("batch_job_id") or "")
    origin = {
        "origin_type": "batch_import",
        "origin_label": "Batch",
        "source_batch_id": batch_id,
        "source_folder": folder,
        "created_by_workflow": "ai_batch_import",
    }
    suggestion = dict(suggestion or {})
    suggestion.update({k: v for k, v in origin.items() if v})
    _add_to_pending(folder, suggestion, evidence=evidence, origin=origin)
    return _ai_batch_folder_id(folder)


# Beets' own skip reasons (plugin 1.10.0), most specific first: a folder Beets
# split into several tasks reports the first of these that any task hit.
_AI_BATCH_SKIP_REASON_ORDER = ("duplicate", "blank_identity", "canonical_artist_unresolved", "plugin_skip",
                               "no_strong_match", "no_candidates")


#: Beets plugins that give the importer release candidates. Without one,
#: Beets (2.x) has no metadata source and finds no candidate for anything.
BEETS_METADATA_SOURCE_PLUGINS = frozenset({"musicbrainz", "discogs", "deezer", "spotify", "beatport"})

#: Q1b-D03: the real reason behind "no candidates" when no source is loaded.
NO_METADATA_SOURCE_REASON = ("Beets has no metadata source: the musicbrainz plugin is not enabled in Beets' "
                             "config.yaml, so Beets cannot look up any release. Add musicbrainz to the plugins "
                             "list in Beets' config and restart Web Manager.")


def beets_metadata_source_loaded(status: Optional[Dict[str, Any]] = None) -> Optional[bool]:
    """True/False when the plugin status lists Beets' loaded plugins, None when
    it does not say (an unknown is never reported as missing)."""
    if status is None:
        try:
            status = beets_adapter.get_plugin_status() or {}
        except Exception:
            return None
    loaded = status.get("loaded_plugins") if isinstance(status, dict) else None
    if not isinstance(loaded, list):
        return None
    return bool(BEETS_METADATA_SOURCE_PLUGINS & {_s(name).strip().lower() for name in loaded})


def _ai_batch_evidence_capabilities() -> Dict[str, Any]:
    """The evidence this batch can use (I-12), read once per run.
    ``beets_fingerprinting``: Beets' chroma plugin with fpcalc, so Stage 1
    can match by fingerprint (the mbsubmit capability implies chroma; plugin
    1.6.0+ also reports fpcalc). ``acoustid_key``: Web Manager can prove
    files by fingerprint in Stage 2. Unknown reads as unavailable."""
    try:
        st = beets_adapter.get_plugin_status() or {}
        chroma = "mbsubmit" in (st.get("capabilities") or []) and st.get("fpcalc_available", True) is not False
    except Exception:
        st, chroma = {}, False
    return {"beets_fingerprinting": bool(chroma), "beets_metadata_source": beets_metadata_source_loaded(st), "acoustid_key": bool(acoustid_api_key()),
            "ai_configured": bool(_ai_api_key())}


def _ai_batch_capability_warnings(caps: Dict[str, Any]) -> List[str]:
    warnings = []
    if caps.get("beets_metadata_source") is False:
        warnings.append(NO_METADATA_SOURCE_REASON)
    if not caps.get("beets_fingerprinting"):
        warnings.append("Beets fingerprinting (chroma plugin with fpcalc) is not available: Beets matches "
                        "on tags, titles and durations only. Its strong matches still import.")
    if not caps.get("acoustid_key"):
        warnings.append("No AcoustID API key: a folder Beets skips can still import automatically when every "
                        "file carries its MusicBrainz Recording ID in its tags. Other skipped folders cannot be "
                        "proven by fingerprint, so they go to review.")
    return warnings


def _ai_batch_skip_reason(res: Dict[str, Any]) -> str:
    reasons = {_s(r.get("reason")) for r in (res.get("skipped") or []) if isinstance(r, dict)}
    return next((r for r in _AI_BATCH_SKIP_REASON_ORDER if r in reasons), "")


def _ai_batch_duplicate_verdict(res: Dict[str, Any]) -> Dict[str, Any]:
    """Did Beets skip this folder only because it is already in the library?
    True only when every skipped task is a ``duplicate`` that passes
    ``duplicate_is_already_in_library`` (same Release Group, every recording
    present); one task skipped for any other reason, or one unproven
    duplicate, means no. ``reason`` is the rule's verdict for the evidence."""
    rows = [r for r in (res.get("skipped") or []) if isinstance(r, dict)]
    if not rows or any(_s(r.get("reason")) != "duplicate" for r in rows):
        return {"proven": False, "reason": "not_only_duplicates" if rows else ""}
    album_ids: List[int] = []
    groups: List[str] = []
    library: List[Dict[str, Any]] = []  # same-Release-Group library objects
    why = ""
    for row in rows:
        ok, why = duplicate_is_already_in_library(row.get("duplicate_evidence"))
        if not ok:
            return {"proven": False, "reason": why}
        ev = row["duplicate_evidence"]
        rg = _s(ev.get("release_group_id")).strip().lower()
        groups.append(rg)
        for d in ev.get("duplicates") or []:
            if isinstance(d, dict) and _s(d.get("mb_releasegroupid")).strip().lower() == rg and d not in library:
                library.append(d)
        album_ids += [d["album_id"] for d in library
                      if isinstance(d.get("album_id"), int) and d["album_id"] not in album_ids]
    return {"proven": True, "reason": why, "release_group_id": groups[0] if len(set(groups)) == 1 else "",
            "album_ids": album_ids, "library": library}


def _ai_batch_quality_upgrade(dup: Dict[str, Any], res: Dict[str, Any], audio_report: Any) -> Optional[Dict[str, Any]]:
    """The ``quality_upgrade`` evidence when a proven duplicate's incoming files
    are a format upgrade over the library album(s) (user decision: show the
    upgrade instead of skipping it), else None. Needs the B1 proof, one Release
    Group, the Stage 1 audio report with every file inspected and accepted, and
    Beets' stored quality for every library item; anything missing is "no"."""
    rg = _s(dup.get("release_group_id"))
    if not dup.get("proven") or not rg or not isinstance(audio_report, dict)             or audio_report.get("rejected") or audio_report.get("deferred"):
        return None
    roots = [Path(_s(r.get("path"))) for r in res.get("skipped") or [] if isinstance(r, dict) and _s(r.get("path"))]
    props = [row.get("properties") for row in audio_report.get("accepted") or []
             if isinstance(row, dict) and any(_path_is_under(Path(_s(row.get("path"))), root) for root in roots)]
    items: List[Any] = []
    for d in dup.get("library") or []:
        quality = d.get("items_quality")
        if not isinstance(quality, list) or len(quality) != d.get("item_count"):
            return None  # an older plugin, or a capped list: Beets' quality is not known for every file
        items += quality
    found = quality_upgrade(props, items, _music_format_preferences())
    return found and {"release_group_id": rg, "library_album_ids": list(dup.get("album_ids") or []), **found}


def _ai_batch_albums_missing_release_group(album_ids: List[Any]) -> List[int]:
    """ADR-0002: every album an import added must carry mb_releasegroupid.
    An album that cannot be read back counts as missing (unverified)."""
    missing = []
    for aid in album_ids:
        try:
            row = composite_workflows.get_album(int(aid)) or {}
        except Exception:
            row = {}
        if not _s(row.get("mb_releasegroupid")).strip():
            missing.append(int(aid))
    return missing


def _stage2b_failure_message(kept_album_ids: List[int]) -> str:
    """The plain, user-facing reason a Stage 2b pinned import failed."""
    if kept_album_ids:
        return (f"Beets imported this folder as album_id {', '.join(str(a) for a in kept_album_ids)}, but the "
                "automatic import did not finish its checks (it was stopped or a check failed). The album was "
                "kept; check it in Library. This folder will not be imported again.")
    return ("Beets did not confirm the proven release, so nothing was imported. "
            "The job log has the details.")


def _ai_batch_review_suggestion(folder: str, reason: str, identity: Dict[str, Any]) -> Dict[str, Any]:
    """The review row's suggestion: the best deterministic candidate (never
    an AI pick). The full FolderIdentity goes in the evidence.

    Defect (a): when a seed release's MusicBrainz lookup fails, that release is
    dropped from ``candidates`` (``folder_identity.rank_folder_candidates``), so
    the correct Release Group never reaches the list and a worse-scoring
    surviving sibling becomes ``candidates[0]``. Keyed off the authoritative
    ``auto_import`` verdict (never AI), when any release lookup failed we name
    no Release Group AND no sibling-derived album/artist, routing to review
    rather than presenting that sibling as the answer in any field."""
    auto = identity.get("auto_import") or {}
    reasons = list(auto.get("reasons") or [])
    top = (identity.get("candidates") or [{}])[0]
    pf = (top.get("evidence") or {}).get("preflight") or {}
    name = Path(folder).name
    # Q1 D06 / Q1b: what the folder's own files say (embedded artist/album/year
    # tags, else a cleaned folder-name guess) -- never the raw folder name as
    # the artist, and the real track count and year instead of 0. Display only:
    # these fields are not identity (the IDs below are).
    try:
        ev = _build_folder_evidence(folder)
    except Exception:
        ev = {}
    # Consistent source tags first, then the folder-name guess (#894 review).
    own_artist = _s(ev.get("tag_artist")) or _s(ev.get("guessed_artist")) or name
    own_album = _s(ev.get("tag_album")) or _s(ev.get("guessed_album")) or name
    detected = {
        "year": _s(ev.get("guessed_year")),
        "track_count": int((identity.get("evidence_capabilities") or {}).get("audio_files")
                           or ev.get("total_audio_count") or 0),
    }
    why = ", ".join(reasons) or "not eligible"
    if any(_s(r).startswith("release_lookup_failed") for r in reasons):
        # The surviving sibling must not pose as the answer in ANY field. Its
        # preflight name would otherwise leak into detected_album/detected_artist
        # (and the fallback row that reads them), so fall back to the folder's
        # own evidence like the no-candidate ``plain_suggestion`` path.
        return {
            "artist": own_artist, "albumartist": own_artist, "album": own_album, **detected,
            "mb_albumid": "", "mb_releasegroupid": "",
            "confidence": "low",
            "reason": f"Beets skipped this folder ({reason or 'not matched'}). "
                      f"The best MusicBrainz candidate could not be evaluated ({why}); sent to review.",
        }
    # The row's artist/album are the folder's own (source tags); the
    # candidate's names are shown beside them, never instead of them: a
    # disagreeing candidate must not relabel the files (#894 review).
    return {
        "artist": own_artist, "albumartist": own_artist, "album": own_album, **detected,
        "candidate_artist": _s(pf.get("release_artist")), "candidate_album": _s(pf.get("release_title")),
        "mb_albumid": _s(top.get("representative_release_id")),
        "mb_releasegroupid": _s(top.get("release_group_id")),
        "confidence": "low",
        "reason": f"Beets skipped this folder ({reason or 'not matched'}). "
                  + (f"Best MusicBrainz candidate needs a decision ({why})." if top.get("release_group_id")
                     else "No MusicBrainz candidate was found."),
    }


def _ai_batch_preimport_check(folder: str):
    """``(audio_files, conflict)`` for Stage 1; ``conflict`` is None or
    ``{conflict, reason, paths}``. Beets never gets a folder with a conflict:

    - ``symlinked_audio``: the folder, or a path component between it and the
      configured root it lives under, is a link (swapped after discovery, or a
      stored path on recovery; QA394-F5, I3), or a file or directory inside it
      is a link Beets would follow (F3, B1). Links at or above the configured
      root are the operator's own mount and are allowed (as in #399).
    - ``unverifiable_folder``: not an absolute path, outside every configured root, a part of it
      cannot be read (F4), or no audio Web Manager can read was found.
    - ``mixed_editions`` (Q1b-D06) / ``ambiguous_layout`` (INVARIANT D):
      several editions or media of one release side by side, or more than one
      plausible grouping of the files (``backend.matching.edition_layout.
      classify_layout``, the rule discovery also uses); Beets would split or
      merge albums, so a person decides in Review."""
    def conflict(kind: str, why: str, paths: List[str]):
        return [], {"conflict": kind, "reason": f"{kind}: {why}; import refused", "paths": paths}

    # Discovery stores absolute, normalised paths; anything else is tampered
    # state, and Beets would be handed the raw string (QA394 reverify3).
    if not os.path.isabs(folder) or any(part in (".", "..") for part in Path(folder).parts):
        return conflict("unverifiable_folder", "the folder path is not absolute", [])
    path = Path(os.path.abspath(folder))
    root = next((r for r in _import_review_cleanup_roots(allow_music=True) if r in path.parents), None)
    if root is None:
        return conflict("unverifiable_folder", "the folder is not under a configured import root", [])
    below = [p for p in [path, *path.parents] if p != root and root in p.parents]
    links = [str(p) for p in below if p.is_symlink() or os.path.isjunction(p)]
    if links:
        return conflict("symlinked_audio", "the folder path runs through a symlink", links)
    audio_files, linked = _recursive_audio(folder)
    if linked:
        # The helper also fails closed on an unreadable part: name the links
        # it could see, or report that part as unverifiable.
        seen: List[str] = []
        unreadable: List[str] = []
        for dirpath, dirnames, filenames in os.walk(folder, onerror=lambda e: unreadable.append(str(e.filename))):
            for name in dirnames + filenames:
                p = Path(dirpath) / name
                if p.is_symlink() or os.path.isjunction(p):
                    seen.append(str(p))
        if seen:
            return conflict("symlinked_audio", "files are reached through a symlink", sorted(seen))
        return conflict("unverifiable_folder", "part of the folder could not be read", sorted(unreadable))
    if not audio_files:
        return conflict("unverifiable_folder", "no audio file Web Manager can read was found", [])
    layout = folder_edition_layout(folder)
    if layout:
        kind = str(layout["conflict"])
        return [], {"conflict": kind, "reason": f"{kind}: {layout['reason']} Import refused.",
                    "paths": list(layout["part_paths"]), "edition_layout": layout}
    # N-h: a disc or media folder (a torrent owning only "CD1") whose parent
    # on disk holds other media folders with audio is one part of a release.
    siblings = sibling_media_folders(path)
    if siblings:
        return [], {"conflict": "mixed_editions", "reason": f"mixed_editions: {SIBLING_MEDIA_REASON} Import refused.",
                    "paths": [str(path), *siblings]}
    return audio_files, None


def _has_hardlinked_file(folder: str) -> bool:
    """True when any regular file under ``folder`` (any name, not only audio)
    shares its inode with another path, e.g. a seeding torrent or a Lidarr
    hardlink: a move with tag writes would rewrite the other copy (QA394-L2,
    N11). A file or folder that cannot be checked also counts: copy, never move."""
    failed: List[OSError] = []
    for dirpath, _dirnames, filenames in os.walk(folder, onerror=failed.append):
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                return True
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                return True
    return bool(failed)


def _ai_batch_process_folder(state: Dict[str, Any], fid: str, log: list, cancel_event=None,
                             update_state=None) -> None:
    """One folder through the deterministic import (#288, phase B):
    Stage 1 Beets quiet import; Stage 2 Web Manager MB/AcoustID evidence and a
    review row for a folder Beets skipped; Stage 2b a pinned re-import only
    when ``auto_import.eligible`` (full fingerprint proof), verified against
    its post-conditions. AI is never called. Nothing here deletes a source."""
    folder_state = state["folder_states"][fid]
    folder = _s(folder_state.get("source_folder"))
    batch_id = _s(state.get("batch_job_id"))
    batch_mode = _s(state.get("source_mode") or "local")  # F4: the batch's source governs
    caps = state.get("evidence_capabilities") or {}

    def mark(**fields) -> None:
        _ai_batch_mark_folder(state, fid, **fields)
        _ai_batch_commit(state, update_state)

    def interrupted() -> str:
        # Checked between stages: a Beets import in progress cannot be cut off.
        if cancel_event and cancel_event.is_set():
            return "batch canceled"
        control = _ai_batch_control(batch_id)
        if control.get("skip_current") or fid in control["skip_folder_ids"]:
            control["skip_current"] = False
            control["skip_folder_ids"].discard(fid)
            return "skipped by user"
        return ""

    def stop(why: str) -> bool:
        if not why:
            return False
        log.append(f"folder skipped: {folder} — {why}")
        mark(status="skipped", current_step="canceled" if why == "batch canceled" else why, failure_reason=why)
        return True

    def failed(err: Any) -> None:
        outcome = _ai_batch_import_failure_outcome(err)
        if isinstance(err, AudioInspectionIncomplete):
            log.append(f"  Audio inspection: {_redact_security_text(_s(err))[:500]}")
        log.append(f"  Import outcome: {outcome['reason']}")
        mark(status=outcome["status"], current_step=outcome["current_step"], failure_reason=outcome["reason"])

    def review(suggestion: Dict[str, Any], evidence: Dict[str, Any], status: str = "review_created",
               current_step: str = "review item created", at: str = "", **fields) -> None:
        if batch_mode == "qbittorrent":
            evidence = {**evidence, "source_mode": "qbittorrent"}
        try:
            review_id = _ai_batch_queue_pending_review(at or folder, suggestion, evidence=evidence,
                                                       batch_job_id=batch_id)
        except PendingReviewLoadError:
            # SEC-006: queue left untouched; keep this folder's own fields and leave it retryable.
            # ARCH-033 N2: stash the full suggestion+evidence so the final pass
            # (or a retry) re-creates the Review row WITH its evidence
            # (conflict / skipped_paths / kept_album_ids / deterministic_decision)
            # instead of a minimal one. ARCH-033 N1: record any album(s) Beets
            # already imported so a retry re-creates the Review row instead of
            # re-running Stage 1 against an already-imported folder.
            log.append("  Review item not created (Review Queue could not be read); retry this folder later")
            reason = _s(fields.get("failure_reason"))
            imported = [a for a in (fields.get("album_ids") or suggestion.get("kept_album_ids") or []) if a]
            stash_fields = dict(fields)
            if imported:
                stash_fields["imported_album_ids"] = imported
            mark(**{**stash_fields, "status": "import_failed", "current_step": "Review Queue could not be read",
                    "failure_reason": "review_queue_unreadable" + (f" ({reason})" if reason else ""),
                    "pending_review": {"suggestion": suggestion, "evidence": evidence,
                                       "status": status, "current_step": current_step}})
            return
        log.append(f"review item created: {folder}")
        folder_state.pop("pending_review", None)  # row now exists; drop the stash
        mark(status=status, current_step=current_step, review_item_id=review_id, **fields)

    def upgrade_review(dup: Dict[str, Any], upgrade: Dict[str, Any], **fields) -> None:
        # Informational only: nothing is imported, moved or replaced (the
        # replace action is a later change); torrent files stay untouched.
        # The row points at the source folder, never at a staged copy, so no
        # copy is kept for it (a qBittorrent row lists the torrent's own files).
        source = _s(folder_state.get("source_folder")) or folder
        first = next(iter(dup.get("library") or []), {})
        artist = _s(first.get("albumartist")) or Path(source).name
        album = _s(first.get("album")) or Path(source).name
        ids = ", ".join(str(a) for a in upgrade["library_album_ids"])
        why = (f"Quality upgrade available: {artist} - {album} (Release Group {upgrade['release_group_id']}) "
               f"is already in the library{f' as album_id {ids}' if ids else ''} in {upgrade['library_format']}; "
               f"this copy is {upgrade['source_format']}. Nothing was imported or replaced.")
        log.append(f"  {why}")
        review({"artist": artist, "albumartist": artist, "album": album, "mb_albumid": "",
                "mb_releasegroupid": upgrade["release_group_id"], "confidence": "low", "reason": why},
               {"origin_step": "quality_upgrade", "duplicate_rule": "quality_upgrade", "identity_rule": dup["reason"],
                "quality_upgrade": upgrade, "ai_rank": None, "batch_job_id": batch_id,
                **({"torrent_files": list(folder_state.get("source_files") or [])}
                   if batch_mode == "qbittorrent" else {})},
               status="review_required", current_step="upgrade available", at=source,
               already_in_library_evidence={k: dup[k] for k in ("reason", "release_group_id", "album_ids")},
               **fields)

    def plain_suggestion(reason: str) -> Dict[str, Any]:
        # No candidates: folder name only, empty IDs.
        return dict(_ai_batch_review_suggestion(folder, "", {}), reason=reason)

    # ── Source still there? Gone is permanent: no retry, no Review row ──────
    # Checked first, so a vanished folder is never looked up in the library or
    # the Review Queue (C7). A folder a prior run already imported (ARCH-033
    # N1, below) may legitimately be gone and keeps its own hand-off.
    def source_missing(why: str) -> None:
        log.append(f"  Source missing ({why}); not retried. Start a new batch to pick up moved content.")
        mark(status="source_missing", current_step="source missing", failure_reason=f"source_missing: {why}")

    # The source is not the one this batch verified (F2/F4/B3): permanent like
    # a missing source, never imported from, never a Review row, never retried.
    def source_refused(code: str, detail: str, **fields) -> None:
        log.append(f"  Source refused ({code}: {detail}); no Review row, not retried. "
                   "Start a new batch once the torrent is settled.")
        mark(status="source_missing", current_step=code.replace("_", " "), failure_reason=f"{code}: {detail}",
             source_check={"code": code, "detail": detail}, **fields)

    qbit_records: Dict[str, Dict[str, Any]] = {}

    def source_changed_during_import(album_ids: Any = None) -> bool:
        """B3: the torrent's files must be byte-for-byte what was imported."""
        if not qbit_records:
            return False
        changed = _qbit_source_changes(_s(folder_state.get("source_folder")), qbit_records)
        if not changed:
            return False
        ids = [a for a in (album_ids or []) if a]
        detail = (f"{len(changed)} torrent file(s) changed while being imported: {', '.join(changed[:5])}"
                  + (f"; album_id {', '.join(str(a) for a in ids)} was imported from them, check it in Library"
                     if ids else ""))
        source_refused("source_modified_during_import", detail, **({"album_ids": ids} if ids else {}))
        return True

    log.append(f"\n{Path(folder).name}")
    if _s(folder_state.get("source_mode") or "local") != batch_mode:
        source_refused("source_mode_mismatch", f"folder source {_s(folder_state.get('source_mode')) or 'local'} "
                       f"differs from the batch source {batch_mode}")
        return
    prior_albums = [a for a in (folder_state.get("imported_album_ids") or []) if a]
    if not prior_albums and not os.path.lexists(folder):
        source_missing("the folder no longer exists")
        return
    if stop(interrupted()):
        return
    if _ai_batch_already_in_library(folder):
        log.append("  Already in library - skipped; no source folder deleted")
        mark(status="skipped", current_step="already in library", failure_reason="already in library")
        return
    staged_before = _s(folder_state.get("staged_folder"))
    if not folder_state.get("review_item_id") and (
            _pending_review_has_path(folder) or (staged_before and _pending_review_has_path(staged_before))
            or (batch_mode == "qbittorrent" and _ai_batch_qbit_stage_in_review(fid))):
        log.append("  Already in the Review Queue - skipped")
        mark(status="review_created", current_step="review item already exists", review_item_id=fid)
        return

    # ── ARCH-033 N1: idempotent hand-off after a Review enqueue failed ──────
    # A prior run imported album(s) from this folder but could not write the
    # Review row (the queue was unreadable), so the folder was left retryable.
    # Those albums were moved out of the source folder, so the library check
    # above cannot see them. Re-create the Review row from the stashed payload
    # (ARCH-033 N2) and never re-run Stage 1 against an already-imported folder.
    if prior_albums and _ai_batch_albums_present(prior_albums):
        fields = {"album_ids": prior_albums, "album_id": prior_albums[0],
                  "metadata_imported": True, "stage": "done"}
        if folder_state.get("review_item_id") or _pending_review_has_path(folder):
            log.append("  Folder already imported in a prior run; Review row exists")
            mark(status="review_required", current_step="imported; Review row exists", **fields)
            return
        stash = folder_state.get("pending_review") or {}
        if stash.get("suggestion") is not None:
            log.append("  Folder already imported in a prior run; re-creating Review row")
            review(stash["suggestion"], stash.get("evidence") or {}, status="review_required",
                   current_step="imported; Review row re-created", **fields)
        else:
            mark(status="review_required", current_step="imported; awaiting Review row", **fields)
        return

    if not os.path.lexists(folder):  # a prior import whose albums are gone again
        source_missing("the folder no longer exists")
        return
    # A qBittorrent unit imports only the torrent's own listed files, from its
    # folder when nothing else is in it, else from our verified staged copy;
    # the torrent's own files are always copied, never moved.
    qbit_files: List[Path] = []
    in_place = False
    if batch_mode == "qbittorrent":
        try:
            folder, qbit_files, qbit_records = _ai_batch_qbit_unit_folder(
                folder_state, fid, batch_id, log, with_hash=True)
        except _QbitUnitGone as ex:
            source_missing(_s(ex))
            return
        except _QbitSourceChanged as ex:
            source_refused(ex.code, ex.detail)
            return
        except Exception as ex:
            failed(f"Could not separate the torrent's files from the other files in its folder: {ex}")
            return
        in_place = folder == _s(folder_state.get("source_folder"))
        if not in_place:
            mark(staged_folder=folder)

    # An "Upgrade available" Review row at, inside or above this folder (or its
    # torrent source) is informational: importing it is refused, exactly as
    # the Review import routes refuse it. An unreadable queue refuses too, and
    # the folder stays retryable (#569).
    if any(_pending_review_is_quality_upgrade(p) for p in (folder, _s(folder_state.get("source_folder")))):
        log.append(f"  {QUALITY_UPGRADE_INFORMATIONAL['error']}")
        mark(status="import_failed", current_step="quality upgrade refused",
             failure_reason=QUALITY_UPGRADE_INFORMATIONAL["code"])
        return

    # ── Stage 1: Beets quiet autotag import of this one folder ──────────────
    preserve = True if in_place else _preserve_torrent_source_path(folder)
    mark(status="importing", current_step="Stage 1: Beets import", stage="beets_import")
    try:
        audio_files, conflict = _ai_batch_preimport_check(folder)
        if not conflict and qbit_files and {os.path.normcase(os.path.abspath(str(p))) for p in audio_files} != {
                os.path.normcase(os.path.abspath(str(p))) for p in qbit_files}:
            conflict = {"conflict": "unverifiable_folder", "paths": [],
                        "reason": "unverifiable_folder: the folder holds audio the torrent does not own; import refused"}
        if conflict:
            reason = conflict["reason"]
            log.append(f"  {reason}")
            review(plain_suggestion(reason),
                   {"origin_step": "pre_import", "conflict": conflict["conflict"],
                    # symlinked_paths: the links; edition_parts: the medium
                    # subfolders; unreadable_paths: folders it could not list.
                    {"symlinked_audio": "symlinked_paths", "mixed_editions": "edition_parts",
                     "ambiguous_layout": "edition_parts"}.get(
                        conflict["conflict"], "unreadable_paths"): conflict["paths"],
                    **({"edition_layout": conflict["edition_layout"]} if conflict.get("edition_layout") else {}),
                    "ai_rank": None, "batch_job_id": batch_id},
                   failure_reason=conflict["conflict"], stage="done")
            return
        if not preserve and _has_hardlinked_file(folder):
            # Lidarr hardlinks imports and a seeding torrent shares inodes: a
            # move with write would rewrite the other copy's tags (QA394-L2).
            preserve = True
            log.append("  Hardlinked source (another copy shares these files): copying instead of moving.")
        log.append(f"  Stage 1: Beets import ({'copy' if preserve else 'move'})")
        audio_report = _validate_import_source_audio(folder, log, reject_downloads=True, preserve_source=preserve)
        audio = len(audio_files)
        # Same scale as import_service._beet_import_timeout_for_count (a higher layer).
        res = composite_workflows.reimport_source(
            folder, {"quiet_fallback": "skip", "copy": preserve, "move": not preserve, "write": True},
            timeout=max(300, min(1200, 180 + 20 * audio)))
    except Exception as ex:
        if not source_changed_during_import():
            failed(str(ex))
        return
    if source_changed_during_import(res.get("imported_album_ids")):
        return
    if not res.get("ok"):
        failed(_s(res.get("error") or "Beets import failed."))
        return
    ids = res.get("imported_album_ids")
    if ids is None and res.get("albums_imported"):
        reason = ("Beets imported this folder, but the webmanager plugin did not report which albums; "
                  "the Release Group could not be verified. Update the plugin.")
        log.append(f"  {reason}")
        mark(status="review_required", current_step="imported; not verified", failure_reason=reason)
        return
    if ids:
        _invalidate_lib_cache()
        for aid in ids:
            _record_recent_import_for_album(aid, log)
        _remove_pending_review_for_path(folder, log)
        log.append(f"  Beets imported album_id {', '.join(str(i) for i in ids)}.")
        warnings = [] if caps.get("beets_fingerprinting") else ["imported_without_fingerprint"]
        if warnings:
            log.append("  WARNING: imported on Beets' strong match without fingerprint evidence.")
        missing = _ai_batch_albums_missing_release_group(ids)
        partial = [r.get("path") for r in res.get("skipped") or [] if isinstance(r, dict)]
        fields = {"album_ids": ids, "album_id": ids[0], "metadata_imported": True, "warnings": warnings,
                  "stage": "done"}
        if missing:
            reason = (f"Imported without a MusicBrainz Release Group: album_id "
                      f"{', '.join(str(i) for i in missing)}. Fix it in Library: missing IDs.")
            log.append(f"  {reason}")
            mark(status="review_required", current_step="imported; Release Group missing",
                 failure_reason=reason, missing_release_group_album_ids=missing, **fields)
        elif partial and (dup := _ai_batch_duplicate_verdict(res))["proven"] and (
                upgrade := _ai_batch_quality_upgrade(dup, res, audio_report)):
            upgrade_review(dup, upgrade, **fields)
        elif partial and dup["proven"]:
            note = (f"Imported; {len(partial)} skipped path(s) are already in the library "
                    f"(same Release Group, every recording present): {', '.join(partial)}")
            log.append(f"  {note}")
            mark(status="imported", current_step="imported; rest already in library", note=note,
                 already_in_library_evidence={k: dup[k] for k in ("reason", "release_group_id", "album_ids")},
                 **fields)
        elif partial:
            reason = f"Beets imported part of this folder and skipped {len(partial)} path(s): {', '.join(partial)}"
            log.append(f"  {reason}")
            # One review row so the skipped paths are visible (QA394-N1).
            review(dict(plain_suggestion(reason), kept_album_ids=ids),
                   {"origin_step": "beets_partial", "skipped_paths": partial, "kept_album_ids": ids,
                    "beets_skip_reason": _ai_batch_skip_reason(res), "duplicate_rule": dup["reason"],
                    "ai_rank": None, "batch_job_id": batch_id},
                   status="review_required", current_step="imported in part", failure_reason=reason, **fields)
        else:
            mark(status="imported", current_step="imported", **fields)
        return

    # ── Stage 2: Web Manager MB/AcoustID evidence for a folder Beets skipped ─
    reason = _ai_batch_skip_reason(res)
    dup = _ai_batch_duplicate_verdict(res)
    if dup["proven"]:
        # Beets' duplicate check is name-only; this is the identity proof that
        # the library already holds every recording (B1). A better-format copy
        # (Music Format Preferences) gets one informational Review row; same
        # or lower quality, or quality unknown, is skipped with no Review row.
        upgrade = _ai_batch_quality_upgrade(dup, res, audio_report)
        if upgrade:
            upgrade_review(dup, upgrade, stage="done")
            return
        log.append("  Already in library (same Release Group, every recording present) - skipped; "
                   "no Review row")
        mark(status="skipped", current_step="already in library", failure_reason="already in library",
             already_in_library_evidence={k: dup[k] for k in ("reason", "release_group_id", "album_ids")})
        return
    log.append(f"  Beets skipped it ({reason or 'not matched'}); gathering MusicBrainz/AcoustID evidence")
    if stop(interrupted()):
        return
    mark(current_step="Stage 2: MusicBrainz/AcoustID evidence", stage="identify", beets_skip_reason=reason)
    try:
        identity = identify_import_folder(folder, reason)
    except Exception as ex:
        identity = {"folder": folder, "skip_reason": reason, "candidates": [], "error": _s(ex),
                    "auto_import": {"eligible": False, "reasons": ["identify_failed"]}}
    auto = identity.get("auto_import") or {}
    suggestion = _ai_batch_review_suggestion(folder, reason, identity)
    if reason == "no_candidates" and caps.get("beets_metadata_source") is False:
        suggestion["reason"] = f"{NO_METADATA_SOURCE_REASON} {suggestion['reason']}"
        log.append(f"  {NO_METADATA_SOURCE_REASON}")
    evidence = {"origin_step": "beets_skip", "beets_skip_reason": reason, "deterministic_decision": identity,
                "ai_rank": None, "batch_job_id": batch_id}
    if dup["reason"]:
        evidence["duplicate_rule"] = dup["reason"]
    found = {"auto_import": {"eligible": bool(auto.get("eligible")), "reasons": list(auto.get("reasons") or [])},
             "warnings": list(identity.get("warnings") or []),
             "suggested_release_group_id": suggestion["mb_releasegroupid"],
             "detected_artist": suggestion["albumartist"], "detected_album": suggestion["album"]}
    if not auto.get("eligible"):
        log.append(f"  Not eligible for automatic import: {', '.join(found['auto_import']['reasons']) or 'no proof'}")
        review(suggestion, evidence, **found)
        return

    # ── Stage 2b: pinned re-import, only with complete fingerprint proof ────
    if stop(interrupted()):
        return
    release_id, release_group = _s(auto.get("release_id")), _s(auto.get("release_group_id")).lower()
    mark(current_step="Stage 2b: pinned Beets import", stage="pinned_import", **found)
    log.append(f"  Stage 2b: every file proven; Beets import pinned to release {release_id}")
    try:
        # Re-checks torrent and hardlinks itself right before planning (N10).
        out = _ai_import_folder(folder, release_id, {}, log, cancel_event, copy_source=in_place)
        aid = int(out["album_id"])
        # post_conditions: beets_strong_match (quiet_fallback skip in the
        # Apply) and single_new_album_with_release_group (the Apply checks one
        # new row; the Release Group is re-read against the one proven here).
        got = _s((composite_workflows.get_album(aid) or {}).get("mb_releasegroupid")).strip().lower()
        if got != release_group:
            err = RuntimeError(f"Post-condition failed: album_id {aid} has Release Group {got or 'none'}, "
                               f"expected {release_group}.")
            err.kept_album_ids = [aid]  # type: ignore[attr-defined]
            raise err
    except Exception as ex:
        if source_changed_during_import(getattr(ex, "kept_album_ids", None)):
            return
        outcome = _ai_batch_import_failure_outcome(ex)
        if outcome["status"] != "import_failed" or isinstance(ex, AudioInspectionIncomplete):
            # Policy-handled (terminal) or not inspected (retryable): no Review row.
            failed(ex)
            return
        kept = [a for a in (getattr(ex, "kept_album_ids", None) or []) if a]
        # Raw exception text (provider/Beets responses) stays in the redacted
        # log; the row, the stored decision and the folder state get a plain
        # message (#894 review).
        log.append(f"  Automatic import did not complete: {_redact_security_text(_s(ex))[:500]}")
        _app_logger.warning("Automatic import did not complete: %s", type(ex).__name__)
        plain = _stage2b_failure_message(kept)
        suggestion["reason"] = f"Automatic import did not complete: {plain} " + suggestion["reason"]
        evidence["stage2b_error"] = plain
        # F2 (D04): the stored decision says what happened, not what was planned.
        reasons = [*found["auto_import"]["reasons"], "automatic_import_failed"]
        identity["auto_import"] = {**auto, "eligible": False, "reasons": reasons, "error": plain}
        if kept:
            # The album is in the library: record it like a partial import, so
            # the row offers no second import and a retry re-creates the row
            # instead of importing the folder again (#894 review).
            _invalidate_lib_cache()
            suggestion["kept_album_ids"] = kept
            evidence["kept_album_ids"] = kept
            review(suggestion, evidence, status="review_required", current_step="imported; not verified",
                   failure_reason=plain, stage="done", album_ids=kept, album_id=kept[0],
                   imported_album_ids=kept, metadata_imported=True,
                   auto_import={"eligible": False, "reasons": reasons})
            return
        review(suggestion, evidence, failure_reason=plain, stage="done",
               auto_import={"eligible": False, "reasons": reasons})
        return
    if source_changed_during_import([aid]):
        return
    mark(status="imported", current_step="imported (pinned release)", stage="done", album_id=aid, album_ids=[aid],
         pinned_release_id=release_id, metadata_imported=True,
         identity_verified=bool(out.get("identity_verified", False)),
         artwork_status=_s(out.get("artwork_status") or "unknown"),
         artwork_retryable=bool(out.get("artwork_retryable", False)))


def _ai_batch_run_folders(state: Dict[str, Any], log: list, cancel_event=None, update_state=None,
                          stage_cleanup=None) -> str:
    """Process queued folders one at a time inside the batch job (F11: no
    per-folder threads). Pause and Stop take effect between folders; Skip and
    Stop also between a folder's stages."""
    folders = state.get("folder_states") or {}
    pending = sorted((fid for fid, f in folders.items() if f.get("status") in _AI_BATCH_QUEUED_FOLDER_STATUSES),
                     key=lambda key: _s(folders[key].get("source_folder")))
    for idx, fid in enumerate(pending):
        control = _ai_batch_control(state["batch_job_id"])
        if cancel_event and cancel_event.is_set():
            for rest in pending[idx:]:
                _ai_batch_mark_folder(state, rest, status="skipped", current_step="canceled",
                                      failure_reason="batch canceled")
                log.append(f"folder skipped: {folders[rest].get('source_folder', rest)} — batch canceled")
            break
        if fid in control["skip_folder_ids"]:
            control["skip_folder_ids"].discard(fid)
            _ai_batch_mark_folder(state, fid, status="skipped", current_step="skipped by user",
                                  failure_reason="skipped by user")
            log.append(f"folder skipped: {folders[fid].get('source_folder', fid)}")
            _ai_batch_commit(state, update_state)
            continue
        if control.get("pause"):
            state["status"] = "paused"
            state["current_step"] = "paused"
            _ai_batch_commit(state, update_state)
            return "paused"
        # "Skip current" means the folder running when it was pressed; one that
        # finished (e.g. Beets imported it) must not pass it on (QA394-F1).
        control["skip_current"] = False
        state["current_step"] = f"Importing {Path(_s(folders[fid].get('source_folder'))).name}"
        try:
            _ai_batch_process_folder(state, fid, log, cancel_event, update_state)
        except Exception as ex:  # one folder never stops the batch
            log.append(f"folder failed with reason: {folders[fid].get('source_folder', fid)} — {ex}")
            _ai_batch_mark_folder(state, fid, status="import_failed", current_step="import failed",
                                  failure_reason=_s(ex) or "Import failed")
        if _s(state.get("source_mode")) == "qbittorrent":
            # Done with the unit: its stage stays only while a Review row points
            # at it (the final pass re-stages a failed unit for its row).
            _ai_batch_qbit_stage_cleanup(fid, stage_cleanup, log)
        _ai_batch_commit(state, update_state)
    if cancel_event and cancel_event.is_set():
        state["status"] = "canceled"
        state["current_step"] = "canceled by user"
        state["completed_at"] = time.time()
        _ai_batch_commit(state, update_state)
        return "canceled"
    return "done"


AUDIO_INSPECTION_INCOMPLETE_REASON = (
    "Audio inspection did not finish (ffprobe could not read every file, often because storage or the "
    "host was busy). Nothing was imported and the files were kept in place; retry this folder later.")


def _ai_batch_import_failure_outcome(error: Any) -> Dict[str, str]:
    err = _s(error)
    if isinstance(error, AudioInspectionIncomplete):
        # Not a verdict on the audio: the folder stays retryable (import_failed).
        # The exception can carry raw job/ffprobe text; the stored reason is
        # plain (#894 N4) and the raw text stays in the redacted log.
        return {
            "status": "import_failed",
            "current_step": "audio inspection incomplete; retry",
            "reason": AUDIO_INSPECTION_INCOMPLETE_REASON,
        }
    if _is_music_format_policy_handled_error(err):
        return {
            "status": "policy_rejected",
            "current_step": "audio policy handled",
            "reason": _music_format_policy_review_note(err),
        }
    return {
        "status": "import_failed",
        "current_step": "import failed; queued for review",
        "reason": err or "Import failed",
    }


def _ai_batch_process_decisions(state: Dict[str, Any], log: list, cancel_event=None, update_state=None,
                                stage_cleanup=None) -> Dict[str, int]:
    """Final pass over the batch: count outcomes and give each folder that was
    skipped by the user or failed one review row (a canceled or
    already-imported folder gets none)."""
    imported = already_cnt = queued = errors = skipped = warnings = replacements = missing = 0
    folders = state.get("folder_states") or {}
    batch_id = state.get("batch_job_id", "")
    last_commit_at = 0.0

    def _commit(force: bool = False) -> None:
        nonlocal last_commit_at
        now = time.time()
        if force or now - last_commit_at >= 5:
            _ai_batch_commit(state, update_state)
            last_commit_at = now

    def _queue(fid: str, folder_state: Dict[str, Any], folder: str, reason: str, status: str, key: str) -> None:
        if folder_state.get("review_item_id") or not folder:
            return
        if _s(state.get("source_mode") or "local") == "qbittorrent":
            # B2: the row must never point at a folder holding files the torrent
            # does not own: use the folder itself only when it holds nothing
            # else, otherwise our verified copy of just the torrent's files.
            # F2: a source that is no longer the discovered one gets no row.
            if _ai_batch_qbit_stage_in_review(fid):
                return
            try:
                folder, _files, _records = _ai_batch_qbit_unit_folder(folder_state, fid, batch_id, log)
            except Exception as ex:
                log.append(f"review item not created ({ex}): {folder}")
                return
        if _pending_review_has_path(folder):
            return
        # ARCH-033 N2: when an inline Review enqueue failed earlier, it stashed
        # the full suggestion+evidence (conflict / skipped_paths /
        # kept_album_ids / deterministic_decision). Re-use it instead of a
        # minimal row so that evidence survives. No stash means the folder was
        # genuinely skipped/failed with nothing computed: the minimal row is
        # correct.
        stash = folder_state.get("pending_review") or {}
        suggestion = stash.get("suggestion")
        evidence = stash.get("evidence")
        if suggestion is None:
            name = Path(folder).name
            suggestion = {
                "artist": folder_state.get("detected_artist") or name,
                "album": folder_state.get("detected_album") or name,
                "albumartist": folder_state.get("detected_artist") or name,
                "confidence": "low",
                "reason": reason,
            }
            evidence = {key: reason, "status": status, "batch_job_id": batch_id}
        if _s(state.get("source_mode") or "local") == "qbittorrent":
            evidence = {**(evidence or {}), "source_mode": "qbittorrent"}
        try:
            folder_state["review_item_id"] = _ai_batch_queue_pending_review(
                folder, suggestion, evidence=evidence, batch_job_id=batch_id)
        except PendingReviewLoadError:
            # SEC-006: the queue is left as it was; one folder never stops the final pass.
            log.append(f"review item not created (Review Queue could not be read): {folder}")
            return
        folder_state.pop("pending_review", None)  # row now exists; drop the stash
        log.append(f"review item created: {folder}")
        _commit()

    for fid in sorted(folders, key=lambda key: _s(folders[key].get("source_folder"))):
        folder_state = folders[fid]
        folder = folder_state.get("source_folder", "")
        status = _ai_batch_effective_folder_status(folder_state)
        if status in _AI_BATCH_SOURCE_MISSING_FOLDER_STATUSES:
            missing += 1  # permanent; never a Review row
        elif status in _AI_BATCH_SKIPPED_FOLDER_STATUSES:
            reason = folder_state.get("failure_reason") or "skipped by user"
            if reason == "already in library":
                already_cnt += 1
                continue
            skipped += 1
            if reason != "batch canceled":
                _queue(fid, folder_state, folder, reason, status, "ai_batch_skip")
        elif status in _AI_BATCH_FAILED_FOLDER_STATUSES:
            errors += 1
            # #569: a quality-upgrade refusal gets no generic failure row; one
            # at a staged copy or a disc folder could be imported from Review.
            if folder_state.get("failure_reason") != QUALITY_UPGRADE_INFORMATIONAL["code"]:
                _queue(fid, folder_state, folder, folder_state.get("failure_reason") or "Import failed", status,
                       "ai_batch_failure")
        elif status in _AI_BATCH_IMPORTED_FOLDER_STATUSES:
            imported += 1
        elif status in _AI_BATCH_REVIEW_FOLDER_STATUSES:
            queued += 1
        elif status in _AI_BATCH_REPLACEMENT_FOLDER_STATUSES:
            replacements += 1
        elif status in _AI_BATCH_POLICY_WARNING_STATUSES:
            warnings += 1
    if _s(state.get("source_mode")) == "qbittorrent":
        for fid in folders:  # a stage no Review row ended up pointing at goes
            _ai_batch_qbit_stage_cleanup(fid, stage_cleanup, log)
    _commit(True)
    return {"imported": imported, "already": already_cnt, "queued": queued, "errors": errors, "skipped": skipped, "warnings": warnings, "replacements": replacements, "missing": missing}


def _ai_batch_source_unverified(state: Dict[str, Any], ex: BaseException, log: list, update_state=None,
                                cancel_event=None) -> Dict[str, Any]:
    """Fail a qBittorrent-source batch closed: no folder states are created
    and the filesystem is never walked instead."""
    if cancel_event and cancel_event.is_set():
        state.update(status="canceled", current_step="canceled by user", completed_at=time.time())
        log.append("batch canceled during qBittorrent discovery; nothing queued")
        _ai_batch_commit(state, update_state)
        return _ai_batch_public_state(state)
    message = _redact_security_text(f"{type(ex).__name__}: {ex}")[:300]
    state.update(status="failed", current_step="source_verification_required", completed_at=time.time(),
                 last_error=f"qBittorrent ownership could not be verified; nothing was queued. {message}",
                 source_error={"code": "source_verification_required", "message": message})
    log.append(f"ERROR: source_verification_required: qBittorrent could not be read ({message}); "
               "nothing was queued and the downloads folder was not scanned instead.")
    _ai_batch_commit(state, update_state)
    raise QbitSourceUnverified(state["last_error"])


def _run_ai_batch_import(batch_job_id: str, scan_path: str, log: list, cancel_event=None, update_state=None, *, recover: bool = False, retry_failed: bool = False, job_id: str = "",
                         source: str = "local", qbit_inventory=None,
                         qbit_filter: Optional[Dict[str, str]] = None, stage_cleanup=None) -> Dict[str, Any]:
    """``source``: "local" walks ``scan_path``; "qbittorrent" takes album
    folders from ``qbit_inventory()`` (injected by the web layer) and never
    walks; ``qbit_filter`` is the category/tag that inventory was limited to,
    for the source report. A stored batch keeps its own source on
    recover/retry, and that source governs every folder (F4)."""
    # Always load the persisted state first, for the fresh (non-recover) run
    # too. _start_ai_batch_job already created -- and bumped the revision of
    # -- this batch's store row before unblocking this worker, so a freshly
    # built _ai_batch_initial_state (which has no `revision`) would make this
    # worker's first _ai_batch_commit attempt an un-revisioned update of an
    # already-existing row, which the ARCH-010 CAS contract correctly rejects
    # ("expected_revision is required to update existing batch ..."). Loading
    # threads the current revision through so the update passes the revision
    # the row was last written at. For a fresh batch the loaded row is just
    # that startup-created initial state (empty folder_states, which the
    # non-recover disk walk below populates), so this is behavior-preserving;
    # initial_state remains the fallback only if no row exists yet.
    state = _ai_batch_load_state(batch_job_id)
    if not state:
        state = _ai_batch_initial_state(batch_job_id, scan_path, job_id=job_id)
    state["batch_job_id"] = batch_job_id
    state["source_path"] = scan_path
    source = _s(state.get("source_mode") or source or "local")
    state["source_mode"] = source
    if job_id:
        # The JobStore job_id is only known to the caller after jobs.start_python()
        # returns; stamp it here (on the same state object this thread commits
        # repeatedly) so later commits from this worker never clobber it back to "".
        state["job_id"] = job_id
    if recover and not retry_failed:
        if _ai_batch_recalculate_batch_state(state, log) or state.get("status") in _AI_BATCH_TERMINAL_STATUSES:
            log.append("No unfinished folder work remains; recovery finalized existing batch.")
            _ai_batch_commit(state, update_state, heartbeat=False)
            return _ai_batch_public_state(state)
    state["status"] = "running"
    state["current_step"] = "source scan started"
    state["last_error"] = ""
    # #288: the batch never calls AI; ai_configured only labels the run.
    caps = _ai_batch_evidence_capabilities()
    state["evidence_capabilities"] = caps
    state["ai_configured"] = caps["ai_configured"]
    state["warnings"] = _ai_batch_capability_warnings(caps)
    for warning in state["warnings"]:
        log.append(f"WARNING: {warning}")
    if recover:
        state["retry_count"] = int(state.get("retry_count") or 0) + 1
    log.append("batch created" if not recover else ("batch retry started" if retry_failed else "batch recovery started"))
    log.append(f"source scan started: {scan_path}")

    folder_states = state.setdefault("folder_states", {})
    if not recover or not folder_states:
        # Commit "running" before the (potentially slow) disk walk below so a
        # poller sees progress immediately. Deliberately NOT done for the
        # recover/retry branch: _ai_batch_commit unconditionally recalculates
        # batch status from folder_states, and pre-reconciliation folder
        # data would make it finalize a terminal status before reconciliation
        # runs. The single commit after the if/else below always sees
        # fully-reconciled folder_states first.
        _ai_batch_commit(state, update_state)
        if source == "qbittorrent":
            try:
                if not callable(qbit_inventory):
                    raise QbitSourceUnverified("the qBittorrent source is not available")
                file_ids: Dict[str, Dict[str, list]] = {}
                units, report = _ai_batch_qbit_units(qbit_inventory(cancel_event), log, cancel_event, file_ids)
            except Exception as ex:
                return _ai_batch_source_unverified(state, ex, log, update_state, cancel_event)
            report["filter"] = {k: _s(v) for k, v in (qbit_filter or {}).items() if _s(v)}
            state["source_report"] = report
            for folder, files in units.items():
                fs = _ai_batch_folder_state(batch_job_id, folder)
                fs.update(source_mode="qbittorrent", source_files=files, source_file_ids=file_ids[folder])
                folder_states[_ai_batch_folder_id(folder)] = fs
        elif source == "local":
            unreadable: List[str] = []
            folders = _ai_batch_find_audio_dirs(scan_path, log, unreadable)
            state["folders_unreadable"] = len(unreadable)
            log.append(f"folders discovered count: {len(folders)}")
            for folder in folders:
                fid = _ai_batch_folder_id(folder)
                folder_states[fid] = _ai_batch_folder_state(batch_job_id, folder)
            report = {"source": "local", "units": len(folders),
                      "exclusions": {"unreadable": len(unreadable)} if unreadable else {}}
        else:
            raise ValueError(f"Unknown import source: {source}")
        # One summary instead of a line per queued folder; each folder's detail is in its state.
        log.append(_ai_batch_source_summary_line(report))
    else:
        log.append(f"loaded existing batch with {len(folder_states)} folder state(s)")
        pending_review_paths = _pending_review_path_set()
        requeued = 0
        terminal = 0
        for fid, folder in list(folder_states.items()):
            src = folder.get("source_folder", "")
            status = _ai_batch_effective_folder_status(folder)
            if retry_failed and status in _AI_BATCH_RETRYABLE_FOLDER_STATUSES:
                prior_retries = int(folder.get("retry_count") or 0)
                if prior_retries >= _AI_BATCH_MAX_FOLDER_RETRIES:
                    # Status/failure_reason are deliberately left as-is
                    # ("failed"/"timed_out"/etc) rather than switched to a
                    # new status value: the existing operator UI already
                    # renders that status as an attention-needing failure,
                    # and switching to an unrecognized status risks the
                    # folder silently disappearing from the attention list.
                    # retry_exhausted/manual_review_required are the signal
                    # that further automatic retry_failed=true calls must
                    # not touch this folder (see _ai_batch_recompute_counts'
                    # folders_retryable exclusion below).
                    _ai_batch_mark_folder(
                        state, fid,
                        retry_exhausted=True,
                        max_retries=_AI_BATCH_MAX_FOLDER_RETRIES,
                        manual_review_required=True,
                        current_step=f"retry limit ({_AI_BATCH_MAX_FOLDER_RETRIES}) reached; needs manual review",
                    )
                    terminal += 1
                    continue
                folder.update({
                    "status": "ai_queued",
                    "current_step": "retryable failure requeued",
                    "ai_suggest_status": "queued",
                    "failure_reason": "",
                    "ai_suggest_error": "",
                    "retry_count": prior_retries + 1,
                })
                requeued += 1
                continue
            if status in _AI_BATCH_UNFINISHED_FOLDER_STATUSES and _pending_review_path_key(src) in pending_review_paths:
                _ai_batch_mark_folder(state, fid, status="review_created", current_step="review item already exists", review_item_id=fid)
                terminal += 1
                continue
            # A legacy "ai_running" folder was already timed out by
            # _ai_batch_reconcile_state (_ai_batch_mark_stale_ai_running_folders).
            if status in _AI_BATCH_UNFINISHED_FOLDER_STATUSES:
                # Queued, interrupted mid-import, or a cached AI decision from
                # before phase B: run the deterministic stages again. A folder
                # Beets already imported is caught by the library check.
                folder.pop("ai_result", None)
                folder.update({"status": "ai_queued", "current_step": "requeued by recovery"})
                requeued += 1
            else:
                terminal += 1
        log.append(f"Reconciled state: {terminal} terminal, {requeued} requeued")
    _ai_batch_commit(state, update_state)
    if state.get("status") in _AI_BATCH_TERMINAL_STATUSES:
        log.append("No unfinished folder work remains; batch is terminal.")
        return _ai_batch_public_state(state)

    run_status = _ai_batch_run_folders(state, log, cancel_event, update_state, stage_cleanup)
    if run_status in {"canceled", "paused"}:
        _invalidate_lib_cache()
        return _ai_batch_public_state(state)

    state["current_step"] = "finishing batch"
    _ai_batch_commit(state, update_state)
    summary = _ai_batch_process_decisions(state, log, cancel_event, update_state, stage_cleanup)
    _invalidate_lib_cache()
    if summary.get("imported"):
        _trigger_plex_refresh(log, workflow="batch")

    if state.get("status") not in {"canceled", "paused"}:
        _ai_batch_recalculate_batch_state(state, log)
        if state.get("status") not in _AI_BATCH_TERMINAL_STATUSES:
            state["completed_at"] = time.time()
            state["status"] = "completed_with_warnings" if state.get("folders_attention") else "completed"
            state["current_step"] = "completed with warnings" if state.get("folders_attention") else "completed"
            state["batch_summary"] = _ai_batch_terminal_summary(state)
        log.append("batch completed with warnings" if state.get("status") == "completed_with_warnings" else "batch completed")
        log.append(
            f"Done: {summary.get('imported', 0)} imported, {summary.get('already', 0)} skipped already in library, "
            f"{summary.get('queued', 0)} queued for review, {summary.get('warnings', 0)} warning(s), "
            f"{summary.get('replacements', 0)} replacement handoff(s), {summary.get('errors', 0)} true failure(s), "
            f"{summary.get('skipped', 0)} skipped, {summary.get('missing', 0)} source missing"
        )
        _ai_batch_commit(state, update_state)
    return _ai_batch_public_state(state)


# ── Recent imports (History tab) ─────────────────────────────────────────────
# Lives here, the lowest layer with an import completion path (batch import);
# import_service and routes_import record through it too (F9).

_RECENT_IMPORTS_FILE = WEB_MANAGER_DATA_DIR / "recent_imports.json"
_migrate_legacy_config_state(Path("/config/recent_imports.json"), _RECENT_IMPORTS_FILE)


_recent_imports_lock = threading.Lock()


def _record_recent_import(artist: str, album: str, year: int,
                          track_count: int, mb_albumid: str, aldir: str,
                          album_id: int = 0, mb_releasegroupid: str = "", *, transaction_id: str = ""):
    """Append an album-level entry to the recent imports log. ``transaction_id``
    is the confirmed import that created it, so a rollback removes exactly
    this row (QA-N4)."""
    entry = {
        "artist": artist,
        "album": album,
        "year": year,
        "tracks": track_count,
        "mb_albumid": mb_albumid,
        # WB-01: the library album and its canonical identity, for linking.
        "album_id": int(album_id or 0),
        "mb_releasegroupid": mb_releasegroupid,
        "aldir": aldir,
        "imported_at": int(time.time()),
    }
    if transaction_id:
        entry["transaction_id"] = transaction_id
    with _recent_imports_lock:
        try:
            existing = _load_recent_imports_strict()
        except RecentImportsUnreadable:
            existing = _set_aside_corrupt_recent_imports()
        existing.insert(0, entry)
        atomic_write_json(_RECENT_IMPORTS_FILE, existing[:100], indent=2)


class RecentImportsUnreadable(RuntimeError):
    """The History file is not a readable JSON list; nothing was changed."""


def _load_recent_imports_strict() -> List[Any]:
    """The History rows for a load-modify-write. A torn or malformed file is
    an error the caller retries, never an empty History it would then save
    over the original (#893 review F6). Hold ``_recent_imports_lock``."""
    if not _RECENT_IMPORTS_FILE.exists():
        return []
    try:
        data = json.loads(_RECENT_IMPORTS_FILE.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise RecentImportsUnreadable("the Recently Imported file is not valid JSON") from exc
    if not isinstance(data, list):
        raise RecentImportsUnreadable("the Recently Imported file is not a list")
    return data


def _set_aside_corrupt_recent_imports() -> List[Any]:
    """Move an unreadable History file aside as
    ``recent_imports.json.corrupt-<ts>`` so recording can go on with a fresh
    one (#893 N7). Only the recorder does this; a rollback's fenced step
    still raises on a torn read and retries. Hold ``_recent_imports_lock``."""
    # A unique name, created without ever replacing an earlier one (N-D):
    # O_EXCL fails if the name exists. A copy, not a hard link, so a data
    # folder on a filesystem without hard links works too (R3-10); the
    # original name goes only once the copy is on disk.
    aside = _RECENT_IMPORTS_FILE.with_name(
        f"{_RECENT_IMPORTS_FILE.name}.corrupt-{int(time.time())}-{uuid.uuid4().hex[:8]}")
    data = _RECENT_IMPORTS_FILE.read_bytes()
    fd = os.open(aside, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.unlink(_RECENT_IMPORTS_FILE)
    _app_logger.warning("The Recently Imported file was unreadable; kept it as %s and started a new one.", aside.name)
    return []


def _recent_import_fingerprint(entry: Any) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _recent_import_target(transaction_id: str, mb_albumid: str = "", aldir: str = "") -> Optional[Dict[str, Any]]:
    """Which History row a rolled-back import removes, as an exact identity:
    ``{"fingerprint", "count"}``, the row's content hash and how many rows
    with that content the file holds now. None when there is no such row.

    The row recorded with ``transaction_id`` (QA-N4); for a transaction from
    before rows carried the id, the newest legacy row (no id) with this
    release and folder. A row that names another transaction is never it."""
    with _recent_imports_lock:
        existing = _load_recent_imports_strict()
        row = next((e for e in existing if transaction_id and isinstance(e, dict)
                    and e.get("transaction_id") == transaction_id), None)
        if row is None and mb_albumid and aldir:
            row = next((e for e in existing if isinstance(e, dict)
                        and not e.get("transaction_id") and e.get("mb_albumid") == mb_albumid
                        and os.path.normpath(str(e.get("aldir") or "")) == os.path.normpath(aldir)), None)
        if row is None:
            return None
        fingerprint = _recent_import_fingerprint(row)
        return {"fingerprint": fingerprint, "row": row,
                "count": sum(1 for e in existing if _recent_import_fingerprint(e) == fingerprint)}


def _forget_recent_import_target(target: Dict[str, Any]) -> bool:
    """Remove the row ``target`` names, once. While the file still holds as
    many rows with that content as when the target was taken, one goes;
    fewer means an earlier attempt already removed it, so a retry after a
    crash never removes a second identical row (#893 review F5). The file is
    replaced atomically. True when the row is gone."""
    fingerprint, count = str(target.get("fingerprint") or ""), int(target.get("count") or 0)
    row = target.get("row")
    with _recent_imports_lock:
        existing = _load_recent_imports_strict()
        # The full row (transaction id included) must match, not only its
        # hash (N6); a target pinned before rows were kept has none.
        matches = [i for i, e in enumerate(existing) if _recent_import_fingerprint(e) == fingerprint
                   and (row is None or e == row)]
        if len(matches) < count or not matches:
            return True
        del existing[matches[0]]
        atomic_write_json(_RECENT_IMPORTS_FILE, existing, indent=2)
        return True


def _forget_recent_import(transaction_id: str, mb_albumid: str = "", aldir: str = "") -> bool:
    """Drop the History row of an import that was rolled back (Q1b-D13), in
    one go. True when a row was removed."""
    target = _recent_import_target(transaction_id, mb_albumid, aldir)
    return bool(target) and _forget_recent_import_target(target)


def _record_recent_import_for_album(album_id: Any, log: List[str], *, mb_albumid: str = "", aldir: str = "",
                                    transaction_id: str = "") -> None:
    """One History row for an album an import just added. Reads the album
    back from Beets for artist/album/year/tracks; a failed read still records
    the folder. Never fails the import.

    With ``transaction_id`` the write runs only while that import still
    stands (``while_import_stands``, #893 review F7); the Beets reads happen
    before, so the transaction store lock is held only for the file write
    (N3)."""
    try:
        artist, album, year, tracks, rgid = "", Path(aldir).name if aldir else "", 0, 0, ""
        if album_id:
            try:
                row = composite_workflows.get_album(int(album_id))
                items = composite_workflows.find_all_items_by_album_id(int(album_id)) or []
            except Exception:
                row, items = None, []
            tracks = len(items)
            if not aldir and items:
                aldir = str(Path(_s(items[0].get("path"))).parent)
            if row:
                artist = _s(row.get("albumartist"))
                album = _s(row.get("album")) or album or Path(aldir).name
                year = int(row.get("year") or 0)
                mb_albumid = mb_albumid or _s(row.get("mb_albumid"))
                rgid = _s(row.get("mb_releasegroupid")).strip().lower()

        def write() -> None:
            _record_recent_import(artist, album, year, tracks, mb_albumid, aldir,
                                  album_id=int(album_id or 0), mb_releasegroupid=rgid,
                                  transaction_id=transaction_id)

        if not transaction_id:
            write()
        elif not composite_workflows.while_import_stands(transaction_id, write):
            log.append("  [recent] The import was rolled back meanwhile; no History row was added.")
    except Exception as ex:
        log.append(f"  [recent] Warning: {ex}")


def _ai_import_folder(folder_path: str, mb_albumid: str, suggestion: dict,
                      log: list, cancel_event=None, *, copy_source: bool = False):
    """Import a folder as a specific MB release through Beets' own importer
    (confirmed import), which tags, writes and places the files. Web Manager
    does not retag the result (ARCH-024). A preserved torrent source is
    copied, never moved, and so is a folder holding a hardlinked file (checked
    before audio validation, #594); ``copy_source`` forces a copy too.
    Runs directly -- safe for background threads."""
    if _pending_review_is_quality_upgrade(folder_path):
        raise RuntimeError(QUALITY_UPGRADE_INFORMATIONAL["error"])
    torrent_source = _preserve_torrent_source_path(folder_path)
    if torrent_source:
        log.append("  [torrent] Protected source detected; Beets copies it, "
                   "leaving the qBittorrent source in place.")
    preserve_torrent_source = copy_source or torrent_source

    # ── Step 1: confirmed_import_v1 (Plan -> Apply) with the AI-reviewed,
    # human/AI-approved release ──────────────────────────────────────────
    # Wave 26 correction: this previously called composite_workflows.reimport_source
    # (POST /imports/reimport, reimport_source_atomic's
    # verify_deterministic_identity() gate) -- the exact same trust-model
    # mismatch Wave 25 already fixed for import_folder_with_id.
    # verify_deterministic_identity() requires the source audio's OWN
    # embedded MusicBrainz tags to already match the target; AI-suggested
    # candidates are by construction reviewed matches for PREVIOUSLY-
    # UNTAGGED source audio, which never has that by construction. Fixed
    # to compose confirmed_import_v1 (create_confirmed_import_plan /
    # execute_confirmed_import_apply via plan_confirmed_import /
    # apply_confirmed_import), which binds authorization to an immutable
    # source-manifest digest + this already-resolved concrete Release ID
    # + best-effort track/fingerprint alignment instead of pre-existing
    # embedded tags -- exactly import_folder_with_id's own composition.
    # reimport_source_atomic()/verify_deterministic_identity() themselves
    # remain untouched and still correctly gate genuine reimports of
    # already-tagged library content elsewhere.
    #
    # This also eliminates the dead code this replaced: a temp Beets
    # config (`/tmp/beets_ai_batch.yaml`, including the ENGINE's own
    # /config/config.yaml) was written here and assigned to a `base`
    # command-array variable that was never actually passed to any
    # subprocess call in this function -- the real import always ran
    # through the (wrong-trust-model) reimport_source() HTTP call, not a
    # locally-executed `beet` invocation. The Web Manager has no local
    # Beets binary/engine config to invoke in the two-service topology in
    # the first place.
    # The AI-chosen candidate is imported as chosen: never swapped for another
    # Release (or Release Group) here.
    # #594: the hardlink check runs before validation, so a rejected
    # hardlinked file is kept, never quarantined or deleted.
    if not preserve_torrent_source and _has_hardlinked_file(folder_path):
        preserve_torrent_source = True
        log.append("  Hardlinked source (another copy shares these files): copying instead of moving.")
    _validate_import_source_audio(folder_path, log, reject_downloads=True,
                                  preserve_source=preserve_torrent_source)
    mb_identity = _fetch_mb_release_tracklist(mb_albumid, log)
    if not mb_identity.get("ok"):
        raise RuntimeError(
            "The selected MusicBrainz release could not be loaded. Import was not started."
        )
    resolved_releasegroupid = _s(mb_identity.get("release_group") or "").strip().lower()
    if not resolved_releasegroupid:
        raise RuntimeError("The Release Group of the selected MusicBrainz release is unknown, so the "
                           "import could not be verified. Import was not started.")
    log.append(f"[import] Canonical MusicBrainz release-group ID: {resolved_releasegroupid}")

    plan_res = composite_workflows.plan_confirmed_import({
        "source_folder": folder_path,
        "mb_albumid": mb_albumid,
        "mb_releasegroupid": resolved_releasegroupid,
        "mb_release_group_resolved": resolved_releasegroupid,
        "mb_tracks": mb_identity.get("tracks") or [],
        "use_move": not preserve_torrent_source,
    })
    if not plan_res.get("ok"):
        raise RuntimeError(f"Import planning failed: {plan_res.get('error') or 'unknown error'}")
    try:
        atomic_res = composite_workflows.apply_confirmed_import(plan_res["operation_id"])
    except (BeetsError, BeetsUnavailableError) as ex:
        diag = getattr(ex, "diagnostics", None) or {}
        if diag.get("returncode") is not None:
            log.append(f"  Native Beets exit code: {diag['returncode']}")
        if diag.get("stdout_excerpt"):
            log.append(f"  Native Beets stdout: {diag['stdout_excerpt']}")
        if diag.get("stderr_excerpt"):
            log.append(f"  Native Beets stderr: {diag['stderr_excerpt']}")
        raise RuntimeError(f"Beets import failed: {ex}")
    if not atomic_res.get("ok"):
        kept = atomic_res.get("album_ids") or []
        msg = f"Beets import failed: {atomic_res.get('error', 'confirmed import apply failed')}"
        if kept:  # verification failed after Beets imported: the rows stay
            msg += f" Album_id {', '.join(str(i) for i in kept)} was left in the library for review."
        err = RuntimeError(msg)
        err.kept_album_ids = kept  # type: ignore[attr-defined]  # read by the batch review queue
        raise err

    # Beets applied the release; apply_confirmed_import verified exactly one
    # new album with that Release ID and Release Group.
    aid = int(atomic_res["album_id"])
    log.append(f"  Beets imported album_id={aid} as release {mb_albumid} (verified).")
    try:
        return _ai_import_folder_after_apply(aid, folder_path, mb_albumid, suggestion, log, cancel_event,
                                             operation_id=_s(atomic_res.get("operation_id")))
    except Exception as ex:
        # The album is committed: every later failure (cancel, identity
        # read-back, artwork, bookkeeping) carries it, so the caller records the
        # kept album instead of "nothing was imported" and a retry never imports
        # the folder a second time (#894 review).
        if not getattr(ex, "kept_album_ids", None):
            ex.kept_album_ids = [aid]  # type: ignore[attr-defined]
        raise


def _ai_import_folder_after_apply(aid: int, folder_path: str, mb_albumid: str, suggestion: dict,
                                  log: list, cancel_event=None, operation_id: str = "") -> Dict[str, Any]:
    """Everything ``_ai_import_folder`` does once Beets committed ``aid``
    (``operation_id``: the confirmed-import transaction, #893 F7)."""
    if cancel_event and cancel_event.is_set():
        raise RuntimeError("cancelled")

    # ── Step 4: verify persisted identity, then fetch artwork ────────────────
    art_outcome = _fetch_artwork_after_retag(int(aid), mb_albumid, log, cancel_event=cancel_event)
    identity_verified = art_outcome["identity_verified"]
    artwork_status = art_outcome["artwork_status"]
    artwork_retryable = art_outcome["artwork_retryable"]

    # Record AI match in history
    if suggestion:
        try:
            _record_ai_match(folder_path, suggestion)
        except Exception:
            pass

    # The History row fences itself by the transaction id (#893 F7, N3).
    _record_recent_import_for_album(aid, log, mb_albumid=mb_albumid,
                                    transaction_id=operation_id)
    # #893 review F7: never after a rollback of this import won the race.
    if not composite_workflows.while_import_stands(operation_id,
                                                   lambda: _remove_pending_review_for_path(folder_path, log)):
        log.append("  [bookkeeping] The import was rolled back meanwhile; History and Review were left as the rollback set them.")
    try:
        imported_album = lib.get_album(int(aid))
        if imported_album:
            _auto_merge_case_duplicate_artist_folder(
                str(MUSIC_ROOT), _s(getattr(imported_album, "albumartist", "") or ""), log,
            )
    except Exception as ex:
        log.append(f"  [auto-dedup] artist-folder check skipped: {ex}")
    _invalidate_lib_cache()
    _trigger_plex_refresh(log, workflow="batch")
    if artwork_status in ("fetched", "already_present"):
        log.append("  ✓ Done")
    else:
        log.append("  ✓ Done (metadata); artwork needs retry")
    return {
        "album_id": int(aid),
        "metadata_imported": True,
        "identity_verified": identity_verified,
        "artwork_status": artwork_status,
        "artwork_retryable": artwork_retryable,
    }


def _auto_merge_case_duplicate_artist_folder(root: str, albumartist: str,
                                             log: Optional[List[str]] = None) -> bool:
    """Call right after an import lands a new album folder. If the artist
    folder that import just used is a case/punctuation-only duplicate of an
    existing one (e.g. "aaliyah" vs "Aaliyah"), merge it into the existing
    folder immediately instead of leaving a new duplicate for someone to
    notice later. Skips the MusicBrainz canonical-name lookup so it stays
    cheap enough to run after every import without a network round trip;
    the manual Clean-page merge (which does use MusicBrainz) still runs
    the occasional slower pass for names it doesn't catch this way."""
    name = _s(albumartist).strip()
    if not name:
        return False
    key = _artist_folder_key(name)
    if not key:
        return False
    try:
        groups = _scan_artist_folder_groups(root, use_musicbrainz=False, only_keys={key})
    except Exception as ex:
        if log is not None:
            log.append(f"  [auto-dedup] artist-folder check skipped: {ex}")
        return False
    if not groups:
        return False
    merge_log: List[str] = []
    try:
        summary = _apply_artist_folder_groups(root, [key], False, merge_log, use_musicbrainz=False)
    except Exception as ex:
        if log is not None:
            log.append(f"  [auto-dedup] artist-folder merge failed: {ex}")
        return False
    if summary.get("ok") is False:
        if log is not None:
            log.append(f"  [auto-dedup] artist-folder merge not performed: {summary.get('error')}")
        return False
    if log is not None and summary.get("folders"):
        log.append(f"  [auto-dedup] Merged {summary['folders']} duplicate artist folder(s) for '{name}' "
                    f"found on disk (case/punctuation variant of an existing folder).")
    return bool(summary.get("folders"))


# Legacy JSON folded into the SQLite store by migrate_legacy_files() at
# startup; move it to the new home first so that migration still finds it.
_AI_REVIEW_DECISIONS_FILE = WEB_MANAGER_DATA_DIR / "ai_review_decisions.json"
_migrate_legacy_config_state(Path("/config/ai_review_decisions.json"), _AI_REVIEW_DECISIONS_FILE)


_AI_BATCH_AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aiff", ".wv", ".ape"}


_AI_BATCH_FORMAT_POLICY_HANDLED_MESSAGE = _MUSIC_FORMAT_POLICY_HANDLED_MESSAGE
