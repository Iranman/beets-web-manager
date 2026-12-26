"""Import Review queue: pending reviews, origins, revalidation and auto-import (ARCH-001).
"""

from __future__ import annotations

import json, os, stat, time, uuid
from backend.matching import AcoustIDStatus
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from backend.app_runtime import _app_logger, AUDIO_EXT, EDITABLE_FIELDS, MUSIC_ROOT, _MB_TRACK_PREFLIGHT_MATCH_THRESHOLD, _MB_UUID_RE, _extract_mb_uuid, _s
from backend.ai_service import _ai_artist_mismatch_reason, _compact_track_ai_candidate, _run_ai_release_preflight
from backend.import_service import IMPORT_REVIEW_AUTO_IMPORT_CONFIDENCE_THRESHOLD, _IMPORT_REVIEW_IMPORTABLE_STATUSES, _import_review_auto_lock, _import_review_auto_state, _import_review_auto_update, _source_stat_identity, evaluate_import_eligibility, start_folder_import_with_id
from backend.library_service import _album_folder_for_album_id, _folder_import_track_count, _target_preview_year
from backend.ai_evidence_service import _enrich_track_ai_candidate
from backend.pending_review_store import _AI_PENDING_FILE, _ai_pending_lock, _load_pending_reviews, _read_pending_snapshot, _save_pending_reviews, _trusted_stored_review_path
from backend.ai_batch_state_service import _MUSIC_FORMAT_POLICY_REVIEW_NOTE, _is_music_format_policy_handled_error
from backend.import_reconciliation_service import _import_review_auto_job_for_key, _resolve_import_review_selected_audio_file, _review_paths_equal, _review_status_key
from backend.import_review_decision import pending_ai_auto_import_verdict
from backend.app_runtime import _path_has_symlink_component_under, _path_is_under, _path_lexically_under, _redact_security_text
from helpers_mb import _fetch_mb_recording_details, _resolve_release_group_to_release, _mb_release_group_candidates
from backend.beets_adapter import lib
from backend.acoustid_service import ACOUSTID_FAILURE_MESSAGES, _album_track_fingerprint_check, _album_track_norm
import backend.acoustid_service as _acoustid_service
from backend.slskd_service import _slskd_title_guess_from_name
import backend.provider_boundary as provider_boundary
import backend.recovery_carrier as recovery_carrier
from backend.matching_service import _ai_api_key, _audio_position_from_path, _best_album_track_match, _compact_preflight, _fetch_mb_release_tracklist, _preflight_identity_refused_text, _preflight_match_ratio, _preflight_rejection_reason
from backend.app_runtime import jobs
from backend.serializers import _review_path_text, _import_review_cleanup_roots, _import_review_path_text_error, _json_from_flask_response, _normalize_review_origin_type, _resolve_import_review_source_path
from backend.pending_review_store import _import_review_folder_signature
from backend.pending_review_store import _finalize_pending_review_format_policy_rejection, _mark_pending_review_status

# ── ARCH-001 extracted code ──


def _metadata_transaction_pending_fields(tx: Dict[str, Any]) -> Dict[str, Any]:
    metadata = tx.get("metadata") or {}
    fields = metadata.get("pending_fields") if isinstance(metadata.get("pending_fields"), dict) else {}
    editable = {field for field, _label in EDITABLE_FIELDS}
    cleaned = {str(k): v for k, v in fields.items() if str(k) in editable}
    if cleaned:
        return cleaned
    changes = tx.get("changes") or []
    if not changes:
        return {}
    diff_rows = changes[0].get("metadata_diff") or []
    return {
        str(row.get("field")): row.get("new")
        for row in diff_rows
        if row.get("changed") and str(row.get("field")) in editable
    }


def _resolve_import_review_folder_path(raw: Any, *, allow_music: bool = False) -> Tuple[Optional[Path], Optional[str]]:
    error = _import_review_path_text_error(raw, allow_relative=False)
    if error:
        return None, error
    folder = Path(_review_path_text(raw))
    try:
        music_root = MUSIC_ROOT.resolve(strict=False)
    except Exception:
        music_root = MUSIC_ROOT
    if folder == music_root or _path_lexically_under(folder, music_root):
        if not allow_music:
            return None, "Review file cleanup cannot modify the music library."

    matched_root: Optional[Path] = None
    for root in _import_review_cleanup_roots(allow_music=allow_music):
        if folder == root:
            return None, "Refusing to operate on an approved root."
        if _path_lexically_under(folder, root):
            matched_root = root
            break
    if matched_root is None:
        return None, "Review folder is outside the allowed cleanup roots."

    if _path_has_symlink_component_under(folder, matched_root):
        return None, "Review folder cannot contain symlink components."
    if folder.is_symlink():
        return None, "Review folder cannot be a symlink."
    if not folder.exists() or not folder.is_dir():
        return None, "Review folder does not exist."
    try:
        resolved = folder.resolve(strict=False)
    except Exception:
        return None, "Invalid review folder path."
    if resolved == matched_root:
        return None, "Refusing to operate on an approved root."
    if not _path_is_under(resolved, matched_root):
        return None, "Review folder is outside the allowed cleanup roots."
    return resolved, None


def _trusted_import_review_cleanup_destination(path: Path) -> Tuple[Optional[Path], Optional[str]]:
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        return None, "Cleanup destination is unsafe."
    try:
        root = Path(os.environ.get("IMPORT_REVIEW_QUARANTINE_DIR", "/config/import_review_quarantine"))
        dest = _import_review_cleanup_destination(path)
    except Exception:
        return None, "Cleanup destination is unsafe."
    if dest == root or not _path_lexically_under(dest, root):
        return None, "Cleanup destination is unsafe."
    if _path_has_symlink_component_under(dest, root, include_leaf=False):
        return None, "Cleanup destination is unsafe."
    try:
        root_resolved = root.resolve(strict=False)
        dest_resolved = dest.resolve(strict=False)
    except Exception:
        return None, "Cleanup destination is unsafe."
    if dest_resolved == root_resolved or not _path_is_under(dest_resolved, root_resolved):
        return None, "Cleanup destination is unsafe."
    return dest_resolved, None


def _import_review_cleanup_destination(path: Path) -> Path:
    root = Path(os.environ.get("IMPORT_REVIEW_QUARANTINE_DIR", "/config/import_review_quarantine"))
    return root / time.strftime("%Y%m%d") / path


def _review_blocked_metadata(status: Any,
                             reason: Any = "",
                             suggestion: Optional[Dict[str, Any]] = None,
                             evidence: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    status_text = _s(status).strip()
    status_key = _review_status_key(status_text)
    reason_text = _s(reason).strip()
    suggestion = suggestion if isinstance(suggestion, dict) else {}
    evidence = evidence if isinstance(evidence, dict) else {}
    preflight = evidence.get("preflight") or suggestion.get("preflight") or {}
    preflight = preflight if isinstance(preflight, dict) else {}
    kept = [a for a in (suggestion.get("kept_album_ids") or evidence.get("kept_album_ids") or []) if a]
    if kept:
        # Beets already imported this folder (#894 review): importing it again
        # would create a duplicate album, so the row never offers an import.
        return {"reason": (f"Already imported as album_id {', '.join(str(a) for a in kept)}; "
                           "importing this folder again would duplicate it."),
                "next_action": "Check the album in Library, then remove this review item."}

    blocked_statuses = {
        "blocked",
        "not_importable",
        "policy_rejected",
        "format_policy_rejected",
        "review_required",
        "target_blocked",
    }
    blocked = status_key in blocked_statuses or "blocked" in status_key
    if not blocked:
        return {"reason": "", "next_action": ""}

    block_reason = reason_text or _s(preflight.get("reason") or preflight.get("error") or "")
    if not block_reason:
        if preflight.get("acoustid_mismatch"):
            block_reason = "AcoustID fingerprint mismatch requires review before import."
        elif preflight and preflight.get("ok") is False:
            block_reason = "Tracklist preflight failed; review is required before import."
        elif status_text:
            block_reason = status_text
        else:
            block_reason = "Review required before import."

    lower = block_reason.casefold()
    if "music format preferences" in lower or "format policy" in lower:
        next_action = "Choose another source or update Music Format Preferences before retrying."
    elif "identity was not verified" in lower or "identity not verified" in lower:
        # The tracklist matched; never suggest deleting a correct album's audio.
        next_action = "Review the identity evidence, then confirm the match by hand or choose another candidate."
    elif "acoustid" in lower or "fingerprint" in lower or "audio" in lower:
        next_action = "Verify the audio evidence; delete the source folder if the audio is wrong."
    elif "release group" in lower or "musicbrainz" in lower or "mbid" in lower:
        next_action = "Select or paste a valid MusicBrainz Release Group ID."
    elif "preflight" in lower or "tracklist" in lower or "track" in lower:
        next_action = "Choose a release whose tracklist matches the files."
    else:
        next_action = "Resolve this review item before importing."
    return {"reason": block_reason, "next_action": next_action}


def _review_item_origin_type(row: Dict[str, Any]) -> str:
    return _normalize_review_origin_type(row.get("origin_type"))


def _review_queue_status_matches(row: Dict[str, Any], status_filter: str) -> bool:
    status = _review_status_key(status_filter)
    if not status or status == "all":
        return True
    row_type = _s(row.get("type"))
    if status in {"pending_ai", "skipped", "library_no_mb"}:
        return row_type == status
    preflight = ((row.get("evidence") or {}).get("preflight") or {}) if isinstance(row.get("evidence"), dict) else {}
    status_key = _review_status_key(row.get("status_key") or row.get("status"))
    if status == "audio_mismatch":
        return bool(preflight.get("acoustid_mismatch"))
    if status == "failed":
        return status_key in {"failed", "preflight_failed", "import_failed", "auto_enqueue_failed"} or preflight.get("ok") is False
    if status == "blocked":
        return bool(row.get("blocked_reason")) or status_key in {
            "blocked", "not_importable", "target_conflict", "purge_required",
            "duplicate_only", "duplicate_cleanup", "no_verified_tracks", "format_policy_rejected",
        }
    if status == "no_candidate":
        return row_type == "pending_ai" and not row.get("mb_valid") and not row.get("mb_albumid")
    if status == "ready":
        not_ready_statuses = {
            "auto_enqueue_failed", "import_enqueueing", "import_queued", "no_verified_tracks",
            "format_policy_rejected", "failed", "preflight_failed", "import_failed", "blocked", "not_importable",
        }
        return (
            row_type == "pending_ai"
            and status_key not in not_ready_statuses
            and bool(row.get("mb_valid"))
            and not row.get("blocked_reason")
            and preflight.get("ok") is not False
            # ARCH-005: a refused deterministic verdict is never counted/filtered
            # as Ready (the verdict is the sole authority for the Ready state).
            and pending_ai_auto_import_verdict(row) is not False
        )
    return True


def _import_review_suggestion_is_stale(item: Dict[str, Any]) -> bool:
    """True if a stored AI Suggest result's folder_signature no longer
    matches the folder's current contents. An empty stored signature is
    inconclusive (older items predate this field), not stale — don't
    false-positive on those."""
    item = item or {}
    suggestion = item.get("suggestion") if isinstance(item.get("suggestion"), dict) else {}
    stored_sig = _s(suggestion.get("folder_signature") or item.get("folder_signature") or "")
    path = _s(item.get("path") or "")
    if not stored_sig or not path:
        return False
    return _import_review_folder_signature(path) != stored_sig


# PR3/Lane C: a clean, UI-ready projection of the ranked folder candidates the
# deterministic identifier already produced (backend.matching.folder_identity.
# rank_folder_candidates, stored verbatim at
# evidence.deterministic_decision.candidates by ai_service.review). This only
# RESHAPES that stored evidence -- it never re-ranks, re-scores or calls MB, so
# it stays a pure function of the review item's evidence. Caps bound the payload
# for a pathological folder; real folders have a handful of release groups.
_ALT_CANDIDATE_CAP = 8
_ALT_PER_TRACK_CAP = 120


def _alt_int(value: Any) -> int:
    """Best-effort int for a stored numeric field. The serializer is a pure,
    total projection rendered inside the Review-queue loop (which only logs on
    error), so a single malformed evidence blob must never raise -- that would
    drop this item and every later pending row from the queue. A non-numeric
    value (including a non-finite float like inf/nan) degrades to 0, matching
    the surrounding ``or 0`` intent."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _alt_candidate_score(candidate: Dict[str, Any]) -> float:
    """The canonical 0..1 match score for one ranked candidate, read from the
    representative release's canonical_match (never recomputed). Every nested
    hop is isinstance-guarded, not just ``or {}``: a truthy non-dict (e.g. a
    corrupted/legacy ``matching_decision`` list) would otherwise raise on
    ``.get`` and -- via the queue's single outer try/except -- silently drop
    this row and every later one (same totality contract as ``_alt_int``)."""
    md = candidate.get("matching_decision")
    md = md if isinstance(md, dict) else {}
    ev = md.get("evidence")
    ev = ev if isinstance(ev, dict) else {}
    canonical = ev.get("canonical_match")
    canonical = canonical if isinstance(canonical, dict) else {}
    try:
        return round(float(canonical.get("score") or 0.0), 6)
    except (TypeError, ValueError, OverflowError):
        return 0.0


#: The queue's default stored status. Nothing waits on AI: the import is
#: deterministic (#288) and AI only runs when a person asks for it, so the row
#: is served as needing a decision (PD-09 / Q1 D07).
REVIEW_PENDING_STATUS_LABEL = "Needs match"

_NO_AI_NEXT_STEP = "decide each item with Find Match or a MusicBrainz ID; AI is optional and never required."


def review_ai_availability() -> Dict[str, Any]:
    """PD-09: is the optional AI helper usable for Review right now?
    ``{"available", "code", "reason", "next_step"}``. Codes: ``available``,
    ``not_configured`` (no key), ``rejected`` (the provider refused the last
    call: bad key, HTTP 401/402/403 -- e.g. no credit) and ``unavailable``
    (outage, rate limit, timeout). Reads the in-process provider health only;
    never calls the provider. AI is never needed to decide an item."""
    if not _ai_api_key():
        return {"available": False, "code": "not_configured",
                "reason": "No AI provider is configured, so no review item is waiting on AI.",
                "next_step": _NO_AI_NEXT_STEP[0].upper() + _NO_AI_NEXT_STEP[1:]}
    row = provider_boundary.provider_health().get("ai") or {}
    outcome = _s(row.get("last_outcome"))
    status = row.get("last_status_code")
    if outcome in {"authentication_error", "not_configured"} or (outcome == "rejected" and status in (401, 402, 403)):
        code = f" (HTTP {status})" if status else ""
        return {"available": False, "code": "rejected",
                "reason": f"The AI provider refused the last request{code}, so AI suggestions cannot run.",
                "next_step": "Check the AI provider key and account in Settings (HTTP 402 usually means the "
                             "account has no credit), or " + _NO_AI_NEXT_STEP}
    if outcome in {"unavailable", "rate_limited", "transient_error"}:
        return {"available": False, "code": "unavailable",
                "reason": "The AI provider did not answer the last request (outage, timeout or rate limit).",
                "next_step": "Try AI again later, or " + _NO_AI_NEXT_STEP}
    return {"available": True, "code": "available", "reason": "", "next_step": ""}


def _alt_candidate_matched(candidate: Dict[str, Any]) -> int:
    """Local tracks the stored alignment matched to a release track (proven
    or not). Same isinstance-guarded totality as ``_alt_candidate_score``."""
    md = candidate.get("matching_decision")
    md = md if isinstance(md, dict) else {}
    ev = md.get("evidence")
    ev = ev if isinstance(ev, dict) else {}
    canonical = ev.get("canonical_match")
    canonical = canonical if isinstance(canonical, dict) else {}
    if "target_tracks_matched" in canonical:
        return _alt_int(canonical.get("target_tracks_matched"))
    alignment = canonical.get("track_alignment")
    rows = alignment.get("assignments") if isinstance(alignment, dict) else None
    return sum(1 for a in (rows if isinstance(rows, list) else [])
               if isinstance(a, dict) and _s(a.get("status")) == "matched")


def _alt_candidate_per_track(candidate: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Per-track matched/failed/why for one candidate, sourced from the stored
    track_alignment (no MusicBrainz round-trip). The live, authoritative
    per-track view for a selected release stays GET /api/candidates/<id>/tracks;
    this is the cheap stored-evidence projection for the ranked alternatives."""
    # Every nested hop isinstance-guarded (not just ``or {}``): a truthy non-dict
    # anywhere in the chain would raise on ``.get`` and drop this + all later
    # queue rows. Lists are likewise coerced before iteration.
    md = candidate.get("matching_decision")
    md = md if isinstance(md, dict) else {}
    cev = md.get("evidence")
    cev = cev if isinstance(cev, dict) else {}
    canonical = cev.get("canonical_match")
    canonical = canonical if isinstance(canonical, dict) else {}
    alignment = canonical.get("track_alignment")
    alignment = alignment if isinstance(alignment, dict) else {}
    rows: List[Dict[str, Any]] = []
    assignments = alignment.get("assignments")
    for a in (assignments if isinstance(assignments, list) else []):
        if not isinstance(a, dict):
            continue
        conflicts = a.get("conflicts")
        warnings = a.get("warnings")
        reasons = (conflicts if isinstance(conflicts, list) else []) \
            or (warnings if isinstance(warnings, list) else [])
        rows.append({
            "position": _alt_int(a.get("target_index")) + 1,
            "local_title": _s(a.get("local_title")),
            "mb_title": _s(a.get("target_title")),
            "recording_id": _s(a.get("target_recording_id")),
            "status": _s(a.get("status")),
            "acoustid_status": _s(a.get("acoustid_status")),
            "is_deterministic": bool(a.get("is_deterministic")),
            "reason": "; ".join(str(r) for r in reasons if r),
        })
    unmatched = alignment.get("unmatched_local")
    for u in (unmatched if isinstance(unmatched, list) else []):
        if not isinstance(u, dict):
            continue
        rows.append({
            "position": None,
            "local_title": _s(u.get("local_title")),
            "mb_title": "",
            "recording_id": "",
            "status": "unmatched_local",
            "acoustid_status": "",
            "is_deterministic": False,
            "reason": _s(u.get("reason")) or "local file matched no release track",
        })
    missing = alignment.get("missing_tracks")
    for m in (missing if isinstance(missing, list) else []):
        if not isinstance(m, dict):
            continue
        rows.append({
            "position": _alt_int(m.get("track")) or None,
            "local_title": "",
            "mb_title": _s(m.get("title")),
            "recording_id": _s(m.get("recording_id") or m.get("mb_recording_id") or m.get("mb_trackid")),
            "status": "missing",
            "acoustid_status": "",
            "is_deterministic": False,
            "reason": "no local file matched this release track",
        })
    return rows[:_ALT_PER_TRACK_CAP]


def _alt_completeness(per_track: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Concise "is this folder complete?" projection from the best candidate's
    stored per-track alignment. Pure count of already-serialized rows -- no
    network, no re-ranking, no mutation. ``missing`` == release tracks with no
    local file; ``extra`` == local files that matched no release track (the same
    missing/extra semantics the #830 pinned-reject reason reports). The common
    owner complaint is an incomplete download (e.g. 1 of 14 tracks present), so
    the Review card can state that plainly instead of the generic no-match text.

    ``conflict`` == local files the alignment placed on a release slot whose
    evidence (e.g. AcoustID) contradicts that recording. They hold a slot, so
    they count toward the total, but they are NOT present tracks: counting them
    overstated "4 of 5 present" for a folder where only 2 files match.
    """
    rows = [r for r in (per_track if isinstance(per_track, list) else []) if isinstance(r, dict)]
    missing, extra, conflict = (sum(1 for r in rows if r.get("status") == s)
                                for s in ("missing", "unmatched_local", "conflict"))
    present = len(rows) - missing - extra - conflict
    total = present + missing + conflict
    incomplete = bool(total) and missing > 0
    notes = []
    if conflict:
        # Slot-level, not release-level: an acoustid_conflict file's fingerprint
        # may point at ANOTHER track of this same release.
        notes.append(f"{conflict} local file{'' if conflict == 1 else 's'} "
                     f"conflict{'s' if conflict == 1 else ''} with {'its' if conflict == 1 else 'their'} matched track")
    if extra:
        notes.append(f"{extra} extra local file{'' if extra == 1 else 's'} not on this release")
    note = f" ({'; '.join(notes)})" if notes else ""
    if incomplete:
        summary = f"Incomplete download — {present} of {total} tracks present{note}"
    elif conflict:
        summary = f"{present} of {total} tracks match this release{note}"
    else:
        # Only extra local files: a tracklist mismatch worth stating, not "incomplete".
        summary = notes[0] if notes and total else ""
    return {"tracks_present": present, "tracks_total": total, "extra_files": extra,
            "conflict_files": conflict, "incomplete": incomplete, "summary": summary}


def serialize_review_alt_candidates(evidence: Optional[Dict[str, Any]],
                                    *, include_per_track: bool = False) -> Dict[str, Any]:
    """Project evidence.deterministic_decision into the ranked alt-candidate
    contract the Import Review UI renders: the authoritative auto-import verdict
    (the "why"), the best verified Release Group, and every ranked Release Group
    with its deterministic rank, canonical score, verified track coverage,
    action_allowed/review_reasons and MusicBrainz URLs. Pure reshape of already
    stored evidence; no ranking, scoring or network here.
    """
    evidence = evidence if isinstance(evidence, dict) else {}
    det = evidence.get("deterministic_decision")
    det = det if isinstance(det, dict) else {}
    raw = det.get("candidates")
    raw = raw if isinstance(raw, list) else []
    auto = det.get("auto_import") if isinstance(det.get("auto_import"), dict) else {}

    out: List[Dict[str, Any]] = []
    best_rgid = ""
    first_cand: Optional[Dict[str, Any]] = None
    for cand in raw[:_ALT_CANDIDATE_CAP]:
        if not isinstance(cand, dict):
            continue
        if first_cand is None:
            first_cand = cand
        ev = cand.get("evidence") if isinstance(cand.get("evidence"), dict) else {}
        rgid = _s(cand.get("release_group_id"))
        rep = _s(cand.get("representative_release_id"))
        action_allowed = bool(ev.get("action_allowed"))
        if action_allowed and not best_rgid:
            best_rgid = rgid
        row = {
            "release_group_id": rgid,
            "representative_release_id": rep,
            "deterministic_rank": _alt_int(cand.get("deterministic_rank")),
            "ai_rank": cand.get("ai_rank"),
            "score": _alt_candidate_score(cand),
            "action_allowed": action_allowed,
            "review_reasons": [str(r) for r in (ev.get("review_reasons") if isinstance(ev.get("review_reasons"), list) else [])],
            "conflicts": [str(c) for c in (ev.get("conflicts") if isinstance(ev.get("conflicts"), list) else [])],
            "coverage": {
                "local_tracks_verified": _alt_int(ev.get("local_tracks_verified")),
                "local_tracks_total": _alt_int(ev.get("local_tracks_total")),
                # Q1b-D05: "matched" (tracklist alignment, what Validate reports
                # as "8 matched") is not "verified" (deterministic proof: an
                # embedded Recording ID or a confirmed fingerprint). Both are
                # served so the card never shows "0/9 verified" beside a
                # validation that says 8 of 9 matched without saying why.
                "local_tracks_matched": _alt_candidate_matched(cand),
            },
            "sources": [str(s) for s in (ev.get("sources") if isinstance(ev.get("sources"), list) else [])],
            "edition_match": [str(e) for e in (ev.get("edition_match") if isinstance(ev.get("edition_match"), list) else [])],
            "mb_release_url": f"https://musicbrainz.org/release/{rep}" if rep else "",
            "mb_release_group_url": f"https://musicbrainz.org/release-group/{rgid}" if rgid else "",
        }
        if include_per_track:
            row["per_track"] = _alt_candidate_per_track(cand)
        out.append(row)
    for row in out:
        row["is_best_verified"] = bool(best_rgid and row["release_group_id"] == best_rgid)
    # Folder completeness from the top candidate's stored alignment (same pure
    # projection, computed even when per_track is not inlined into the rows).
    completeness = _alt_completeness(_alt_candidate_per_track(first_cand) if first_cand else [])
    eligible = auto.get("eligible") if "eligible" in auto else None
    auto_reasons = [str(r) for r in (auto.get("reasons") if isinstance(auto.get("reasons"), list) else [])]
    # Q1b-D04: the stored verdict is what Stage 2 decided BEFORE the pinned
    # Stage 2b import. When that import then failed (the row was queued with
    # ``stage2b_error``), the folder is no longer "auto-import eligible": say
    # so, instead of an "eligible 100%" badge beside a failed preflight.
    if eligible is True and _s(evidence.get("stage2b_error")).strip():
        eligible = False
        auto_reasons.append("automatic_import_failed")
    return {
        "best_verified_release_group_id": best_rgid,
        "auto_import": {
            "eligible": eligible,
            "reasons": auto_reasons,
            "automatic_import_error": _s(evidence.get("stage2b_error")).strip(),
        },
        "completeness": completeness,
        "candidates": out,
    }


def _candidate_track_local_candidates(folder: str) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    if not folder:
        return candidates

    source, err = _resolve_import_review_source_path(folder, allow_music=True)
    if err or not source:
        return candidates

    paths: List[Path] = []
    if not source.is_symlink() and source.is_file() and source.suffix.lower() in AUDIO_EXT:
        paths = [source]
    elif source.is_dir():
        for path in sorted(
            [p for p in source.rglob("*") if not p.is_symlink() and p.is_file() and p.suffix.lower() in AUDIO_EXT],
            key=lambda p: str(p).lower(),
        ):
            selected = _resolve_import_review_selected_audio_file(str(path), source)
            if selected:
                paths.append(selected)
        seen_keys: set = set()
        for fpath in paths:
            disc, track = _audio_position_from_path(str(fpath))
            title = _slskd_title_guess_from_name(fpath.name) or fpath.stem
            key = (_album_track_norm(title), str(fpath))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            candidates.append({
                "title": title,
                "path": str(fpath),
                "track": int(track or 0),
                "disc": int(disc or 1),
            })
    return candidates


# ponytail: the folder signature is the top folder's mtime only, so a file
# added in a disc subfolder can shift an index for up to the TTL; the file
# served is still a checked file of that same row.
_PENDING_AUDIO_CACHE_TTL = 5.0
_pending_audio_cache: Dict[Tuple[str, int, str], Tuple[float, Any, str, str, Any]] = {}


def _pending_audio_dir_sig(folder: str) -> Any:
    try:
        st = os.stat(folder)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns)


def _pending_review_audio_file(review_id: Any, track: int = -1,
                               file: str = "") -> Optional[Tuple[Path, os.stat_result]]:
    """The local file a Review row's track comparison numbers ``source_index``
    == ``track``, or (exactly one of the two) the one candidate of that row
    whose basename is exactly ``file`` (the recovery card's
    ``identity_equivalence[].file``), so the user can listen to it before
    importing, with the ``lstat`` it passed the checks with (the route opens it
    only if the opened file is this same file). ``file`` is only compared with
    the basenames of the row's own candidates, never joined into a path; no
    match or several (the same name on two discs) is None.

    The client never names a path: ``review_id`` only selects a row already in
    the Pending Review store (``pending:``, exact id match; the folder is that
    row's stored path) or a recovery carrier in ``review_required``
    (``recovery:<carrier id>``, by ``file`` only; the folders are the ones
    bound to it, newest first). Each folder must still be a real folder under a configured download root (never the music library, no
    symlink component), and the file a regular, non-symlink audio file whose
    realpath stays inside that folder and that root. Anything else is None
    (the route answers 404)."""
    rid = _s(review_id)
    if (track < 0) == (not file):
        return None
    # A seek is a fresh Range request, so the queue parse and the folder walk
    # (the expensive part) are reused for a few seconds; every check below
    # still runs on every request. The entry is dropped when the store file
    # (or the carrier's revision) or the folder changes, so a removed row or a
    # renumbered folder is looked up again.
    folders: Optional[List[str]] = None
    if rid.startswith("pending:"):
        try:
            q = _AI_PENDING_FILE.stat()
        except OSError:
            return None
        row_sig: Any = (q.st_mtime_ns, q.st_size)
    elif rid.startswith("recovery:") and file:
        # A carrier-only Review row (``recovery:<carrier id>``, listed for a
        # carrier the advancer keeps in review_required): only that carrier,
        # only in that state, and only folders bound to it, newest first (the
        # slot-gate folder included). Each folder passes the same checks as a
        # stored Review path. By name only: an index belongs to one folder's
        # comparison.
        try:
            carrier = recovery_carrier.get_carrier(rid[len("recovery:"):])
            if not carrier or _s(carrier.get("state")) != "review_required":
                return None
            folders = [_s(carrier.get("staged_folder_path")),
                       *recovery_carrier.staged_folders_for(_s(carrier.get("carrier_id")))]
        except Exception:
            return None
        row_sig = ("recovery", carrier.get("revision"), carrier.get("updated_at"))
    else:
        return None
    now = time.monotonic()
    key = (rid, track, file)
    hit = _pending_audio_cache.get(key)
    stored, path = "", ""
    if hit and hit[0] > now and hit[1] == row_sig and hit[4] == _pending_audio_dir_sig(hit[2]):
        stored, path = hit[2], hit[3]
    else:
        if folders is None:
            folders = [next((_s(row.get("path")) for row in _read_pending_snapshot()
                             if isinstance(row, dict) and "pending:" + _s(row.get("path")) == rid), "")]
        # ponytail: the newest bound folder holding the name wins; an older
        # binding with the same name is not compared (a restage renames files,
        # so equal names in two bindings are copies of one download).
        for folder in dict.fromkeys(f for f in folders if f):
            if _trusted_stored_review_path(folder) is None:
                continue
            found_source, err = _resolve_import_review_source_path(folder, allow_music=False)
            if err or found_source is None:
                continue
            dir_sig = _pending_audio_dir_sig(folder)
            candidates = _candidate_track_local_candidates(str(found_source))
            if file:
                named = [c["path"] for c in candidates if os.path.basename(c["path"]) == file]
                if not named:
                    continue
                if len(named) != 1:
                    return None
                path = named[0]
            elif track >= len(candidates):
                return None
            else:
                path = candidates[track]["path"]
            stored = folder
            break
        if not path:
            return None
        if len(_pending_audio_cache) >= 64:
            _pending_audio_cache.clear()
        _pending_audio_cache[key] = (now + _PENDING_AUDIO_CACHE_TTL, row_sig, stored, path, dir_sig)
    if not stored or _trusted_stored_review_path(stored) is None:
        return None
    source, err = _resolve_import_review_source_path(stored, allow_music=False)
    if err or source is None:
        return None
    base = os.path.realpath(str(source))
    real = os.path.realpath(path)
    roots = [os.path.realpath(str(r)) for r in _import_review_cleanup_roots(allow_music=False)]
    if (os.path.islink(path)
            or not real.startswith(base + os.sep)
            or not any(real.startswith(r.rstrip(os.sep) + os.sep) for r in roots)
            or os.path.splitext(real)[1].lower() not in AUDIO_EXT):
        return None
    try:
        st = os.lstat(real)
    except OSError:
        return None
    return (Path(real), st) if stat.S_ISREG(st.st_mode) else None


#: Wall-clock budget for the interactive Review-card comparison (GET
#: /api/candidates/<id>/tracks). Past it no further edition is loaded and no
#: further file is fingerprinted, and the answer says so (``partial``).
CANDIDATE_TRACKS_INTERACTIVE_BUDGET_SECONDS = 20.0


def _candidate_track_fingerprint_lookup(deadline: Optional[float] = None):
    """AcoustID lookup asked at most once per file per comparison.

    The comparison checks every edition of a Release Group, and an unanswered
    lookup (outage, throttle, fpcalc timeout) is never disk-cached, so without
    this the same file was fingerprinted and looked up again for each edition.
    Past ``deadline`` (time.monotonic()) a file not yet asked is reported as
    not checked -- never as "no recording" (D5)."""
    memo: Dict[str, Any] = {}

    def lookup(path: str):
        if path not in memo:
            if deadline is not None and time.monotonic() >= deadline:
                lookup.skipped += 1
                return provider_boundary.ProviderResult(
                    "acoustid", provider_boundary.ProviderOutcome.TRANSIENT_ERROR,
                    data=[], message="comparison time budget reached")
            memo[path] = _acoustid_service._acoustid_lookup_cached_outcome(path)
        return memo[path]

    lookup.skipped = 0
    return lookup


def _candidate_track_build_comparison(
    mb_albumid: str,
    tracklist: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    *,
    selected_release_group_id: str = "",
    diagnostics: Optional[Dict[str, Any]] = None,
    fingerprint_lookup: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build a track comparison for one MusicBrainz release using shared matching."""
    mb_tracks = tracklist.get("tracks") or []
    work_candidates = [dict(cand) for cand in candidates]
    matched_indices: set = set()
    per_mb: Dict[int, List[Tuple[int, float]]] = {}
    fingerprint_status_counts: Dict[str, int] = {}
    if work_candidates and mb_tracks:
        for cand_idx, cand in enumerate(work_candidates):
            best = _best_album_track_match(cand, mb_tracks)
            mb_idx = int(best.get("idx", -1))
            score = float(best.get("score") or 0.0)
            if mb_idx >= 0 and score >= _MB_TRACK_PREFLIGHT_MATCH_THRESHOLD:
                matched_indices.add(mb_idx)
                per_mb.setdefault(mb_idx, []).append((cand_idx, score))
        matched_candidate_indices = {cand_idx for pairs in per_mb.values() for cand_idx, _score in pairs}
        for cand_idx, cand in enumerate(work_candidates):
            if cand_idx in matched_candidate_indices:
                continue
            fp = _album_track_fingerprint_check(cand, mb_tracks, lookup=fingerprint_lookup)
            fp_status = _s(fp.get("status") or "unknown")
            fingerprint_status_counts[fp_status] = fingerprint_status_counts.get(fp_status, 0) + 1
            cand["fingerprint_status"] = fp_status
            if fp.get("status") == AcoustIDStatus.CONFLICT:
                cand["acoustid_mismatch"] = True
                continue
            if fp.get("status") != AcoustIDStatus.CONFIRMED:
                continue
            fp_candidate = fp.get("candidate") if isinstance(fp.get("candidate"), dict) else {}
            fp_mbid = _s(fp_candidate.get("mb_trackid", "")).strip().lower()
            if not fp_mbid:
                continue
            for mb_idx, mb_track in enumerate(mb_tracks):
                if fp_mbid and fp_mbid == _s(mb_track.get("mb_trackid", "")).strip().lower():
                    cand["acoustid_verified"] = True
                    matched_indices.add(mb_idx)
                    per_mb.setdefault(mb_idx, []).append((cand_idx, 1.0))
                    break

    mb_display: Dict[int, Tuple[int, float]] = {}
    used_cand: set = set()
    for mb_idx in sorted(per_mb):
        for cand_idx, score in sorted(per_mb[mb_idx], key=lambda p: -p[1]):
            if cand_idx not in used_cand:
                mb_display[mb_idx] = (cand_idx, score)
                used_cand.add(cand_idx)
                break

    comparison = []
    for i, mb_track in enumerate(mb_tracks):
        mb_title = mb_track.get("title", "")
        num = mb_track.get("track", i + 1)
        if i in mb_display:
            cand_idx, score = mb_display[i]
            cand = work_candidates[cand_idx]
            local_title = cand.get("title", "")
            source_path = cand.get("path", "")
            status = "acoustid_verified" if cand.get("acoustid_verified") else ("matched" if score >= 0.82 else "fuzzy")
        else:
            local_title = ""
            source_path = ""
            status = "missing"
        # #821 R2: stamp the fingerprinted file's size+mtime_ns so a human-
        # confirmed import can reuse this row's confirmed recording id ONLY
        # while the file is byte-for-byte unchanged (see
        # import_service._pending_review_confirmed_recordings).
        src_size, src_mtime_ns = _source_stat_identity(source_path) if source_path else (None, None)
        comparison.append({
            "num": num,
            "local_title": local_title,
            "mb_title": mb_title,
            "mb_trackid": mb_track.get("mb_trackid", ""),
            "status": status,
            "source_path": source_path,
            # The index the pending-audio route takes (never a path).
            "source_index": mb_display[i][0] if i in mb_display else None,
            "source_size": src_size,
            "source_mtime_ns": src_mtime_ns,
        })

    for j, cand in enumerate(work_candidates):
        if j not in used_cand:
            comparison.append({
                "num": len(mb_tracks) + 1,
                "local_title": cand.get("title", ""),
                "mb_title": "",
                "mb_trackid": "",
                "status": "conflicting" if cand.get("acoustid_mismatch") else "extra",
                "source_path": cand.get("path", ""),
                "source_index": j,
            })

    matched_count = len(matched_indices)
    fuzzy_count = sum(1 for r in comparison if r["status"] == "fuzzy")
    local_track_count = len(candidates)
    mb_track_count = len(mb_tracks)
    source_ratio = matched_count / max(1, local_track_count)
    release_ratio = matched_count / max(1, mb_track_count)
    preflight_error = ""
    if not matched_count:
        if fingerprint_status_counts.get(AcoustIDStatus.CONFLICT.value):
            preflight_error = "Fuzzy title matching failed; AcoustID matched a recording outside this Release Group."
        elif any(fingerprint_status_counts.get(k) for k in ACOUSTID_FAILURE_MESSAGES):
            # D5: "not checked" (no key, rejected key, outage) is never "no recording".
            failure = next(k for k in ACOUSTID_FAILURE_MESSAGES if fingerprint_status_counts.get(k))
            preflight_error = f"Fuzzy title matching failed; {ACOUSTID_FAILURE_MESSAGES[failure]}"
        elif fingerprint_status_counts.get(AcoustIDStatus.NO_RESULT.value):
            preflight_error = "Fuzzy title matching failed; AcoustID lookup returned no recording."
        elif fingerprint_status_counts.get(AcoustIDStatus.UNAVAILABLE.value):
            preflight_error = "Fingerprint unavailable: source file missing."
        elif local_track_count:
            preflight_error = "No track in selected Release Group matches cleaned local title."
        else:
            preflight_error = "No local audio files were available for track matching."
    return {
        "ok": True,
        "mb_albumid": mb_albumid,
        "representative_release_id": mb_albumid,
        "mb_releasegroupid": tracklist.get("release_group", ""),
        "selected_release_group_id": selected_release_group_id or tracklist.get("release_group", ""),
        "representative_release_group_id": tracklist.get("release_group", ""),
        "identity_validated": True,
        "candidate_identity_error": "",
        "release_group_diagnostics": diagnostics or {},
        "release_title": tracklist.get("release_title", ""),
        "release_artist": tracklist.get("release_artist", ""),
        "date": tracklist.get("date", ""),
        "comparison": comparison,
        "mb_track_count": mb_track_count,
        "local_track_count": local_track_count,
        "matched_count": matched_count,
        "fuzzy_count": fuzzy_count,
        "extra_count": sum(1 for r in comparison if r.get("status") in {"extra", "conflicting"}),
        "fingerprint_status_counts": fingerprint_status_counts,
        "preflight": {
            "ok": bool(matched_count),
            "matches": matched_count,
            "expected": mb_track_count,
            "audio_count": local_track_count,
            "min_required": 1 if local_track_count else 0,
            "match_ratio": round(release_ratio, 3),
            "source_match_ratio": round(source_ratio, 3),
            "artist_ok": True,
            "artist_score": 1,
            "release_title": tracklist.get("release_title", ""),
            "release_artist": tracklist.get("release_artist", ""),
            "release_group": tracklist.get("release_group", ""),
            "error": preflight_error,
            "examples": [],
            "fingerprint_status_counts": fingerprint_status_counts,
        },
    }


def _candidate_track_release_rank(payload: Dict[str, Any]) -> Tuple[float, int, float, int, int]:
    matched = int(payload.get("matched_count") or 0)
    local_count = int(payload.get("local_track_count") or 0)
    mb_count = int(payload.get("mb_track_count") or 0)
    source_ratio = matched / max(1, local_count)
    release_ratio = matched / max(1, mb_count)
    track_delta = abs(mb_count - local_count) if local_count else 999
    return (source_ratio, matched, release_ratio, -track_delta, -mb_count)


def _candidate_track_comparison_payload(
    mb_albumid: str,
    folder: str = "",
    release_group_id: str = "",
    budget_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Build Import Review track mapping with Release Group-scoped validation.

    ``budget_seconds`` (interactive callers only) bounds the edition loop and
    the fingerprinting; a cut-short answer carries ``partial: True``."""
    log: list = []
    deadline = time.monotonic() + budget_seconds if budget_seconds else None
    fingerprint_lookup = _candidate_track_fingerprint_lookup(deadline)
    trusted_folder = _review_path_text(folder)
    if trusted_folder:
        resolved_folder, folder_error = _resolve_import_review_source_path(
            trusted_folder,
            allow_music=True,
            expected_type=None,
            require_exists=True,
        )
        if folder_error or resolved_folder is None:
            return {"ok": False, "error": folder_error or "Source path is not allowed."}
        trusted_folder = str(resolved_folder)
    try:
        candidates = _candidate_track_local_candidates(trusted_folder)
    except Exception as ex:
        _app_logger.error("Import Review local folder scan failed: %s", type(ex).__name__)
        return {"ok": False, "error": "Track comparison could not be completed."}

    selected_rgid = _extract_mb_uuid(release_group_id)
    rep_id = _extract_mb_uuid(mb_albumid)
    if selected_rgid:
        diagnostics: Dict[str, Any] = {
            "selected_release_group_id": selected_rgid,
            "local_file_count": len(candidates),
            "representative_release_id": rep_id,
            "representative_belongs_to_selected_release_group": False,
        }
        release_ids: List[str] = []
        rejected_rep = ""
        rep_group = ""
        if rep_id:
            rep_tracklist = _fetch_mb_release_tracklist(rep_id, log)
            rep_group = _extract_mb_uuid(rep_tracklist.get("release_group", "")) if rep_tracklist.get("ok") else ""
            diagnostics["representative_release_group_id"] = rep_group
            if rep_tracklist.get("ok") and rep_group == selected_rgid:
                diagnostics["representative_belongs_to_selected_release_group"] = True
                release_ids.append(rep_id)
            elif rep_tracklist.get("ok") and rep_group and rep_group != selected_rgid:
                rejected_rep = rep_id
                diagnostics["representative_rejected_reason"] = (
                    "Representative Release ID rejected: it does not belong to selected Release Group"
                )

        for rel in _mb_release_group_candidates(selected_rgid, log):
            rel_id = _extract_mb_uuid(rel.get("mb_albumid", ""))
            if rel_id and rel_id not in release_ids:
                release_ids.append(rel_id)
        if not release_ids:
            resolved = _resolve_release_group_to_release(selected_rgid, log, track_count=len(candidates))
            resolved = _extract_mb_uuid(resolved)
            if resolved:
                release_ids.append(resolved)
        if not release_ids:
            error = "Release Group lookup returned no usable releases."
            return {
                "ok": False,
                "error": error,
                "selected_release_group_id": selected_rgid,
                "representative_release_id": rep_id,
                "representative_release_group_id": rep_group,
                "identity_validated": False,
                "candidate_identity_error": error,
                "release_group_diagnostics": diagnostics,
            }

        best_payload: Optional[Dict[str, Any]] = None
        valid_release_count = 0
        invalid_release_count = 0
        unchecked_release_count = 0
        checked_ids = release_ids[:25]
        for pos, rel_id in enumerate(checked_ids):
            if deadline is not None and best_payload is not None and time.monotonic() >= deadline:
                unchecked_release_count = len(checked_ids) - pos
                break
            tracklist = _fetch_mb_release_tracklist(rel_id, log)
            if not tracklist.get("ok"):
                continue
            rel_group = _extract_mb_uuid(tracklist.get("release_group", ""))
            if rel_group != selected_rgid:
                invalid_release_count += 1
                continue
            valid_release_count += 1
            payload = _candidate_track_build_comparison(
                rel_id,
                tracklist,
                candidates,
                selected_release_group_id=selected_rgid,
                diagnostics=diagnostics,
                fingerprint_lookup=fingerprint_lookup,
            )
            if best_payload is None or _candidate_track_release_rank(payload) > _candidate_track_release_rank(best_payload):
                best_payload = payload
        diagnostics["valid_release_count"] = valid_release_count
        diagnostics["invalid_release_count"] = invalid_release_count
        diagnostics["unchecked_release_count"] = unchecked_release_count
        diagnostics["unchecked_fingerprint_count"] = fingerprint_lookup.skipped
        if best_payload is None:
            error = "No representative release under the selected Release Group could be loaded."
            return {
                "ok": False,
                "error": error,
                "selected_release_group_id": selected_rgid,
                "representative_release_id": rep_id,
                "representative_release_group_id": rep_group,
                "identity_validated": False,
                "candidate_identity_error": error,
                "release_group_diagnostics": diagnostics,
            }
        diagnostics["chosen_representative_release_id"] = best_payload.get("mb_albumid", "")
        diagnostics["fuzzy_matches"] = best_payload.get("matched_count", 0)
        diagnostics["fingerprint_matches"] = sum(
            1 for row in best_payload.get("comparison", [])
            if isinstance(row, dict) and row.get("status") == "acoustid_verified"
        )
        best_payload["release_group_diagnostics"] = diagnostics
        best_payload["selected_release_group_id"] = selected_rgid
        best_payload["mb_releasegroupid"] = selected_rgid
        best_payload["identity_validated"] = True
        best_payload["candidate_identity_error"] = ""
        best_payload["partial"] = bool(unchecked_release_count or fingerprint_lookup.skipped)
        if rejected_rep:
            best_payload["rejected_representative_release_id"] = rejected_rep
            best_payload["representative_rejection_reason"] = diagnostics.get("representative_rejected_reason", "")
        return best_payload

    tracklist = _fetch_mb_release_tracklist(mb_albumid, log)
    if not tracklist.get("ok"):
        return {
            "ok": False,
            "error": "MusicBrainz lookup failed.",
        }
    payload = _candidate_track_build_comparison(
        mb_albumid,
        tracklist,
        candidates,
        selected_release_group_id=tracklist.get("release_group", ""),
        fingerprint_lookup=fingerprint_lookup,
    )
    payload["partial"] = bool(fingerprint_lookup.skipped)
    return payload


def _manual_review_album_folder(payload: Dict[str, Any]) -> str:
    folder = _review_path_text(payload.get("path") or "")
    if folder:
        return folder
    existing_album_id = int(payload.get("existing_album_id") or payload.get("album_id") or 0)
    return _album_folder_for_album_id(existing_album_id) if existing_album_id else ""


def _manual_review_wrong_type_response(target_kind: str, entity_type: str) -> Tuple[Dict[str, Any], int]:
    required = "Recording ID" if target_kind == "item" else "album Release or Release Group ID"
    article = "a" if entity_type.lower().startswith(("release", "recording")) else "an"
    return {
        "ok": False,
        "entity_type": entity_type,
        "error": f"This ID is {article} {entity_type.replace('-', ' ').title()} ID, but this review item requires {required}.",
    }, 400


def _manual_review_public_comparison_error(error: Any) -> str:
    text = _s(error or "").strip()
    lower = text.lower()
    if not text:
        return "Track comparison could not be completed."
    if "none of the local tracks match" in lower:
        return "The ID is valid, but none of the local tracks match this release."
    if "release group lookup returned no usable releases" in lower:
        return "MusicBrainz release group lookup returned no usable releases."
    if "representative release id rejected" in lower or "does not belong to selected release group" in lower:
        return "The selected Release does not belong to the expected Release Group."
    if "no representative release" in lower:
        return "No representative release under the selected Release Group could be loaded."
    return "Track comparison could not be completed."


def _manual_review_validate_album_identifier(parsed: Dict[str, str], payload: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
    entity_type = parsed.get("entity_type") or "unknown"
    mbid = parsed.get("mbid") or ""
    folder = _manual_review_album_folder(payload)
    log: List[str] = []
    release_group_candidates: List[Dict[str, Any]] = []
    if entity_type == "recording":
        return _manual_review_wrong_type_response("album", "Recording")

    resolved_release_id = ""
    release_group_id = ""
    if entity_type in {"release", "unknown"}:
        tracklist = _fetch_mb_release_tracklist(mbid, log)
        if tracklist.get("ok"):
            resolved_release_id = mbid
            release_group_id = _extract_mb_uuid(tracklist.get("release_group", ""))
            entity_type = "release"
    if not resolved_release_id and entity_type in {"release-group", "unknown"}:
        release_group_id = mbid
        release_group_candidates = _mb_release_group_candidates(release_group_id, log)
        if release_group_candidates:
            resolved_release_id = _s(release_group_candidates[0].get("mb_albumid") or "").strip().lower()
        if not resolved_release_id:
            resolved_release_id = _resolve_release_group_to_release(
                release_group_id,
                log,
                track_count=_folder_import_track_count(folder),
            )
        if resolved_release_id:
            entity_type = "release-group"

    if not resolved_release_id:
        if entity_type == "release":
            return {"ok": False, "entity_type": entity_type, "error": "MusicBrainz release lookup failed."}, 404
        if entity_type == "release-group":
            return {"ok": False, "entity_type": entity_type, "error": "MusicBrainz release group lookup returned no usable releases."}, 404
        details = _fetch_mb_recording_details(mbid)
        if details.get("recording_id"):
            return _manual_review_wrong_type_response("album", "Recording")
        return {"ok": False, "entity_type": "unknown", "error": "MusicBrainz did not return a release or release group for this ID."}, 404

    comparison = _candidate_track_comparison_payload(
        resolved_release_id,
        folder,
        release_group_id=release_group_id if entity_type == "release-group" else "",
    )
    if not comparison.get("ok"):
        return {
            "ok": False,
            "entity_type": entity_type,
            "mbid": mbid,
            "representative_release_id": resolved_release_id,
            "release_group_id": release_group_id,
            "error": _manual_review_public_comparison_error(comparison.get("error")),
        }, 400
    representative_release_id = _extract_mb_uuid(
        _s(comparison.get("representative_release_id") or comparison.get("mb_albumid") or resolved_release_id)
    )
    acoustic_preflight = _run_ai_release_preflight(
        folder,
        representative_release_id,
        existing_album_id=int(payload.get("existing_album_id") or payload.get("album_id") or 0),
        # Fingerprint the staged files so a genuine NO_RESULT is reported as
        # such (accurate "confirm manually" message), never the fingerprint-
        # blind UNAVAILABLE that falsely tells the user to set a configured key.
        fingerprint_evidence=True,
    ) if representative_release_id else None
    preflight = _import_review_revalidation_preflight(comparison, acoustic_preflight)
    selected_match = _import_review_build_revalidated_match(
        {
            "suggestion": {
                "mb_releasegroupid": release_group_id,
                "representative_mb_albumid": representative_release_id,
                "mb_albumid": representative_release_id,
            },
            "artist": _s(payload.get("artist") or ""),
            "album": _s(payload.get("album") or ""),
            "folder_name": Path(folder).name if folder else "",
            "year": _s(payload.get("year") or ""),
        },
        comparison,
        preflight,
    )
    selected_match["source"] = "manual"
    release_group_id = selected_match.get("release_group_id") or release_group_id
    representative_release_id = selected_match.get("representative_release_id") or representative_release_id or resolved_release_id
    matched = int(selected_match.get("track_match_count") or 0)
    local_count = int(selected_match.get("local_track_count") or 0)
    total = int(selected_match.get("total_tracks") or 0)
    status_lines = [
        "Checking MusicBrainz ID...",
        "Valid release" if entity_type == "release" else "Valid release group",
        f"Resolved release group {release_group_id}" if release_group_id else "Release group could not be resolved",
        f"Comparing {local_count} local file{'' if local_count == 1 else 's'} with {total} MusicBrainz track{'' if total == 1 else 's'}...",
        f"{matched} matched, {max(0, total - matched)} need review",
    ]
    return {
        "ok": True,
        "entity_type": entity_type,
        "input_mbid": mbid,
        "release_group_id": release_group_id,
        "representative_release_id": representative_release_id,
        "musicbrainz_url": (
            f"https://musicbrainz.org/release-group/{release_group_id}"
            if entity_type == "release-group"
            else f"https://musicbrainz.org/release/{representative_release_id}"
        ),
        "selected_match": selected_match,
        "track_comparison": comparison,
        "release_group_candidates": release_group_candidates[:12],
        "status_lines": status_lines,
        "message": selected_match.get("preflight_reason") or "Manual MusicBrainz ID validated.",
    }, 200


def _manual_review_validate_recording_identifier(parsed: Dict[str, str], payload: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
    entity_type = parsed.get("entity_type") or "unknown"
    mbid = parsed.get("mbid") or ""
    if entity_type in {"release", "release-group"}:
        return _manual_review_wrong_type_response("item", entity_type)
    details = _fetch_mb_recording_details(mbid)
    if not details.get("recording_id"):
        if entity_type == "recording":
            return {"ok": False, "entity_type": "recording", "error": "MusicBrainz recording lookup failed."}, 404
        tracklist = _fetch_mb_release_tracklist(mbid, [])
        if tracklist.get("ok"):
            return _manual_review_wrong_type_response("item", "Release")
        if _mb_release_group_candidates(mbid, []):
            return _manual_review_wrong_type_response("item", "Release Group")
        return {"ok": False, "entity_type": "unknown", "error": "MusicBrainz did not return a recording for this ID."}, 404

    item_id = int(payload.get("item_id") or 0)
    item = lib.get_item(item_id) if item_id else None
    current = {
        "title": _s(getattr(item, "title", "") or ""),
        "artist": _s(getattr(item, "artist", "") or ""),
        "album": _s(getattr(item, "album", "") or ""),
        "albumartist": _s(getattr(item, "albumartist", "") or ""),
        "year": _s(getattr(item, "year", "") or ""),
        "duration_seconds": float(getattr(item, "length", 0) or 0) if item else 0,
        "mb_releasegroupid": _s(getattr(item, "mb_releasegroupid", "") or ""),
    }
    candidate = {
        "mb_trackid": mbid,
        "source": "manual",
        "score": 100,
        "title": details.get("recording_title", ""),
        "artist": details.get("recording_artist") or details.get("artist", ""),
        "album": details.get("album", ""),
        "year": details.get("year", ""),
    }
    _enrich_track_ai_candidate(current, candidate, details)
    packet = _compact_track_ai_candidate(candidate)
    linked_count = len(packet.get("linked_releases") or [])
    return {
        "ok": True,
        "entity_type": "recording",
        "input_mbid": mbid,
        "mb_trackid": mbid,
        "musicbrainz_url": f"https://musicbrainz.org/recording/{mbid}",
        "selected_recording_candidate": packet,
        "recording_candidates": [packet],
        "status_lines": [
            "Checking MusicBrainz ID...",
            "Valid recording",
            f"Found {linked_count} linked release{'' if linked_count == 1 else 's'}",
            packet.get("safety_result") or "Recording evidence ready",
        ],
        "message": packet.get("reason") or "Manual MusicBrainz Recording ID validated.",
    }, 200


def _import_review_job_last_line(job) -> str:
    try:
        return next((_s(line).strip() for line in reversed(job.log[-20:]) if _s(line).strip()), "")
    except Exception:
        return ""


def _normalised_submission_files(raw_files: Iterable[Any]) -> List[str]:
    files: List[str] = []
    seen: set = set()
    for raw in raw_files or []:
        text = _s(raw).strip()
        if not text:
            continue
        resolved, error = _resolve_import_review_source_path(
            text,
            allow_music=True,
            expected_type=None,
            require_exists=False,
        )
        if error or resolved is None:
            continue
        text = str(resolved)
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        files.append(text)
    return sorted(files, key=str.casefold)


def _import_review_auto_job_for_submission(payload: Dict[str, Any], key: str = ""):
    direct = _import_review_auto_job_for_key(key)
    if direct:
        return direct
    review_item_id = _review_path_text(payload.get("review_item_id"))
    folder_path = _review_path_text(payload.get("path"))
    selected = _normalised_submission_files(payload.get("selected_source_files") or [])
    for job in jobs.all():
        meta = getattr(job, "metadata", {}) or {}
        if meta.get("type") != "import-folder" or not meta.get("auto_import"):
            continue
        if review_item_id and _s(meta.get("review_item_id")) == review_item_id:
            return job
        if folder_path and _review_paths_equal(_s(meta.get("path")), folder_path):
            job_files = _normalised_submission_files(meta.get("selected_source_files") or [])
            if selected and job_files == selected:
                return job
    return None


def _import_review_start_auto_import(payload: Dict[str, Any], eligibility: Dict[str, Any]) -> Dict[str, Any]:
    key = _s(eligibility.get("idempotency_key")).strip()
    folder_path = _review_path_text(payload.get("path"))
    review_item_id = _review_path_text(payload.get("review_item_id"))
    existing_job = _import_review_auto_job_for_submission(payload, key)
    state = _import_review_auto_state()
    existing_state = state.get(key) or {}
    existing_state_job_id = _s(existing_state.get("job_id")).strip()
    state_job = jobs.get(existing_state_job_id) if existing_state_job_id else None
    reusable_job = existing_job if existing_job and existing_job.status == "running" else None
    if not reusable_job and state_job and state_job.status == "running":
        reusable_job = state_job
    if reusable_job:
        _mark_pending_review_status(
            folder_path,
            "import_queued",
            f"Auto-import queued: {eligibility['selected_track_count']} verified track(s).",
            job_id=reusable_job.job_id,
            idempotency_key=key,
        )
        return {
            "ok": True,
            "queued": True,
            "existing_job": True,
            "job_id": reusable_job.job_id,
            "job_status": reusable_job.status,
            "eligibility": eligibility,
        }
    if existing_job and existing_job.status in {"failed", "success"}:
        _import_review_auto_update(
            key,
            status="previous_job_terminal",
            job_id="",
            stale_job_id=existing_job.job_id,
            previous_job_status=existing_job.status,
            error=_import_review_job_last_line(existing_job) or f"Previous import job {existing_job.status}.",
        )
    if existing_state_job_id and not state_job:
        _import_review_auto_update(
            key,
            status="stale_job_missing",
            job_id="",
            stale_job_id=existing_state_job_id,
            error="Previous auto-import job is no longer in the job store; creating a fresh job.",
        )
    _import_review_auto_update(
        key,
        status="enqueueing",
        job_id="",
        error="",
        stale_job_id="",
        path=folder_path,
        review_item_id=review_item_id,
        selected_source_files=eligibility["selected_file_paths"],
        release_group_id=eligibility["release_group_id"],
        representative_release_id=eligibility["representative_release_id"],
        import_plan={
            "plan_cache_key": (eligibility.get("target_preview") or {}).get("plan_cache_key", ""),
            "selected_track_count": eligibility.get("selected_track_count", 0),
            "target_preview": eligibility.get("target_preview") or {},
        },
    )
    import_payload = {
        "path": folder_path,
        "mb_albumid": eligibility["representative_release_id"],
        "mb_releasegroupid": eligibility["release_group_id"],
        "selected_source_files": eligibility["selected_file_paths"],
        "track_mapping": payload.get("track_mapping") if isinstance(payload.get("track_mapping"), list) else [],
        "ai_suggestion": payload.get("ai_suggestion") if isinstance(payload.get("ai_suggestion"), dict) else {},
        "auto_import": True,
        "review_item_id": review_item_id,
        "auto_import_idempotency_key": key,
        "trigger_plex": bool(payload.get("trigger_plex")),
    }
    _mark_pending_review_status(
        folder_path,
        "import_enqueueing",
        f"Queueing auto-import for {eligibility['selected_track_count']} verified track(s).",
        idempotency_key=key,
    )
    response = start_folder_import_with_id(import_payload)
    data = _json_from_flask_response(response)
    if not data.get("ok") or not data.get("job_id"):
        raise RuntimeError(data.get("error") or "import job was not created")
    job_id = _s(data.get("job_id")).strip()
    _import_review_auto_update(key, status="queued", job_id=job_id)
    _mark_pending_review_status(
        folder_path,
        "import_queued",
        f"Auto-import queued: {eligibility['selected_track_count']} verified track(s).",
        job_id=job_id,
        idempotency_key=key,
    )
    return {"ok": True, "queued": True, "job_id": job_id, "eligibility": eligibility}


def _import_review_payload_from_pending_item(item: Dict[str, Any]) -> Dict[str, Any]:
    item = item or {}
    suggestion = item.get("suggestion") if isinstance(item.get("suggestion"), dict) else {}
    path = _review_path_text(item.get("path"))
    existing_ids = suggestion.get("existing_album_ids") or []
    try:
        existing_album_id = int(existing_ids[0] or 0) if existing_ids else 0
    except Exception:
        existing_album_id = 0
    return {
        "path": path,
        "review_item_id": "pending:" + path,
        "mb_albumid": suggestion.get("representative_release_id") or suggestion.get("mb_albumid") or "",
        "mb_releasegroupid": suggestion.get("release_group_id") or suggestion.get("mb_releasegroupid") or "",
        "artist": suggestion.get("artist") or suggestion.get("albumartist") or "",
        "album": suggestion.get("album") or "",
        "year": suggestion.get("year") or "",
        "existing_album_id": existing_album_id,
        "track_mapping": suggestion.get("track_mapping") if isinstance(suggestion.get("track_mapping"), list) else [],
        "selected_match": suggestion,
        "confidence_score": suggestion.get("confidence_score", suggestion.get("confidence")),
        "ai_suggestion": suggestion,
    }


def _import_review_stored_item_for_path(path: Any) -> Optional[Dict[str, Any]]:
    """#604: the stored pending Review item for ``path``, or None. Auto-enqueue
    builds eligibility from this, never from identity or scores the
    request body asserts."""
    path = _review_path_text(path)
    if not path.strip():
        return None
    for item in _load_pending_reviews(prune_resolved=False):
        if _review_paths_equal(_review_path_text((item or {}).get("path")), path):
            return item
    return None


def _pending_item_is_ready_for_backend_auto_import(item: Dict[str, Any]) -> bool:
    status_key = _review_status_key((item or {}).get("status") or "ready_to_import")
    if status_key in {
        "auto_enqueue_failed", "import_enqueueing", "import_queued", "no_verified_tracks",
        "format_policy_rejected", "failed", "preflight_failed", "import_failed", "blocked", "not_importable",
    }:
        return False
    suggestion = (item or {}).get("suggestion") if isinstance((item or {}).get("suggestion"), dict) else {}
    if not suggestion.get("mb_valid"):
        return False
    evidence = (item or {}).get("evidence") if isinstance((item or {}).get("evidence"), dict) else {}
    preflight = evidence.get("preflight") if isinstance(evidence.get("preflight"), dict) else {}
    if preflight.get("ok") is False:
        return False
    # Auto-enqueue replays the stored evidence without re-running preflight, so
    # only the canonical MatchingDecision may authorize it. A row stored before
    # that decision was kept (or by a path that never ran it) stays in review.
    decision = preflight.get("matching_decision")
    if not isinstance(decision, dict) or decision.get("action_allowed") is not True:
        return False
    return bool((item or {}).get("path"))


_UNTRUSTED_STORED_REVIEW_PATH = "Stored review path is not under an approved import root."
_STALE_STORED_SUGGESTION = ("The folder changed after its match was computed; "
                            "revalidate it before it can be imported automatically.")


def _run_import_review_auto_enqueue_ready_batch(limit: int = 5,
                                                log: Optional[List[str]] = None,
                                                cancel_event=None) -> Dict[str, Any]:
    limit = max(1, min(int(limit or 5), 25))
    queued = 0
    skipped = 0
    failed = 0
    results: List[Dict[str, Any]] = []
    pending = _load_pending_reviews(prune_resolved=False)
    with _import_review_auto_lock:
        for item in pending:
            if cancel_event and cancel_event.is_set():
                if log is not None:
                    log.append("[cancelled]")
                break
            if queued >= limit:
                break
            path = _review_path_text((item or {}).get("path"))
            if path and _trusted_stored_review_path(path) is None:
                skipped += 1
                results.append({"path": path, "queued": False, "reason": _UNTRUSTED_STORED_REVIEW_PATH})
                if log is not None:
                    log.append(f"Skipped a review item: {_UNTRUSTED_STORED_REVIEW_PATH}")
                continue
            if not _pending_item_is_ready_for_backend_auto_import(item):
                skipped += 1
                continue
            # This import replays the stored track mapping and evidence; they
            # describe the files that were fingerprinted, not ones added or
            # replaced since.
            if _import_review_suggestion_is_stale(item):
                skipped += 1
                results.append({"path": path, "queued": False, "reason": _STALE_STORED_SUGGESTION})
                if log is not None:
                    log.append(f"Skipped {Path(path).name or path}: {_STALE_STORED_SUGGESTION}")
                continue
            item_payload = _import_review_payload_from_pending_item(item)
            eligibility = evaluate_import_eligibility(item_payload)
            if not eligibility.get("eligible"):
                skipped += 1
                reason = "; ".join(eligibility.get("blocking_reasons") or []) or "not eligible"
                results.append({"path": path, "queued": False, "reason": reason})
                if log is not None:
                    log.append(f"Skipped {Path(path).name or path}: {reason}")
                continue
            try:
                result = _import_review_start_auto_import(item_payload, eligibility)
                queued += 1 if result.get("queued") else 0
                row = {
                    "path": path,
                    "queued": bool(result.get("queued")),
                    "job_id": result.get("job_id", ""),
                    "existing_job": bool(result.get("existing_job")),
                    "selected_track_count": eligibility.get("selected_track_count", 0),
                }
                results.append(row)
                if log is not None:
                    log.append(
                        f"Queued {row['selected_track_count']} track(s) for {Path(path).name or path}"
                    )
            except Exception as ex:
                reason = str(ex)
                if _is_music_format_policy_handled_error(reason):
                    skipped += 1
                    outcome = _finalize_pending_review_format_policy_rejection(path, reason, log=log)
                    results.append({
                        "path": path,
                        "queued": False,
                        "handled": True,
                        "status": outcome.get("status"),
                        # Fixed text, never the exception's (CodeQL #1423); the
                        # stored review note keeps the per-file counts.
                        "note": _MUSIC_FORMAT_POLICY_REVIEW_NOTE,
                    })
                    if log is not None:
                        log.append(f"Handled format-policy rejection for {Path(path).name or path}: {outcome.get('note')}")
                    continue
                failed += 1
                _app_logger.warning("Auto-enqueue failed for %r: %s", path, type(ex).__name__)
                _mark_pending_review_status(path, "auto_enqueue_failed", reason)
                results.append({"path": path, "queued": False, "error": "Could not queue this item."})
                if log is not None:
                    log.append(f"Failed {Path(path).name or path}: {ex}")
    summary = {
        "ok": failed == 0,
        "queued_count": queued,
        "skipped_count": skipped,
        "failed_count": failed,
        "limit": limit,
        "items": results,
    }
    if log is not None:
        log.append(
            f"Ready auto-import batch complete: {queued} queued, {skipped} skipped, {failed} failed."
        )
    return summary


def _import_review_revalidation_confidence_score(
    suggestion: Dict[str, Any],
    comparison: Dict[str, Any],
    preflight: Optional[Dict[str, Any]],
) -> float:
    """Evidence-only score (#521): track-match ratios from this revalidation.

    The suggestion's AI confidence label and its stored ``confidence_score`` /
    ``match_total`` / ``score`` keys are deliberately ignored: they come from
    AI ranking, text-metadata scoring, or an earlier run of this function, so
    none is deterministic evidence for this folder. ``suggestion`` stays in
    the signature for callers only.
    """
    del suggestion
    preflight_ratio = _preflight_match_ratio(preflight) if preflight else 0.0
    source_ratio = float((comparison.get("preflight") or {}).get("source_match_ratio") or 0.0)
    release_ratio = float((comparison.get("preflight") or {}).get("match_ratio") or 0.0)
    return min(1.0, max(preflight_ratio, source_ratio, release_ratio, 0.0))


def _import_review_confidence_level(score: float, importable: bool, preflight_status: str) -> str:
    if not importable:
        return "not_importable"
    if preflight_status != "passed":
        return "not_importable"
    if score >= 0.85:
        return "high"
    if score >= IMPORT_REVIEW_AUTO_IMPORT_CONFIDENCE_THRESHOLD:
        return "medium"
    return "low"


def _import_review_revalidation_preflight(
    comparison: Dict[str, Any],
    acoustic_preflight: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    base = dict(comparison.get("preflight") or {})
    compact = _compact_preflight(acoustic_preflight) if acoustic_preflight else None
    if compact:
        for key in (
            "acoustid_mismatch", "acoustid_target_hits", "acoustid_top_release",
            "acoustid_top_hits", "acoustid_release_hits", "artist_ok", "artist_score",
            "release_title", "release_artist", "release_group",
            # SEC-002 Wave 14: the shared MatchingDecision authority must
            # survive this compaction step to reach the real Import Review
            # auto-import gate in _import_review_build_revalidated_match().
            "release_group_id", "matching_decision", "tracklist_ok",
        ):
            if key in compact:
                base[key] = compact.get(key)
        # D04: ``ok`` is the album preflight's automatic-action verdict
        # (tracklist gate AND MatchingDecision.action_allowed), never "the
        # comparison found a track". A refused album preflight stays refused.
        if compact.get("acoustid_mismatch"):
            base["ok"] = False
            base["error"] = "AcoustID points to a different release."
        else:
            base["ok"] = bool(compact.get("ok")) and int(base.get("matches") or 0) > 0
            base["error"] = "" if base["ok"] else (_s(base.get("error")) or _s(compact.get("error")))
    return base


_AI_ARTIST_REJECTION_PREFIX = "Rejected: artist mismatch."


def _revalidated_artist_rejection(item: Dict[str, Any], suggestion: Dict[str, Any],
                                  comparison: Dict[str, Any]) -> Optional[str]:
    """The AI artist gate's verdict for a revalidated match ("" = passes,
    ``None`` = artists could not be compared and nothing was stored, #584).

    Release Group membership never clears it (#521 P1): with both artists
    known the gate re-runs on the revalidated release, otherwise a stored
    artist rejection stands."""
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    folder = evidence.get("folder") if isinstance(evidence.get("folder"), dict) else {}
    source_artist = _s(folder.get("guessed_artist")).strip()
    release_artist = _s(comparison.get("release_artist")).strip()
    if source_artist and release_artist:
        return _ai_artist_mismatch_reason({"artist": release_artist}, source_artist)
    stored = _s(suggestion.get("candidate_identity_error")).strip()
    if suggestion.get("identity_validated") is False and stored.startswith(_AI_ARTIST_REJECTION_PREFIX):
        return stored
    return None


def _revalidation_has_fresh_acoustid_proof(comparison: Dict[str, Any], preflight: Dict[str, Any]) -> bool:
    """#602: proven identity from this revalidation's own fingerprint check.

    Threshold: at least one track row is ``acoustid_verified`` (the file's
    AcoustID recording MBID equals a track MBID of a release inside the
    selected Release Group, see _candidate_track_build_comparison), and no
    fingerprint contradicts it (no ``conflicting`` row, no preflight
    ``acoustid_mismatch``, no blocking MatchingDecision). Only the fresh
    comparison is read, never the stored suggestion or client input.
    """
    # ponytail: folders whose titles all match are never fingerprinted here, so
    # they stay unresolved (safe over-blocking); widen only with recording-level proof.
    rows = comparison.get("comparison") if isinstance(comparison.get("comparison"), list) else []
    statuses = {_s(r.get("status")).strip().lower() for r in rows if isinstance(r, dict)}
    decision = preflight.get("matching_decision") if isinstance(preflight.get("matching_decision"), dict) else {}
    return bool(
        "acoustid_verified" in statuses
        and "conflicting" not in statuses
        and not preflight.get("acoustid_mismatch")
        and not (decision and not decision.get("action_allowed", True))
    )


def _import_review_build_revalidated_match(
    item: Dict[str, Any],
    comparison: Dict[str, Any],
    preflight: Dict[str, Any],
) -> Dict[str, Any]:
    suggestion = item.get("suggestion") if isinstance(item.get("suggestion"), dict) else {}
    release_group_id = _extract_mb_uuid(
        _s(comparison.get("selected_release_group_id") or comparison.get("mb_releasegroupid") or suggestion.get("mb_releasegroupid"))
    )
    representative_release_id = _extract_mb_uuid(
        _s(comparison.get("representative_release_id") or comparison.get("mb_albumid") or suggestion.get("representative_mb_albumid") or suggestion.get("mb_albumid"))
    )
    identity_validated: Optional[bool] = comparison.get("identity_validated") is not False
    candidate_identity_error = _s(comparison.get("candidate_identity_error")).strip()
    # Run the gate even when membership already fails: the artist verdict must
    # lead the stored error, or the next revalidation can no longer see it.
    artist_rejection = _revalidated_artist_rejection(item, suggestion, comparison)
    if artist_rejection:
        if not identity_validated and candidate_identity_error and candidate_identity_error not in artist_rejection:
            artist_rejection = f"{artist_rejection} {candidate_identity_error}"
        identity_validated = False
        candidate_identity_error = artist_rejection
    elif artist_rejection is None and identity_validated and suggestion.get("identity_validated") is not True:
        # #584/#596: Release Group membership does not resolve the artist;
        # without a stored proof (None, or a non-artist False such as a failed
        # lookup) the identity stays unresolved (not a rejection, not proof).
        # #602: only a stored None is promoted, and only on fresh proof.
        identity_validated = True if (
            suggestion.get("identity_validated") is None
            and _revalidation_has_fresh_acoustid_proof(comparison, preflight)
        ) else None
    identity_ok = identity_validated is not False
    mapping = comparison.get("comparison") if isinstance(comparison.get("comparison"), list) else []
    importable_count = sum(
        1 for row in mapping
        if _s((row if isinstance(row, dict) else {}).get("status")).strip().lower()
        in _IMPORT_REVIEW_IMPORTABLE_STATUSES
    )
    total_tracks = int(comparison.get("mb_track_count") or 0)
    local_tracks = int(comparison.get("local_track_count") or 0)
    matched = int(comparison.get("matched_count") or 0)
    missing = max(0, total_tracks - importable_count)
    # D04: mirror the album preflight, never re-derive "passed" from track
    # counts. An explicit refusal (ok False, or action_allowed False) fails;
    # an absent album preflight keeps the SEC-002 legacy heuristic.
    matching_decision = preflight.get("matching_decision") if isinstance(preflight.get("matching_decision"), dict) else {}
    preflight_status = "passed" if (
        identity_ok and importable_count > 0
        and not preflight.get("acoustid_mismatch")
        and preflight.get("ok") is not False
        and matching_decision.get("action_allowed", True) is not False
    ) else "failed"
    is_release_group_usable = bool(release_group_id and _MB_UUID_RE.match(release_group_id))
    has_representative = bool(representative_release_id and _MB_UUID_RE.match(representative_release_id))
    # SEC-002 Wave 14: the shared MatchingDecision (build_album_matching_decision,
    # via _folder_release_preflight -> _compact_preflight ->
    # _import_review_revalidation_preflight) must be authoritative here, not
    # merely informational -- a candidate it marks action_allowed=False (e.g.
    # unresolved Release Group ID, or a track-identity conflict) must not be
    # importable no matter what this function's own independent heuristic
    # concludes. An absent/empty matching_decision (no album preflight ran)
    # does not itself block import -- the pre-existing heuristic below still
    # applies in that case -- but an explicit action_allowed=False always does.
    matching_decision_blocks = bool(matching_decision) and not matching_decision.get("action_allowed", True)
    # Tracklist passed, identity refused: say that, in the review queue's words.
    identity_refused = bool(preflight.get("tracklist_ok") and preflight.get("ok") is False
                            and not _s(preflight.get("error")).strip())
    is_importable = bool(
        identity_ok
        and is_release_group_usable
        and has_representative
        and importable_count > 0
        and preflight_status == "passed"
        and not matching_decision_blocks
    )
    # #813: a match a human may deliberately confirm-and-import even though it
    # is not AUTOMATICALLY importable (is_importable=False because the
    # canonical decision withheld action_allowed for lack of recording-level
    # proof). It needs a usable Release Group + representative release, at least
    # one verified local track, an identity that was not rejected, no AcoustID
    # release mismatch, and -- when the canonical decision is present -- its
    # own manual_import_allowed (a valid RG with no hard conflict). This drives
    # ONLY the explicit "Confirm match & import" control; every automatic gate
    # (auto-enqueue, ready bucket, auto_fix_eligible) still keys off
    # is_importable / action_allowed and is unchanged.
    manual_import_allowed = bool(
        identity_ok
        and is_release_group_usable
        and has_representative
        and importable_count > 0
        and not preflight.get("acoustid_mismatch")
        and (not matching_decision or matching_decision.get("manual_import_allowed", True))
    )
    confidence_score = _import_review_revalidation_confidence_score(suggestion, comparison, preflight)
    confidence_level = _import_review_confidence_level(confidence_score, is_importable, preflight_status)
    extra_count = int(comparison.get("extra_count") or 0)
    if not identity_ok:
        reason = candidate_identity_error or "Representative Release ID rejected: it does not belong to selected Release Group."
    elif matching_decision_blocks:
        explanation = _s(matching_decision.get("explanation") or matching_decision.get("reason")).strip()
        if identity_refused:
            reason = f"{_preflight_identity_refused_text(preflight, 'selected MusicBrainz release')} {explanation}".strip()
        else:
            reason = explanation or "Candidate requires review before import (deterministic identity not verified)."
    elif importable_count and preflight_status != "passed":
        detail = (_preflight_identity_refused_text(preflight, "selected MusicBrainz release") if identity_refused
                  else f"Not automatically importable: "
                       f"{(_preflight_rejection_reason(preflight) or 'the album preflight did not run').rstrip('.')}.")
        reason = detail + (f" Confirm the match by hand to import the {importable_count} verified track(s)."
                           if manual_import_allowed else "")
    elif importable_count:
        reason = (
            f"Revalidated: {importable_count} verified track(s) can import."
            + (f" {extra_count} unmatched file(s) stay in review." if extra_count else "")
            + (f" {missing} album track(s) can be acquired later." if missing else "")
        )
    else:
        reason = preflight.get("error") or "Revalidated: no verified local tracks matched this Release Group."
    return {
        "release_group_id": release_group_id,
        "representative_release_id": representative_release_id,
        "artist": comparison.get("release_artist") or suggestion.get("albumartist") or item.get("artist") or "",
        "album": comparison.get("release_title") or suggestion.get("album") or item.get("album") or item.get("folder_name") or "",
        "year": str(_target_preview_year(comparison.get("date")) or suggestion.get("year") or item.get("year") or ""),
        "track_match_count": matched,
        "total_tracks": total_tracks,
        "local_track_count": local_tracks,
        "track_mapping": mapping,
        "preflight_status": preflight_status,
        "preflight_reason": reason,
        "is_release_group_usable": is_release_group_usable,
        "is_importable": is_importable,
        "manual_import_allowed": manual_import_allowed,
        "is_partial_import": bool(importable_count > 0 and total_tracks and importable_count < total_tracks),
        "confidence_score": round(float(confidence_score), 3),
        "confidence_level": confidence_level,
        # #596: unresolved identity (None) stays importable by hand, never automatically.
        "auto_fix_eligible": bool(identity_validated is True and is_importable
                                  and confidence_score >= IMPORT_REVIEW_AUTO_IMPORT_CONFIDENCE_THRESHOLD),
        "auto_fix_requires_review": False,
        "auto_fix_reason": reason,
        "missing_track_count": missing,
        "match_count": importable_count or matched,
        "preflight_ok": preflight_status == "passed",
        "identity_validated": identity_validated,
        "candidate_identity_error": candidate_identity_error,
        "representative_release_group_id": comparison.get("representative_release_group_id", ""),
        "rejected_representative_release_id": comparison.get("rejected_representative_release_id", ""),
        "release_group_diagnostics": comparison.get("release_group_diagnostics") or {},
        "source": "candidate",
        "matching_decision": matching_decision,
        "matching_decision_blocks_import": matching_decision_blocks,
    }


def _update_pending_review_revalidation(
    folder_path: str,
    selected_match: Dict[str, Any],
    preflight: Dict[str, Any],
    note: str,
) -> bool:
    raw = _review_path_text(folder_path)
    if not raw:
        return False
    try:
        with _ai_pending_lock:
            if not _AI_PENDING_FILE.exists():
                return False
            items = json.loads(_AI_PENDING_FILE.read_text())
            if not isinstance(items, list):
                return False
            changed = False
            for item in items:
                item = item if isinstance(item, dict) else {}
                if not _review_paths_equal(_s(item.get("path")), raw):
                    continue
                suggestion = item.get("suggestion") if isinstance(item.get("suggestion"), dict) else {}
                suggestion = dict(suggestion)
                suggestion["mb_releasegroupid"] = selected_match.get("release_group_id", "")
                suggestion["representative_mb_albumid"] = selected_match.get("representative_release_id", "")
                suggestion.setdefault("mb_albumid", selected_match.get("representative_release_id", ""))
                suggestion["albumartist"] = selected_match.get("artist", "")
                suggestion["album"] = selected_match.get("album", "")
                suggestion["year"] = selected_match.get("year", "")
                suggestion["preflight"] = preflight
                suggestion["preflight_note"] = note
                suggestion["reason"] = note
                suggestion["track_mapping"] = selected_match.get("track_mapping") or []
                suggestion["track_match_count"] = selected_match.get("track_match_count")
                suggestion["local_track_count"] = selected_match.get("local_track_count")
                suggestion["mb_track_count"] = selected_match.get("total_tracks")
                suggestion["identity_validated"] = selected_match.get("identity_validated")
                suggestion["candidate_identity_error"] = selected_match.get("candidate_identity_error", "")
                suggestion["representative_release_group_id"] = selected_match.get("representative_release_group_id", "")
                suggestion["rejected_representative_release_id"] = selected_match.get("rejected_representative_release_id", "")
                suggestion["confidence_score"] = selected_match.get("confidence_score")
                # The evidence above is new; the old signature would mark it stale.
                suggestion["folder_signature"] = _s(selected_match.get("folder_signature"))
                item["suggestion"] = suggestion
                evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
                evidence = dict(evidence)
                evidence["preflight"] = preflight
                evidence["revalidation"] = {
                    "updated_at": int(time.time()),
                    "track_match_count": selected_match.get("track_match_count"),
                    "local_track_count": selected_match.get("local_track_count"),
                    "total_tracks": selected_match.get("total_tracks"),
                    "importable_track_count": selected_match.get("match_count"),
                    "confidence_score": selected_match.get("confidence_score"),
                }
                item["evidence"] = evidence
                verified = sum(
                    1 for row in (selected_match.get("track_mapping") or [])
                    if _s((row if isinstance(row, dict) else {}).get("status")).strip().lower()
                    in _IMPORT_REVIEW_IMPORTABLE_STATUSES
                )
                # Refused with verified tracks is "not importable", not "no verified tracks".
                item["status"] = ("ready_to_import" if selected_match.get("is_importable")
                                  else "not_importable" if verified else "no_verified_tracks")
                item["status_note"] = note
                item["updated_at"] = int(time.time())
                changed = True
                break
            if changed:
                _save_pending_reviews(items)
            return changed
    except Exception:
        return False


_UNMATCHED_DRAFT_TRACK_FIELDS = ("title", "duration")


def _redact_unmatched_draft_tracks(tracks: Any) -> List[Dict[str, str]]:
    """Project client-supplied track entries down to a fixed, known-safe
    field set before they can reach persisted draft.json/submission text.

    tracks is client-controlled free-form JSON; without this, an extra
    field (or a title string itself) could carry a stray
    Authorization/api_key/password/URL-credential value straight into a
    file. Only title/duration are ever meaningful for a submission draft,
    so this also drops anything else outright rather than merely
    redacting it in place.
    """
    if not isinstance(tracks, list):
        return []
    result: List[Dict[str, str]] = []
    for entry in tracks:
        if not isinstance(entry, dict):
            continue
        result.append({
            field: _redact_security_text(entry.get(field) or "")
            for field in _UNMATCHED_DRAFT_TRACK_FIELDS
        })
    return result


# Revalidating more items than this runs as a tracked job, never on the
# request thread (F10, ADR-0005).
IMPORT_REVIEW_REVALIDATE_SYNC_MAX = 25
IMPORT_REVIEW_REVALIDATE_JOB_TYPE = "import-review-revalidate"


def _run_import_review_revalidation(review_ids: Iterable[str], *, auto_enqueue: bool = False,
                                    limit: int = 2000, log: Optional[List[str]] = None,
                                    cancel_event=None) -> Dict[str, Any]:
    """Re-run the track comparison and acoustic preflight for pending review
    items (all of them when ``review_ids`` is empty), persist the refreshed
    match, and queue eligible items when ``auto_enqueue``. Per-item errors
    are fixed text; exception detail goes to the server log only (F17)."""
    review_ids = set(review_ids or ())
    pending = _load_pending_reviews()
    results: List[Dict[str, Any]] = []
    reviewed = updated = queued = failed = 0

    for item in pending:
        if reviewed >= limit:
            break
        if cancel_event and cancel_event.is_set():
            if log is not None:
                log.append("[cancelled]")
            break
        item = item if isinstance(item, dict) else {}
        path = _review_path_text(item.get("path"))
        review_item_id = f"pending:{path}" if path else ""
        if review_ids and review_item_id not in review_ids and path not in review_ids:
            continue
        reviewed += 1
        try:
            suggestion = item.get("suggestion") if isinstance(item.get("suggestion"), dict) else {}
            release_group_id = _extract_mb_uuid(
                _s(suggestion.get("mb_releasegroupid") or item.get("mb_releasegroupid"))
            )
            representative_release_id = _extract_mb_uuid(
                _s(suggestion.get("representative_mb_albumid") or suggestion.get("mb_albumid"))
            )
            if not path or (not representative_release_id and not release_group_id):
                failed += 1
                results.append({
                    "ok": False,
                    "review_item_id": review_item_id,
                    "path": path,
                    "error": "Review item has no source path or MusicBrainz Release Group ID.",
                })
                continue
            # Taken before the comparison, so files that change while it runs
            # leave the stored match stale rather than apparently current.
            folder_signature = _import_review_folder_signature(path)
            comparison = _candidate_track_comparison_payload(
                representative_release_id,
                path,
                release_group_id=release_group_id,
            )
            if not comparison.get("ok"):
                failed += 1
                results.append({
                    "ok": False,
                    "review_item_id": review_item_id,
                    "path": path,
                    "error": comparison.get("error") or "Track comparison failed.",
                })
                continue
            representative_release_id = _extract_mb_uuid(
                _s(comparison.get("representative_release_id") or comparison.get("mb_albumid") or representative_release_id)
            )
            try:
                existing_album_id = int((suggestion.get("existing_album_ids") or [0])[0] or 0)
            except (TypeError, ValueError, IndexError, KeyError):
                existing_album_id = 0
            acoustic_preflight = _run_ai_release_preflight(
                path,
                representative_release_id,
                existing_album_id=existing_album_id,
                # Same as the manual-validate path: real per-file AcoustID
                # evidence so the stored decision reports no_result accurately.
                fingerprint_evidence=True,
            ) if representative_release_id else None
            preflight = _import_review_revalidation_preflight(comparison, acoustic_preflight)
            selected_match = _import_review_build_revalidated_match(item, comparison, preflight)
            selected_match["folder_signature"] = folder_signature
            note = selected_match.get("preflight_reason", "")
            if _update_pending_review_revalidation(path, selected_match, preflight, note):
                updated += 1
            auto_payload = {
                "path": path,
                "review_item_id": review_item_id,
                "mb_albumid": selected_match.get("representative_release_id", ""),
                "mb_releasegroupid": selected_match.get("release_group_id", ""),
                "artist": selected_match.get("artist", ""),
                "album": selected_match.get("album", ""),
                "year": selected_match.get("year", ""),
                "existing_album_id": existing_album_id,
                "track_mapping": selected_match.get("track_mapping") or [],
                "selected_match": selected_match,
                "confidence_score": selected_match.get("confidence_score"),
                "ai_suggestion": suggestion,
            }
            eligibility = evaluate_import_eligibility(auto_payload)
            result = {
                "ok": True,
                "review_item_id": review_item_id,
                "path": path,
                "selected_match": selected_match,
                "eligibility": eligibility,
                "queued": False,
            }
            if auto_enqueue and eligibility.get("eligible"):
                try:
                    with _import_review_auto_lock:
                        queue_result = _import_review_start_auto_import(auto_payload, eligibility)
                    result.update({
                        "queued": bool(queue_result.get("queued")),
                        "job_id": queue_result.get("job_id", ""),
                        "existing_job": bool(queue_result.get("existing_job")),
                    })
                    queued += 1 if result.get("queued") else 0
                except Exception as ex:
                    failed += 1
                    _app_logger.warning("import review revalidate: queueing %r failed: %s", path, type(ex).__name__)
                    result.update({"ok": False, "error": "Could not queue this import.", "queued": False})
            results.append(result)
            if log is not None:
                log.append(f"{Path(path).name or path}: {'queued' if result.get('queued') else ('failed' if not result['ok'] else 'revalidated')}")

        except Exception as ex:
            # LOW-3: one bad stored item never aborts the job, and the job
            # log/result carry fixed text, never the exception string.
            failed += 1
            _app_logger.warning("import review revalidate: item %r failed: %s", path, type(ex).__name__)
            results.append({"ok": False, "review_item_id": review_item_id, "path": path,
                            "error": "Could not revalidate this item."})
            if log is not None:
                log.append(f"{Path(path).name or path}: failed")
    summary = {
        "ok": True,
        "reviewed_count": reviewed,
        "updated_count": updated,
        "queued_count": queued,
        "failed_count": failed,
        "items": results,
    }
    if log is not None:
        log.append(f"Revalidated {reviewed}; updated {updated}; queued {queued}; failed {failed}.")
    return summary


IMPORT_REVIEW_REVALIDATE_JOB_ITEMS_MAX = 200


def _compact_revalidation_summary(summary: Dict[str, Any],
                                  cap: int = IMPORT_REVIEW_REVALIDATE_JOB_ITEMS_MAX) -> Dict[str, Any]:
    """The persisted job result (QA N3): counts plus at most ``cap`` rows of
    id, path, status and error -- no selected_match or track mapping."""
    items = summary.get("items") or []
    rows = []
    for row in items[:cap]:
        if not row.get("ok"):
            status = "failed"
        elif row.get("queued"):
            status = "queued"
        elif (row.get("eligibility") or {}).get("eligible"):
            status = "eligible"
        else:
            status = "revalidated"
        rows.append({"review_item_id": row.get("review_item_id", ""), "path": row.get("path", ""),
                     "status": status, "error": row.get("error", "")})
    compact = {k: v for k, v in summary.items() if k != "items"}
    compact["items"] = rows
    compact["items_truncated"] = len(items) > cap
    return compact
