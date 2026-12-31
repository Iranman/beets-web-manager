"""Folder import into Beets: eligibility, targeting and attach (ARCH-001).
"""

from __future__ import annotations
from backend.json_state import atomic_write_json

import copy, hashlib, json, logging, math, os, re, sqlite3, stat, threading, time
import backend.job_contract as job_contract
from backend.matching import verify_audio_against_request
from pathlib import Path
from dataclasses import dataclass, field, replace as _dc_replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from backend.app_runtime import AUDIO_EXT, DOWNLOADS_ROOT, LOG_FILE, MUSIC_ROOT, TORRENT_SOURCE_ROOTS, _MB_TRACK_PREFLIGHT_MATCH_THRESHOLD, _MB_TRACK_REPAIR_MATCH_THRESHOLD, _MB_UUID_RE, _UNRESOLVED_TEMPLATE_TOKEN_RE, _env_int, _extract_mb_uuid, _s
from backend.ai_service import NO_METADATA_SOURCE_REASON, beets_metadata_source_loaded
from backend.import_identity import SIBLING_MEDIA_REASON, folder_edition_layout, sibling_media_folders
from backend.ai_service import _record_recent_import_for_album, _ai_match_evidence_packet, _ai_suggestion_names_import, _auto_merge_case_duplicate_artist_folder, _music_format_inspection_incomplete_error, _music_format_policy_rejection_error, _record_ai_match, _validate_import_source_audio, _has_hardlinked_file
from backend.library_service import _app_managed_download_path, _build_folder_evidence, _delete_source_if_proven_in_library, _preserve_torrent_source_path, _resolve_album_release_for_import, _source_audio_missing_track_scan, _strip_year_from_album_name, _target_preview_year
from backend.ai_evidence_service import _track_ai_similarity
from backend.pending_review_store import _pending_review_has_path_or_overlap, _library_album_ids_for_folder, _load_recorded_import_skips, _queue_folder_for_manual_review, _record_import_skips, _remove_pending_review_for_path
import backend.recovery_carrier as recovery_carrier
import backend.recovery_service as recovery_service
from backend.recovery_service import KEPT_STAGING_MARKER
from backend.playlist_service import _music_format_preferences
from backend.ai_batch_state_service import _is_music_format_policy_handled_error
from backend.import_reconciliation_service import _remaining_audio_files, _resolve_import_review_cleanup_file, _resolve_import_review_selected_audio_file
from backend.app_runtime import _path_is_under, validated_downloads_root
from backend.slskd import APP_DOWNLOAD_MARKER, RECOVERY_ORIGINAL_NAMES_SIDECAR, app_download_marker_valid, stage_selected_audio_files as _stage_selected_audio_files_impl
from backend.import_guard import filter_wanted_tracks_against_missing as _guard_filter_wanted_tracks_against_missing
from backend.audio_preferences import AudioInspectionIncomplete, mark_needs_replacement as _mark_music_format_needs_replacement, validate_audio_file as _validate_audio_file_preferences, validate_audio_properties as _validate_audio_properties, handle_rejected_download as _handle_rejected_audio_download
from backend.title_normalize import restore_time_colon_title as _restore_time_colon_title
from backend.beets_adapter import lib, beets_adapter, BeetsError, BeetsUnavailableError, BeetsAuthError
import backend.composite_workflows as composite_workflows
import backend.import_reconciliation as _import_reconciliation
import backend.item_replacement as _item_replacement
import helpers_mb
from backend.acoustid_service import (ACOUSTID_FAILURE_MESSAGES, _acoustid_fingerprint_ids,
                                      _acoustid_hits_or_none,
                                      _acoustid_lookup_cached_outcome, _album_item_abs_path,
                                      acoustid_failure_status)
from backend.artwork_service import _ART_EXTS, _move_artwork_to_target
from backend.slskd_service import _normalise_wanted_tracks, _slskd_title_guess_from_name, _slskd_title_norm, _strip_track_filename_id_suffix, _wanted_track_label
from backend.matching_service import BEETS_SKIP_REASON_CODES, EXISTING_ALBUM_MERGE_FAILED, EXISTING_ALBUM_MERGE_FAILED_MESSAGE, _album_mb_completeness, _album_track_score, _artist_folder_name_without_mbid, _audio_position_from_path, _best_album_track_match, _cached_mb_release_tracklist, _fetch_mb_release_tracklist, _folder_release_preflight, _invalidate_lib_cache, _match_tracks_from_mb, _preflight_review_reason, _repair_album_mbid_sticking_once
from backend.app_runtime import jobs
from backend.job_service import _wait_for_child_job
from backend.musicbrainz_service import _mb_release_track_count
from backend.serializers import _review_path_text, _client_review_origin, _client_review_suggestion, _import_review_path_text_error, _json_from_flask_response, _resolve_import_review_source_path, _contained_real_dir
from backend.pending_review_store import _finalize_pending_review_format_policy_rejection, _load_pending_reviews, _mark_pending_review_status, _pending_review_matches, _pending_review_path_key, _terminal_failure_code_for_kept_album
from backend.pending_review_store import QUALITY_UPGRADE_INFORMATIONAL, _pending_review_is_quality_upgrade, _pending_review_missing_track_album_id
from backend.app_runtime import PLEX_SYNC_AUTO_REFRESH
from backend.library_service import _review_torrent_files_protected
from backend.plex_service import _plex_configured, _trigger_plex_refresh

# ── ARCH-001 extracted code ──


def _beet_import_timeout_for_count(count: int, minimum: int = 300, maximum: int = 1200) -> int:
    """Scale beet import timeout with a known audio-file count while
    keeping a hard cap. Shared formula for _beet_import_timeout() (local
    scan) and reimport_disk() (engine-supplied audio_count -- SEC-002
    Wave 8 ARCH-003, since this route's source is not locally scannable)."""
    return max(minimum, min(maximum, 180 + (max(0, int(count or 0)) * 20)))


def _wanted_tracks_not_in_album(existing_album_id: int, mb_albumid: str,
                                wanted_tracks: List[Dict[str, Any]],
                                log: list, strict: bool = False) -> List[Dict[str, Any]]:
    """Filter a requested track list against the current library state.
    ``strict``: a failed read raises instead of keeping every requested
    track (a download must not run on an unread library, #889 review)."""
    if not existing_album_id or not mb_albumid:
        return wanted_tracks
    try:
        comp = _album_mb_completeness(existing_album_id, mb_albumid, log)
    except Exception as ex:
        if strict:
            raise
        log.append(f"  [import] WARN: could not refresh missing-track list: {ex}")
        return wanted_tracks

    missing_now = _normalise_wanted_tracks(comp.get("missing") or [])
    extra_count = int(comp.get("extra_count") or 0)
    if extra_count and not missing_now:
        log.append(
            f"  [import] Selected MusicBrainz release is complete, but album has "
            f"{extra_count} extra track(s) not on that release. Verify the edition or "
            "run Album Track Cleanup."
        )
    if not wanted_tracks:
        return missing_now
    filtered = _guard_filter_wanted_tracks_against_missing(
        wanted_tracks,
        missing_now,
        title_norm_fn=_slskd_title_norm,
    )
    skipped = len(wanted_tracks) - len(filtered)
    if skipped:
        log.append(f"  [import] Skipping {skipped} requested track(s) that are already in the library")
    return filtered


def _recovery_stage_prefix_for(source_folder: str) -> Optional[str]:
    """Best-effort DETERMINISTIC staging prefix for a recovery: the stable
    recovery-identity key of the carrier bound to ``source_folder`` (never the
    folder name). Threading it into the staging layer makes every retry of the
    SAME recovery reuse one ``_beets_missing_import/rec-<hex>-<album>`` folder
    instead of minting a fresh uuid family each attempt (the duplicate-folder
    storm). Returns None (random uuid, unchanged behaviour) off the recovery
    path or on any lookup failure -- a strict no-op when no carrier is bound.
    The value is a fixed-length hex-of-a-hash; the staging layer still
    re-sanitises it and re-checks containment (SEC-007/#325)."""
    if not _s(source_folder).strip():
        return None
    try:
        carrier = recovery_carrier.load_for_folder(source_folder)
    except Exception:
        return None
    key = _s((carrier or {}).get("recovery_identity_key")).strip().lower()
    return ("rec-" + key[:16]) if key else None


def _recovery_auto_insert_authorized(folder_path: str, carrier_id: str,
                                     *, client_releasegroupid: str = "",
                                     client_existing_album_id: int = 0,
                                     log: Optional[list] = None) -> Dict[str, Any]:
    """ARCH-030 Step 4 (library-transaction): the matching contract's
    ``action_allowed=True`` is the ONLY authorization to auto-insert a staged
    recovery's files into the library.

    ``carrier_id`` (set by the recovery advancer; a human Review confirm never
    sets it) marks an UNATTENDED auto-insert. The authorization consumed here is
    the SERVER-side ``matching_decision`` the advancer already attached to the
    carrier -- this reads that boolean, it NEVER recomputes a more permissive one
    -- and the carrier is resolved from the FOLDER binding (not the client id) so
    a client cannot aim an authorized carrier at an arbitrary folder. On refusal
    the carrier is kept in manual review with the contract's reason, and no job
    is started / no file is touched. Fail-closed: a missing/empty decision or an
    unbound folder refuses. A VERIFIED_SUBSET authorization only ever reaches the
    existing-album missing-track merge, which acts on the carrier's wanted subset
    -- never the whole release.

    C3 (target binding): matching ``carrier_id`` to the folder is not enough --
    ``start_folder_import_with_id`` would otherwise use the CLIENT payload's
    ``mb_albumid``/release group/existing album, so a crafted request with a
    valid authorized carrier + its folder but a DIFFERENT target could aim the
    authorized insert elsewhere. The target is therefore refused when the
    client's release group or existing album DIVERGES from the carrier's, and on
    success the carrier record is returned so the caller RE-DERIVES the whole
    target (RG / release / existing album / wanted subset) from the carrier --
    never the client payload.

    C7 (CAS): the refusal transition back to ``review_required`` is a
    compare-and-set on a FRESH read, so a concurrent claim that moved the carrier
    to ``importing`` (or any other state) is never clobbered back into review.
    Mirrors the F9 fallback in ``recovery_service.advance_stuck_carriers``."""
    try:
        carrier = recovery_carrier.load_for_folder(folder_path)
    except Exception:
        carrier = None
    if not carrier or _s(carrier.get("carrier_id")) != _s(carrier_id).strip():
        return {"ok": False,
                "reason": "recovery carrier is not bound to this folder; auto-insert refused"}
    # C3: bind to the carrier's OWN canonical identity. Refuse a client target
    # that diverges from it (the caller re-derives the rest from the carrier).
    carrier_rg = _extract_mb_uuid(_s(carrier.get("mb_releasegroupid")))
    req_rg = _extract_mb_uuid(_s(client_releasegroupid))
    if req_rg and carrier_rg and req_rg != carrier_rg:
        return {"ok": False, "code": "recovery_target_mismatch",
                "reason": "recovery auto-insert target diverges from the authorizing "
                          "carrier's release group; refused"}
    try:
        carrier_album = int(carrier.get("existing_album_id") or 0)
    except Exception:
        carrier_album = 0
    try:
        req_album = int(client_existing_album_id or 0)
    except Exception:
        req_album = 0
    if req_album and carrier_album and req_album != carrier_album:
        return {"ok": False, "code": "recovery_target_mismatch",
                "reason": "recovery auto-insert target diverges from the authorizing "
                          "carrier's existing album; refused"}
    decision = carrier.get("matching_decision") if isinstance(carrier.get("matching_decision"), dict) else {}
    if decision.get("action_allowed") is True:
        return {"ok": True, "carrier": carrier}
    reason = (_s(decision.get("reason")) or _s(decision.get("eligibility_reason"))
              or _s(decision.get("explanation"))
              or "matching contract did not authorize an auto-insert (identity not verified)")
    try:
        current = recovery_carrier.get_carrier(_s(carrier.get("carrier_id"))) or carrier
        cur_state = _s(current.get("state"))
        if cur_state in recovery_carrier.ADVANCER_STATES and cur_state != "review_required":
            recovery_carrier.advance_state(
                _s(current.get("carrier_id")), "review_required",
                payload_extra={"advancer_reason": reason},
                expected_revision=int(current.get("revision") or 0))
    except recovery_carrier.RecoveryCarrierConflictError:
        # A concurrent transition landed since the re-read; skip rather than
        # overwrite -- the next sweep re-evaluates it fresh.
        pass
    except Exception:
        pass
    if log is not None:
        log.append(f"[recovery] auto-insert refused by matching contract: {reason}")
    return {"ok": False, "reason": reason}


def _recovery_slot_authorized(folder_path: str) -> bool:
    """True when the recovery carrier bound to ``folder_path`` carries a
    gate-authorized slot decision (matching_decision.action_allowed is True).

    This is the SAME server-side authorization the unattended auto-insert gate
    consumes in ``_recovery_auto_insert_authorized`` -- it is only READ here, via
    the folder binding (never the client, never recomputed, never relaxed).
    Under the Option C double-corroboration policy (docs/adr/0007) a
    VERIFIED_SUBSET / DETERMINISTIC_METADATA_SLOT decision can be
    action_allowed=True yet still be routed to manual review, so both the
    unattended advance and the human-confirmed merge of that same slot read it
    here to let the fill complete. Fail closed: no carrier, a non-dict/empty
    decision, or action_allowed!=True -> False (strict AcoustID gate)."""
    try:
        carrier = recovery_carrier.load_for_folder(folder_path)
    except Exception:
        return False
    decision = (carrier or {}).get("matching_decision")
    return isinstance(decision, dict) and decision.get("action_allowed") is True


def _stage_selected_audio_files(aldir: str, audio_files: List[Path],
                                artist: str, album: str, log: list,
                                force_stage: bool = False,
                                target_tracks: Optional[List[Dict[str, Any]]] = None,
                                stage_prefix: Optional[str] = None) -> str:
    """Copy a selected subset to a clean import folder when the source has extras.

    ``stage_prefix`` pins the staged-folder name deterministically so a recovery
    reuses one folder across retries; when not supplied it is derived from a
    recovery carrier bound to ``aldir`` (if any), so every call site gets the
    reuse behaviour without threading identity through each of them."""
    # #427: a folder the app already staged that holds exactly the selected
    # files is imported in place; a second copy would leave the Review row and
    # the acquisition cleanup pointing at different folders.
    stage_root = os.path.normpath(str(validated_downloads_root() / "_beets_missing_import"))
    source = os.path.normpath(str(aldir))
    if source != stage_root and source.startswith(stage_root + os.sep):
        try:
            present = {p.resolve(strict=False) for p in Path(aldir).rglob("*")
                       if p.is_file() and p.suffix.lower() in AUDIO_EXT}
            selected = {Path(p).resolve(strict=False) for p in audio_files}
        except OSError:
            present = set()
        if present and present == selected:
            log.append(f"  [import] Using staged folder in place: {aldir}")
            return aldir
    if stage_prefix is None:
        stage_prefix = _recovery_stage_prefix_for(aldir)
    # Validated root only; an unsafe DOWNLOADS_ROOT raises the setup-block
    # message instead of creating _beets_missing_import inside it (#268 S-2).
    return _stage_selected_audio_files_impl(
        validated_downloads_root(), AUDIO_EXT, aldir, audio_files, artist, album, log,
        force_stage=force_stage,
        target_tracks=target_tracks,
        stage_prefix=stage_prefix,
    )


def _wanted_track_matches(row: Dict[str, Any], t: Dict[str, Any]) -> bool:
    """True when ``row`` is the wanted track ``t``. When both sides carry a
    recording id it decides (#447): with album-wide numbering a matching
    disc/track slot can hold a different recording. The slot is only the
    fallback when either side has no recording id."""
    rid = _s(t.get("mb_trackid")).strip().lower()
    row_rid = _s(row.get("mb_trackid")).strip().lower()
    if rid and row_rid:
        return row_rid == rid
    return bool(int(t.get("track") or 0)
                and (int(row.get("disc") or 1), int(row.get("track") or 0))
                == (int(t.get("disc") or 1), int(t.get("track") or 0)))


def _prune_stale_wanted_rows_before_import(existing_album_id: int, mb_albumid: str,
                                           wanted_tracks: List[Dict[str, Any]],
                                           log: list) -> int:
    """Remove missing-file rows that would make Beets reject a downloaded replacement."""
    wanted = _normalise_wanted_tracks(wanted_tracks)
    if not existing_album_id or not wanted:
        return 0
    wanted_pairs = {
        (int(t.get("disc") or 1), int(t.get("track") or 0))
        for t in wanted if int(t.get("track") or 0)
    }
    wanted_mbids = {
        _s(t.get("mb_trackid", "")).strip().lower()
        for t in wanted if t.get("mb_trackid")
    }
    if not wanted_pairs and not wanted_mbids:
        return 0

    def _row_matches_wanted(row: Dict[str, Any]) -> bool:
        pair = (int(row["disc"] or 1), int(row["track"] or 0))
        row_mbid = _s(row["mb_trackid"]) if "mb_trackid" in row.keys() else ""
        row_mbid = row_mbid.strip().lower()
        if any(_wanted_track_matches(row, t) for t in wanted):
            return True
        # The fuzzy fallback never overrides a recording-id conflict (#447):
        # a row whose recording id differs from a wanted track's is not it.
        fuzzy_targets = [t for t in wanted if not (row_mbid and t.get("mb_trackid"))]
        item = {
            "title": _s(row["title"]) if "title" in row.keys() else "",
            "path": "",
            "disc": pair[0],
            "track": pair[1],
            "mb_trackid": row_mbid,
            "length": float(row["length"] or 0) if "length" in row.keys() else 0.0,
        }
        return any(
            _album_track_score(item, target) >= _MB_TRACK_REPAIR_MATCH_THRESHOLD
            for target in fuzzy_targets
        )

    try:
        items = composite_workflows.find_all_items_by_album_id(int(existing_album_id))
        rows = sorted(
            items,
            key=lambda r: (int(r.get("disc") or 1), int(r.get("track") or 0), int(r.get("id") or 0)),
        )
        delete_ids: List[int] = []
        labels: List[str] = []
        for row in rows:
            raw_path = _s(row.get("path") or "")
            iid = int(row.get("id") or 0)
            if not iid:
                continue
            # Only a Beets item row whose file is provably gone (path-query fix).
            # This used to ask Beets whether an item had this path -- always
            # true for the row itself, and with the broken path query always
            # false, so rows of files that still existed were removed.
            if not composite_workflows.item_file_missing(raw_path):
                continue
            if not _row_matches_wanted(row):
                continue
            delete_ids.append(iid)
            labels.append(
                f"{int(row.get('disc') or 1)}.{int(row.get('track') or 0):02d} "
                f"{_s(row.get('title') or '')}"
            )
        if not delete_ids:
            return 0
        # Rows whose files are already missing: rows-only removal, files are
        # never touched (S1). Authorised by the operator's import request.
        app_res = composite_workflows.remove_item_rows_keep_files(
            delete_ids, reason="stale wanted rows before re-import",
            approved_by="operator import request (stale missing rows)")
        removed = list(app_res.get("deleted_items") or [])
        if not app_res.get("ok"):
            raise RuntimeError(
                (app_res.get("error") or "stale wanted-row removal did not complete")
                + f" (removed {len(removed)} of {len(delete_ids)}; operation {app_res.get('operation_id')})")
        label_text = ", ".join(labels[:5])
        log.append(
            "  [import] Removed "
            f"{len(removed)} stale missing DB row(s) before duplicate check (files untouched)"
            + (f": {label_text}" if label_text else "")
        )
        return len(removed)
    except Exception as ex:
        log.append(f"  [import] WARN stale wanted-row cleanup skipped: {ex}")
        return 0


class _ExistingAlbumMergeFailed(RuntimeError):
    """The engine reconcile into the existing album was attempted and did not
    complete (plan or apply not ok, or an exception). The imported album row
    is left as it is; the caller routes the folder to Review."""


# ── HOOK(library-transaction): missing-track recovery carrier wiring ─────────
# These helpers consume backend.recovery_carrier READ-ONLY via its published
# API (load_for_folder / advance_state) and NEVER touch the carrier spine or
# add a mutation path. They only gate and state-drive the existing, already
# transaction-backed merge below, so a verified single-track recovery reuses
# the same preview/apply/audit/recovery + durable rollback every merge gets.


def _recovery_carrier_for_merge(source_folder: str, existing_album_id: int,
                                log: list) -> Optional[Dict[str, Any]]:
    """Return the recovery carrier importing a verified track into THIS
    existing album, or None for an ordinary (carrier-less) merge.

    The carrier is looked up by the staged folder PATH (never parsed from its
    name) and engages only when it names this exact existing_album_id. Any
    lookup failure is swallowed: a missing or broken carrier simply means the
    ordinary merge runs unchanged, so this is a strict no-op off the recovery
    path."""
    if not _s(source_folder).strip():
        return None
    try:
        carrier = recovery_carrier.load_for_folder(source_folder)
    except Exception as ex:
        log.append(f"  [merge] recovery carrier lookup skipped ({ex}); ordinary merge.")
        return None
    if not carrier:
        return None
    if int(carrier.get("existing_album_id") or 0) != int(existing_album_id):
        # A carrier bound for a different album must never steer this merge.
        return None
    return carrier


def _recovery_slot_present(existing_items: Iterable[Dict[str, Any]],
                           expected: Dict[str, Any], *,
                           strict: bool = False,
                           exists_fn: Optional[Callable[[Dict[str, Any]], bool]] = None) -> bool:
    """True when the existing album already holds the expected (missing) track
    -- matched by recording id or by (disc, track) slot. Proves the track is
    NOT missing, so re-importing it would duplicate audio.

    ``strict`` (NF-2, used by the IMPORTED delivery decision): when the expected
    track carries a recording id, ONLY a row with that recording id satisfies it;
    the (disc, track) position branch is a fallback used solely when no recording
    id is available to compare. So a DIFFERENT recording occupying the same slot
    can never read as delivered. The default (tolerant, position OR rid) is kept
    for the precheck double-import guard, where counting a position collision as
    'present' routes the folder to Review -- the safe direction, not loosened.
    This only ever makes IMPORTED harder to reach, never easier.

    ``exists_fn`` (NF-2): when given, a row that matched the slot/rid counts only
    if ``exists_fn`` also confirms its file is present, so a stale DB row whose
    audio is gone does not read as delivered. It runs only on an already-matched
    row, so it adds at most one stat per matched row -- no album-wide scan."""
    rid = _s(expected.get("recording_id")).strip().lower()
    try:
        exp_disc, exp_track = int(expected.get("disc") or 1), int(expected.get("track") or 0)
    except (TypeError, ValueError):
        exp_disc, exp_track = 1, 0
    for row in existing_items or []:
        matched = False
        if rid and _s(row.get("mb_trackid")).strip().lower() == rid:
            matched = True
        elif exp_track and not (strict and rid) and \
                (int(row.get("disc") or 1), int(row.get("track") or 0)) == (exp_disc, exp_track):
            matched = True
        if matched and (exists_fn is None or exists_fn(row)):
            return True
    return False


def _recovery_claim_importing(carrier: Dict[str, Any], log: list) -> None:
    """Claim the carrier for this import with a compare-and-swap into
    ``importing``. A carrier already in ``importing``/``imported``, or a lost
    CAS, means another recovery job owns this track: refuse WITHOUT touching
    the carrier (its owner drives it) so two jobs never import the same track.

    The CAS on the carrier plus the album resource locks the reconcile apply
    already takes together serialise concurrent recoveries -- no new lock."""
    cid = _s(carrier.get("carrier_id"))
    state = _s(carrier.get("state"))
    if state in ("importing", "imported"):
        raise _ExistingAlbumMergeFailed(
            f"a concurrent recovery job already holds carrier {cid} (state {state!r}); "
            "nothing was imported")
    try:
        updated = recovery_carrier.advance_state(
            cid, "importing", expected_revision=int(carrier.get("revision") or 0))
    except recovery_carrier.RecoveryCarrierConflictError:
        raise _ExistingAlbumMergeFailed(
            f"a concurrent recovery job is already importing carrier {cid}; nothing was imported")
    if updated is None:
        raise _ExistingAlbumMergeFailed(f"recovery carrier {cid} vanished before import")
    log.append(f"  [merge] Recovery carrier {cid}: claimed state 'importing'.")


def _recovery_precheck(carrier: Dict[str, Any], existing_album_id: int, log: list) -> None:
    """Fail-closed preconditions for a verified single-track recovery, run
    after the ``importing`` claim and BEFORE any library change: the target
    album still exists and every expected (missing) track is still absent. A
    failed precheck advances the carrier to ``review_required`` (the folder is
    routed to Review WITH its structured identity) and raises -- no duplicate
    is imported and nothing is deleted."""
    cid = _s(carrier.get("carrier_id"))

    def _to_review(reason: str) -> None:
        try:
            recovery_carrier.advance_state(cid, "review_required")
        except Exception as ex:  # state driving must never mask the real reason
            log.append(f"  [merge] WARN carrier {cid} review_required not recorded: {ex}")
        raise _ExistingAlbumMergeFailed(reason)

    try:
        album = composite_workflows.get_album(int(existing_album_id))
    except BeetsUnavailableError:
        raise
    if not album:
        _to_review(f"the target album_id {existing_album_id} no longer exists; "
                   f"recovery carrier {cid} routed to Review")
    try:
        existing_items = composite_workflows.find_all_items_by_album_id(int(existing_album_id))
    except BeetsUnavailableError:
        raise
    present = [t for t in (carrier.get("expected_tracks") or [])
               if _recovery_slot_present(existing_items, t)]
    if present:
        labels = ", ".join(_wanted_track_label(t) for t in present[:5])
        _to_review(f"the expected track(s) are already on album_id {existing_album_id} "
                   f"({labels}); carrier {cid} routed to Review to avoid a duplicate import")


def _recovery_intended_tracks(carrier: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The tracks this recovery is responsible for -- expected (missing) tracks
    PLUS any wanted tracks -- normalised to the {recording_id, disc, track}
    shape ``_recovery_slot_present`` matches. This is the SAME set the
    acquisition resume short-circuit treats as 'covered'
    (expected_tracks ∪ wanted_tracks), so a carrier reaches IMPORTED only when
    every track that set would report covered is actually on the album.

    Entries with neither a recording id nor a positive track number are
    dropped: they are unidentifiable and the coverage signature ignores them
    too, so they must not make a full delivery look partial.

    NF-3 (resolved -- accept by design, not stranding): dropping an
    unidentifiable intended track is the SAFE choice, and the alternative
    (classifying delivery ``review_required`` whenever one is present) would
    strand the identifiable tracks. An entry with no recording id and track<=0
    can NEVER satisfy ``_recovery_slot_present`` (no rid to match, and the
    position branch needs a positive track), so keeping it in the intended set
    would make ``_recovery_fully_delivered`` permanently False -> the carrier
    could never reach ``imported``/IMPORTED even after every identifiable track
    is on the album, leaving the whole recovery stuck in review with no evidence
    that could ever flip it. Instead the complementary acquisition gate
    (``acquisition_service._requested_tracks_covered`` F5) treats such a track
    as UNPROVEN, so the IMPORTED/PLEX resume short-circuit never fires for a
    request that contains one and a resubmit re-recovers it -- no stranding.
    (Regression: tests/test_mtr_recovery_merge.py::test_unidentifiable_intended
    _track_does_not_block_imported.)"""
    out: List[Dict[str, Any]] = []
    for t in (list(carrier.get("expected_tracks") or [])
              + list(carrier.get("wanted_tracks") or [])):
        if not isinstance(t, dict):
            continue
        rid = _s(t.get("recording_id") or t.get("mb_trackid")).strip()
        try:
            track = int(t.get("track") or 0)
        except (TypeError, ValueError):
            track = 0
        if not rid and track <= 0:
            continue
        out.append({"recording_id": rid, "disc": t.get("disc"), "track": track})
    return out


def _recovery_fully_delivered(carrier: Dict[str, Any],
                              present_items: Iterable[Dict[str, Any]], log: list,
                              *, exists_fn: Optional[Callable[[Dict[str, Any]], bool]] = None) -> bool:
    """True only when EVERY intended track of this recovery is present in the
    album as it stands after this merge (``present_items`` = the existing
    album's rows plus the imported rows this merge moves onto it). A strict
    subset -- some intended tracks still undelivered -- returns False so the
    carrier is NOT marked IMPORTED (QA-2-r / Finding F-2): a partial recovery
    stays recoverable and a later resubmission of an undelivered track is not
    short-circuited as already-imported and stranded.

    An empty intended set means there is nothing to prove partial, so the prior
    'a move happened' outcome stands (tolerant, mirrors the coverage check)."""
    intended = _recovery_intended_tracks(carrier)
    if not intended:
        return True
    rows = list(present_items or [])
    # NF-2: strict rid matching (a recording id is satisfied only by its own
    # recording, never by a different one sharing the slot) + file presence.
    undelivered = [t for t in intended
                   if not _recovery_slot_present(rows, t, strict=True, exists_fn=exists_fn)]
    if undelivered:
        log.append(f"  [merge] partial recovery: {len(undelivered)}/{len(intended)} expected/wanted "
                   f"track(s) not delivered; carrier NOT marked IMPORTED.")
        return False
    return True


def _recovery_mark_outcome(carrier: Dict[str, Any], result: int, existing_album_id: int,
                           present_items: Iterable[Dict[str, Any]],
                           recon_op_id: str, log: list,
                           *, exists_fn: Optional[Callable[[Dict[str, Any]], bool]] = None) -> None:
    """Drive the carrier to its terminal state once the merge body returned.
    IMPORTED is reached ONLY when the merge landed on the existing album
    (``result == existing_album_id``) AND every expected/wanted track of this
    recovery is actually delivered (``_recovery_fully_delivered``). Anything
    else -- a different identity, nothing merged, or a PARTIAL delivery where
    only some intended tracks landed -- goes to ``review_required`` so the
    operator decides and an undelivered track is never falsely reported
    'imported' nor stranded (QA-2-r / F-2).

    The reconcile transaction id is only logged: it is already a durable,
    independently recoverable record (transaction_recovery), and writing it as
    carrier ``evidence`` would clobber music-identity's verification_evidence."""
    cid = _s(carrier.get("carrier_id"))
    try:
        if int(result) == int(existing_album_id) and _recovery_fully_delivered(
                carrier, present_items, log, exists_fn=exists_fn):
            recovery_carrier.advance_state(cid, "imported", checkpoint="IMPORTED")
            log.append(f"  [merge] Recovery carrier {cid}: state 'imported', checkpoint IMPORTED "
                       f"(reconcile tx {recon_op_id or 'n/a'}).")
        else:
            recovery_carrier.advance_state(cid, "review_required")
            log.append(f"  [merge] Recovery carrier {cid}: not fully delivered onto album_id "
                       f"{existing_album_id}; state 'review_required'.")
    except Exception as ex:
        log.append(f"  [merge] WARN carrier {cid} outcome state not recorded: {ex}")


def _recovery_mark_failed(carrier: Optional[Dict[str, Any]], log: list) -> None:
    """A merge that raised leaves a recoverable transaction state and the
    imported row untouched; mark the carrier ``failed`` (resumable) so the
    workflow does not look mid-import after a crash. Never raises."""
    if not carrier:
        return
    cid = _s(carrier.get("carrier_id"))
    try:
        recovery_carrier.advance_state(cid, "failed")
        log.append(f"  [merge] Recovery carrier {cid}: state 'failed' (recoverable; imported row kept).")
    except Exception as ex:
        log.append(f"  [merge] WARN carrier {cid} failed-state not recorded: {ex}")


def _recovery_rebind_restaged(original_folder: str, staged_folder: str,
                              existing_album_id: int, log: list) -> None:
    """F5/F6: a recovery carrier is bound to the ORIGINAL review folder. When
    the still-missing subset is restaged to a NEW path (``_stage_selected_audio_files``)
    before the merge's ``load_for_folder`` lookup, rebind the carrier to the
    staged path so the merge still runs under carrier ownership/audit instead
    of degrading to an ordinary carrier-less merge. Best-effort: a rebind
    failure simply falls back to that ordinary merge, never breaks the import."""
    if not _s(staged_folder).strip() or staged_folder == original_folder:
        return
    try:
        carrier = recovery_carrier.load_for_folder(original_folder)
    except Exception as ex:
        log.append(f"  [recovery] rebind lookup skipped ({type(ex).__name__}); ordinary merge.")
        return
    if not carrier or int(carrier.get("existing_album_id") or 0) != int(existing_album_id or 0):
        return
    cid = _s(carrier.get("carrier_id"))
    try:
        recovery_carrier.bind_staged_folder(cid, staged_folder)
        log.append(f"  [recovery] Carrier {cid} rebound to the restaged path for merge ownership/audit.")
    except Exception as ex:
        log.append(f"  [recovery] WARN carrier {cid} rebind skipped ({type(ex).__name__}); ordinary merge.")


def _recovery_plex_sync_leg(carrier: Optional[Dict[str, Any]], log: list) -> None:
    """F9: the Plex-sync tail of the recovery workflow. Once the verified track
    reached the existing album (carrier ``imported`` + checkpoint ``IMPORTED``),
    trigger ONE best-effort Plex library refresh and advance the carrier to
    ``PLEX_SYNCED``. Best-effort and auditable:

    * the import is already COMPLETE and durable -- a Plex failure never fails
      or rolls it back; it is recorded on the carrier and the row stays intact;
    * the operator's opt-in config is respected: with ``PLEX_SYNC_AUTO_REFRESH``
      off (or Plex not configured) no refresh is forced -- the carrier records a
      skip and stays terminal ``imported`` (checkpoint ``IMPORTED``);
    * idempotent: a carrier already ``PLEX_SYNCED`` (resume/replay) is a no-op."""
    if not carrier:
        return
    cid = _s(carrier.get("carrier_id"))
    if _s(carrier.get("checkpoint")) == "PLEX_SYNCED":
        return
    if _s(carrier.get("state")) != "imported":
        # Only a confirmed imported+IMPORTED outcome gets the Plex tail; a merge
        # that went to review_required/failed is handled by its own owner.
        return

    def _record(payload_extra: Dict[str, Any], *, checkpoint: str = "") -> None:
        try:
            recovery_carrier.advance_state(cid, "imported", checkpoint=checkpoint or "",
                                           payload_extra={"plex_sync": payload_extra})
        except Exception as ex:
            log.append(f"  [merge] WARN carrier {cid} Plex outcome not recorded: {ex}")

    if not PLEX_SYNC_AUTO_REFRESH:
        _record({"status": "skipped", "reason": "auto_refresh_disabled"})
        log.append(f"  [merge] Recovery carrier {cid}: Plex refresh skipped "
                   "(PLEX_SYNC_AUTO_REFRESH off); terminal 'imported'.")
        return
    if not _plex_configured():
        _record({"status": "skipped", "reason": "plex_not_configured"})
        log.append(f"  [merge] Recovery carrier {cid}: Plex not configured; terminal 'imported'.")
        return
    try:
        synced = bool(_trigger_plex_refresh(log, workflow="recovery"))
    except Exception as ex:  # a provider error is best-effort, import intact
        log.append(f"  [plex] Recovery Plex refresh raised (import intact): {type(ex).__name__}")
        synced = False
    if synced:
        _record({"status": "synced"}, checkpoint="PLEX_SYNCED")
        log.append(f"  [merge] Recovery carrier {cid}: Plex refresh dispatched, checkpoint PLEX_SYNCED.")
    else:
        _record({"status": "failed", "reason": "refresh_not_confirmed"})
        log.append(f"  [merge] Recovery carrier {cid}: Plex refresh not confirmed; "
                   "import intact, remains at checkpoint IMPORTED (retriable).")


def _merge_imported_album_into_existing(imported_album_id: int, existing_album_id: int,
                                        source_folder: str, log: list,
                                        mb_albumid: str = "",
                                        replace_existing_item_ids: Optional[Iterable[int]] = None) -> int:
    """Move newly imported items onto an existing album row.

    ARCH-002/009: album identity (Release Group) and every contested
    disc/track slot are decided by backend/import_reconciliation.py from
    canonical evidence. Text similarity never discards either file: an
    unproven slot keeps both files and both rows and is recorded for review.
    This function only gathers inputs and applies the planned engine
    transactions.

    HOOK(library-transaction): the verified single-track insertion/merge for a
    recovery carrier (backend.recovery_carrier) targets this existing album via
    the controlled transaction workflow. The carrier names existing_album_id,
    canonical mb_releasegroupid and expected track#/disc#, and carries a
    recovery/rollback state (advance_state) to reuse the merged durable
    rollback (transaction_recovery/rollback_guard) — not a new mutation path.

    Returns existing_album_id when the planned moves were applied, and
    imported_album_id when nothing was moved (different album identity,
    replacements left in Preview). Raises _ExistingAlbumMergeFailed when the
    reconcile failed or raised, so a failure is never reported as a result.
    """
    if not imported_album_id or not existing_album_id or imported_album_id == existing_album_id:
        return imported_album_id
    # HOOK(library-transaction): a recovery carrier for this staged folder and
    # this existing album turns the merge below into a verified single-track
    # insertion. Claim it (concurrency guard) and run fail-closed preconditions
    # BEFORE any library change; a carrier-less merge is unaffected.
    carrier = _recovery_carrier_for_merge(source_folder, existing_album_id, log)
    if carrier is not None:
        _recovery_claim_importing(carrier, log)   # raises if another job owns it
        _recovery_precheck(carrier, existing_album_id, log)  # raises -> review, no dup import
    recon_op_id = ""
    try:
        target_by_slot: Dict[tuple, Dict[str, Any]] = {}
        target_rgid = ""
        if mb_albumid:
            mb = _fetch_mb_release_tracklist(mb_albumid, log)
            if mb.get("ok"):
                target_rgid = _s(mb.get("release_group") or "")
                target_by_slot = {
                    (int(t.get("disc") or 1), int(t.get("track") or 0)): t
                    for t in (mb.get("tracks") or [])
                    if int(t.get("track") or 0)
                }
        try:
            existing = composite_workflows.get_album(int(existing_album_id))
            imported = composite_workflows.get_album(int(imported_album_id)) or {}
        except BeetsUnavailableError as ex:
            log.append(f"  [merge] Engine unavailable fetching albums: {ex}")
            raise
        if not existing:
            log.append(f"  [merge] Existing album_id {existing_album_id} not found; keeping imported album_id {imported_album_id}")
            return imported_album_id
        try:
            existing_items = composite_workflows.find_all_items_by_album_id(int(existing_album_id))
            imported_items = composite_workflows.find_all_items_by_album_id(int(imported_album_id))
        except BeetsUnavailableError as ex:
            log.append(f"  [merge] Engine unavailable fetching items: {ex}")
            raise

        def _hits(row: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
            # None (UNAVAILABLE) when AcoustID was not asked or did not answer,
            # never [] (NO_RESULT) (#297 N4).
            return _acoustid_hits_or_none(_album_item_abs_path(_s(row.get("path") or "")))

        def _row_file_present(row: Dict[str, Any]) -> bool:
            p = _album_item_abs_path(_s(row.get("path") or ""))
            return bool(p and Path(p).is_file())

        plan = _import_reconciliation.plan_reconciliation(
            existing_items, imported_items, target_by_slot,
            _import_reconciliation.album_identity(existing, imported, target_rgid),
            forced_replace_ids=replace_existing_item_ids or (),
            hits_fn=_hits,
            exists_fn=_row_file_present,
            similarity_fn=_track_ai_similarity,
        )
        log.append(f"  [merge] Reconciliation plan: {plan.counts()} (album identity: {plan.album.reason})")
        reviews = _import_reconciliation.record_reviews(
            plan, existing_album_id=existing_album_id, imported_album_id=imported_album_id,
            release_id=mb_albumid, source_folder=source_folder,
        )
        if reviews:
            log.append(f"  [merge] {len(reviews)} item(s) kept on both sides and queued for reconciliation review.")
        if not plan.album.same_album:
            if carrier is not None:
                _recovery_mark_outcome(carrier, imported_album_id, existing_album_id, [], recon_op_id, log)
            return imported_album_id

        reconcile_ok = True
        for pair in plan.mapping_pairs:
            # One canonical item-file replacement per slot, left in Preview:
            # both files and rows stay until an operator approves it.
            try:
                plan_res = _item_replacement.plan_verified_replacement(
                    int(pair["old_item_id"]), int(pair["new_item_id"]),
                    reason="Import album merge: verified replacement",
                    expected_recording_id=_s(pair.get("expected_recording_id")))
            except Exception as ex:
                plan_res = {"ok": False, "error": str(ex)}
            if plan_res.get("ok"):
                log.append(f"  [merge] Replacement of item {pair['old_item_id']} by imported item "
                           f"{pair['new_item_id']} planned (tx {plan_res.get('operation_id')}); awaiting approval.")
            else:
                log.append(f"  [merge] Replacement of item {pair['old_item_id']} not planned, both kept for review: "
                           f"{plan_res.get('error') or plan_res.get('code')}")

        if plan.duplicate_rows or plan.move_ids:
            dup_item_ids = [int(r["id"]) for r in plan.duplicate_rows]
            dup_details = [
                {"dup_item_id": int(r["id"]),
                 "survivor_item_ids": plan.survivors_by_slot.get(_import_reconciliation.slot_key(r), [])}
                for r in plan.duplicate_rows
            ]
            try:
                plan_res = composite_workflows.plan_existing_album_reconcile({
                    "imported_album_id": imported_album_id,
                    "existing_album_id": existing_album_id,
                    "dup_item_ids": dup_item_ids,
                    "dup_details": dup_details,
                    "move_item_ids": plan.move_ids,
                    "source_folder": source_folder,
                    "reason": "Existing album reconciliation",
                })
                if plan_res.get("ok"):
                    op_id = plan_res.get("operation_id")
                    recon_op_id = _s(op_id)
                    apply_res = composite_workflows.apply_existing_album_reconcile(op_id)
                    if apply_res.get("ok"):
                        log.append(f"  [merge] Moved {len(plan.move_ids)} imported item(s) into the existing "
                                   f"album row (tx {op_id}).")
                        if dup_item_ids:
                            cleanup_id = apply_res.get("cleanup_operation_id")
                            log.append(
                                f"  [merge] {len(dup_item_ids)} imported duplicate(s) kept; reviewed cleanup "
                                + (f"tx {cleanup_id} awaits approval." if cleanup_id
                                   else "was not planned (the copies are not proven identical)."))
                    else:
                        reconcile_ok = False
                        log.append(f"  [merge] WARN existing album reconcile apply failed: {apply_res.get('error')}")
                else:
                    reconcile_ok = False
                    log.append(f"  [merge] WARN existing album reconcile plan failed: {plan_res.get('error')}")
            except Exception as ex:
                reconcile_ok = False
                log.append(f"  [merge] WARN exception delegating existing album reconcile to engine: {ex}")

        if not reconcile_ok:
            raise _ExistingAlbumMergeFailed("the existing album reconcile did not complete")
        # Rows held for review stay untouched in the imported album row; the
        # caller then validates the existing album and never the held rows.
        attempted = bool(plan.move_ids or plan.duplicate_rows)
        result = existing_album_id if attempted else imported_album_id
        if carrier is not None:
            # Delivery is proven from the plan, not a post-apply DB re-read:
            # present_after = the existing album's rows plus the imported rows
            # this merge moves onto it. A recovery track counts as delivered
            # only if it lands in that set; a strict subset => partial (F-2).
            moved_ids = {int(i) for i in (plan.move_ids or [])}
            moved_rows = [r for r in imported_items if int(r.get("id") or 0) in moved_ids]
            present_after = list(existing_items) + moved_rows
            # NF-2: a freshly-moved row's file provably exists (the apply above
            # just placed it) but its pre-move path in `imported_items` is now
            # stale, so trust it by id; an EXISTING DB row counts as delivered
            # only when its audio file is actually present on disk. Item ids are
            # globally unique in Beets, so a moved id never collides with an
            # existing-album row.
            def _delivered_present(row: Dict[str, Any]) -> bool:
                return int(row.get("id") or 0) in moved_ids or _row_file_present(row)
            _recovery_mark_outcome(carrier, result, existing_album_id, present_after,
                                   recon_op_id, log, exists_fn=_delivered_present)
        return result
    except _ExistingAlbumMergeFailed:
        _recovery_mark_failed(carrier, log)
        raise
    except Exception as ex:
        log.append(f"  [merge] FAILED: {ex}")
        _recovery_mark_failed(carrier, log)
        raise _ExistingAlbumMergeFailed(f"merge raised: {ex}") from ex


def _start_reimport_disk_job_internal(aldir: str, mb_albumid: str,
                                      albumartist: str = "",
                                      existing_album_id: int = 0,
                                      wanted_tracks: Optional[List[Dict[str, Any]]] = None,
                                      strict_edition_guard: bool = False,
                                      replace_existing_item_ids: Optional[List[int]] = None,
                                      skip_import_lock: bool = False,
                                      review_confirmed_fill: bool = False) -> str:
    """Start the existing reimport-disk job without making an HTTP request."""
    payload = {"aldir": aldir, "mb_albumid": mb_albumid}
    if albumartist:
        payload["albumartist"] = albumartist
    if existing_album_id:
        payload["existing_album_id"] = existing_album_id
    if wanted_tracks:
        payload["wanted_tracks"] = _normalise_wanted_tracks(wanted_tracks)
    if replace_existing_item_ids:
        payload["replace_existing_item_ids"] = [int(v) for v in replace_existing_item_ids if int(v or 0)]
        payload["replace_existing"] = True
    if strict_edition_guard:
        payload["strict_edition_guard"] = True
    if skip_import_lock:
        payload["skip_import_lock"] = True
    resp = start_reimport_disk(payload, review_confirmed_fill=review_confirmed_fill)
    data = _json_from_flask_response(resp)
    if not data.get("ok") or not data.get("job_id"):
        raise RuntimeError(data.get("error") or "failed to start import job")
    return data["job_id"]


def _review_row_is_torrent_source(folder_path: str) -> bool:
    """True when a qBittorrent-batch Review row (not our staged copy) is at,
    inside or above this folder (#568): ``<row>/CD 01`` and a parent of the
    row hold the torrent's files too, so they are always copied, whatever
    ALLOW_TORRENT_SOURCE_MOVE says. Same rule as the destructive Review
    guard. An unreadable queue reads as True (copying is the safe side)."""
    if _app_managed_download_path(Path(folder_path)):
        return False
    try:
        return bool(_review_torrent_files_protected(folder_path))
    except Exception:
        return True


def _delete_staged_import_folder(folder_path: str, log: list) -> bool:
    """Remove a temporary download folder after a failed candidate.

    Accepts any path that _app_managed_download_path considers app-owned,
    provided it is not inside MUSIC_ROOT. This covers both _beets_missing_import
    staging folders (SLSKD) and fallback temp dirs created by SpotiFLAC/SoundCloud
    (e.g. 'Album - spotiflac missing <id>').
    """
    if not folder_path:
        return False
    try:
        folder = Path(folder_path).resolve(strict=False)
        music_root = MUSIC_ROOT.resolve(strict=False)
        if _path_is_under(folder, music_root):
            raise ValueError(f"Refusing to delete a folder inside the music library: {folder}")
        # The path as given, too: resolving first would erase a link the walk refuses (#566).
        if not (_app_managed_download_path(Path(folder_path)) and _app_managed_download_path(folder)):
            raise ValueError(f"'{folder}' is not a recognised app-managed download path")
        downloads_root = DOWNLOADS_ROOT.resolve(strict=False)
        if folder == downloads_root:
            return False
        if _pending_review_has_path_or_overlap(str(folder), unknown=True):
            # #427: the import queued this folder (or a child/parent of it) for
            # Review; deleting it would leave the row dangling or lose a queued
            # download. An unreadable queue keeps it too.
            log.append(f"  [import] Kept staging folder queued for Review: {folder}")
            return False
        if folder.exists():
            composite_workflows.delete_file(str(folder))
            log.append(f"  [import] Removed failed staging folder: {folder}")
            return True
    except Exception as ex:
        log.append(f"  [import] WARN staging cleanup skipped: {ex}")
    return False


# Recent imports (History) live in ai_service, the lowest layer that records them.

_IMPORT_JOB_LOCK = threading.Lock()


@dataclass(frozen=True)
class _ReimportContext:
    """What one reimport-disk job was asked to do. The values the job narrows
    as it runs (aldir, mb_albumid, existing_album_id, wanted_tracks) stay in
    its body and reach each step as arguments."""
    log: list
    cancel_event: Any
    guess_artist: str
    guess_album: str
    queue_review_on_uncertain: bool
    light_confirm: bool
    manual_mbid_override: bool
    replace_existing_item_ids: List[int]
    forced_albumartist: str
    # A person approved a missing-track Review row: the track fills the
    # existing album, and their confirm stands in for AcoustID's REVIEW verdict.
    review_confirmed_fill: bool = False


def _import_positive_item_ids(raw_ids: Any) -> List[int]:
    replace_existing_item_ids = []
    for raw_id in (raw_ids or []):
        try:
            item_id = int(raw_id or 0)
            if item_id > 0:
                replace_existing_item_ids.append(item_id)
        except Exception:
            pass
    return replace_existing_item_ids


def _reimport_inspect_source(aldir: str) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[Dict[str, Any], int]]]:
    """(engine evidence, None), or (None, the HTTP refusal)."""
    # SEC-002 Wave 8 ARCH-003: _resolve_import_review_source_path() validated
    # existence/containment/symlink-safety against THIS process's own
    # filesystem -- which has no view of MUSIC_ROOT/DOWNLOADS_ROOT in the
    # shipped web-manager topology, so it could never succeed for a real
    # path (confirmed by the mandatory two-service runtime test). The Beets
    # engine owns those mounts, so it -- not the web manager -- must be the
    # one to validate and inspect the source. inspect_import_source() is
    # engine-authoritative: it reuses the engine's own resolve_safe_path()
    # (full realpath resolution + root containment, closing symlink escapes
    # the same way) and returns only the canonical path plus bounded audio
    # evidence, never letting the caller pick its own trusted root.
    try:
        return composite_workflows.inspect_import_source(aldir, operation="reimport"), None
    except BeetsAuthError:
        return None, ({"ok": False, "error": "Beets engine authentication failed."}, 502)
    except BeetsUnavailableError:
        return None, ({"ok": False, "error": "Beets engine is unavailable."}, 502)
    except BeetsError as exc:
        # The engine's /imports/source/inspect only ever returns one of a
        # fixed set of stable error_code strings (see inspect_import_source()
        # in backend/beets_control_agent.py) -- BeetsClient._request() wraps
        # that string as this exception's message. Still, never interpolate
        # the exception text directly into a response: _request() falls back
        # to embedding up to 200 raw response-body characters for any
        # non-JSON error response it doesn't recognize (e.g. an unexpected
        # proxy/framework error page), which could carry stack-trace-shaped
        # text. Map only the known codes to a safe message; anything else
        # collapses to one generic string.
        _known_source_errors = {
            "invalid_path": "Import source is outside the allowed roots or does not exist.",
            "root_self_rejected": "Import source cannot be an entire trusted root.",
            "invalid_operation": "Import source inspection request was malformed.",
            "inspection_failed": "Could not inspect the import source.",
        }
        _error_text = next(
            (msg for code, msg in _known_source_errors.items() if code in str(exc)),
            "Import source rejected.",
        )
        return None, ({"ok": False, "error": _error_text}, 400)


def _reimport_queue_review(ctx: _ReimportContext, folder_path: str, suggestion: Optional[dict],
                           reason: str, *, allow_existing: bool = False,
                           evidence: Optional[Dict[str, Any]] = None,
                           existing_album_id: int = 0) -> bool:
    log = ctx.log
    if ctx.queue_review_on_uncertain or ctx.light_confirm:
        # Phase-2 spine: if a recovery carrier was created for this
        # staged folder at download time, the Review row keeps its
        # structured album identity instead of the `allow_existing`
        # boolean + free-text suggestion that Phase-1 proved lossy.
        carrier = None
        try:
            carrier = recovery_carrier.load_for_folder(folder_path)
        except Exception:
            carrier = None
        extra = {"existing_album_id": int(existing_album_id)} if existing_album_id else {}
        return _queue_folder_for_manual_review(
            folder_path, suggestion, reason, log,
            allow_existing=allow_existing, evidence=evidence,
            carrier=carrier, **extra)
    mode = "light-confirm" if ctx.light_confirm else "no-review"
    log.append(
        f"  Skipped Pending Review ({mode}): {reason} "
        "No library files were changed."
    )
    return False


def _reimport_repair_in_place(ctx: _ReimportContext, aldir: str, mb_albumid: str, aid: int, *,
                              partial: bool = False, manual_override: bool = False) -> None:
    log, cancel_event = ctx.log, ctx.cancel_event
    repair_desc = (
        "Manual MusicBrainz release override; syncing album metadata "
        "in-place even though track titles did not pass automatic preflight."
        if manual_override else
        "Existing album is a high-confidence partial match; repairing "
        "matched tags in-place without re-importing."
        if partial else
        "Existing album already matches the selected MusicBrainz "
        "release; repairing tags in-place without re-importing."
    )
    log.append(f"[1/3] {repair_desc}")
    expected_tracks = _mb_release_track_count(mb_albumid, log)
    if not expected_tracks:
        raise RuntimeError(
            "MusicBrainz release lookup failed during existing album repair; "
            "album mb_albumid was not changed."
        )
    log.append("[2/3] Matching tracks in existing album...")
    matched = _match_tracks_from_mb(
        mb_albumid,
        aid,
        log,
        zero_unmatched=(not partial and not manual_override),
    )
    if matched < 0:
        raise RuntimeError(
            "MusicBrainz release lookup failed during existing album repair; "
            "album mb_albumid was not changed."
        )
    min_ratio = 0.80 if partial else 0.60
    if partial:
        min_matched = max(
            1,
            min(expected_tracks, int((expected_tracks * min_ratio) + 0.999)),
        )
    else:
        min_matched = max(1, min(expected_tracks, int(expected_tracks * min_ratio)))
    if matched < min_matched:
        if manual_override:
            log.append(
                "  Manual override: only "
                f"{matched}/{expected_tracks} track(s) matched by title. "
                "Continuing with album-level MusicBrainz sync; unmatched "
                "track titles/numbers are left in place."
            )
        else:
            raise RuntimeError(
                f"Existing album repair did not match enough tracks: "
                f"{matched}/{expected_tracks}"
            )
    p_res = composite_workflows.plan_album_mb_track_repair({"album_id": aid, "mb_albumid": mb_albumid, "allow_establish_release_group": True})
    if not p_res.get("ok") or not p_res.get("operation_id"):
        raise RuntimeError(f"Engine plan_album_mb_track_repair failed for album {aid}")
    app_res = composite_workflows.apply_album_mb_track_repair(p_res["operation_id"], write_tags=True)
    if not app_res.get("ok"):
        raise RuntimeError(f"Engine apply_album_mb_track_repair failed for album {aid}")

    log.append("[3/3] Writing tags and moving existing album...")
    _strip_year_from_album_name(aid, log)
    up_res = composite_workflows.update_album_metadata(aid, {}, force_write_tags=True)
    if not up_res.get("ok"):
        raise RuntimeError(f"Engine update_album_metadata failed for album {aid}")
    rel_res = composite_workflows.relocate_album(aid, mode="rename")
    if not rel_res.get("ok"):
        raise RuntimeError(f"Engine relocate_album failed for album {aid}")
    _repair_album_mbid_sticking_once(
        aid,
        mb_albumid,
        log,
        write_tags=True,
        cancel_event=cancel_event,
    )
    _remove_pending_review_for_path(aldir, log)
    _invalidate_lib_cache()
    _trigger_plex_refresh(log)
    log.append(f"✓ Done — existing album_id {aid} repaired without re-import.")


def _reimport_current_existing_album(log: list, existing_album_id: int, mb_albumid: str, _guess_album: str) -> int:
    """The album to work on: the requested one, or its replacement if it is gone (0 = none)."""
    try:
        exists = composite_workflows.get_album(existing_album_id)
        if not exists:
            replacement_id = None
            if mb_albumid:
                mb_matches = composite_workflows.find_all_albums_by_mb_albumid(mb_albumid)
                if mb_matches:
                    replacement_id = int(mb_matches[0]["id"])
            if not replacement_id and _guess_album:
                q_albums = composite_workflows.find_albums_by_query(f"album:{_guess_album}")
                if q_albums:
                    replacement_id = int(q_albums[0]["id"])
            if replacement_id:
                old_existing = existing_album_id
                existing_album_id = replacement_id
                log.append(
                    f"  Existing album_id {old_existing} no longer exists; "
                    f"using current album_id {existing_album_id}"
                )
            else:
                log.append(
                    f"  Existing album_id {existing_album_id} no longer exists; "
                    "continuing as a new folder import"
                )
                existing_album_id = 0
    except Exception as ex:
        log.append(f"  Existing album lookup warning: {ex}")
    return existing_album_id


def _reimport_refuse_unresolved_release(ctx: _ReimportContext, aldir: str, mb_albumid: str,
                                        existing_album_id: int, wanted_tracks: List[Dict[str, Any]]) -> None:
    """No release matched the folder: queue for Review and fail the job."""
    _guess_artist, _guess_album = ctx.guess_artist, ctx.guess_album
    review_reason = (
        "No MusicBrainz release candidate matched this folder's "
        "tracklist. Verify the correct artist and release before retagging."
    )
    review_suggestion = {
        "artist": _guess_artist,
        "albumartist": _guess_artist,
        "album": _guess_album,
        "confidence": "low",
        "reason": review_reason,
    }
    if existing_album_id and wanted_tracks:
        # A refused missing-track fill: the row names the album the track
        # belongs to, so a person approving it in Review fills that album
        # (start_reimport_disk human_review) instead of importing a new one.
        review_suggestion["missing_track_review"] = True
    rejected_preflight = None
    rejected_mbid = _s(mb_albumid).strip().lower()
    if _MB_UUID_RE.match(rejected_mbid):
        review_suggestion["mb_albumid"] = rejected_mbid
        review_suggestion["mb_url"] = f"https://musicbrainz.org/release/{rejected_mbid}"
        review_suggestion["mb_valid"] = True
        try:
            rejected_preflight = _folder_release_preflight(
                aldir,
                rejected_mbid,
                existing_album_id=existing_album_id,
                log=None,
                wanted_tracks=wanted_tracks,
            )
        except Exception:
            rejected_preflight = None
        review_reason = _preflight_review_reason(
            rejected_preflight,
            review_reason,
        )
        review_suggestion["reason"] = review_reason
    review_evidence = _ai_match_evidence_packet(
        "missing_track" if wanted_tracks else "light_confirm",
        folder_path=aldir,
        suggestion=review_suggestion,
        folder_evidence=_build_folder_evidence(aldir),
        preflight=rejected_preflight,
        wanted_tracks=wanted_tracks,
        reason=review_reason,
    )
    # Stable code the acquisition layer reads (IMPORT_REFUSAL_REASONS).
    refusal_code = (_s(((rejected_preflight or {}).get("missing_track_proof") or {}).get("reason_code"))
                    or "release_unresolved")
    review_evidence["refusal_reason_code"] = refusal_code
    queued = _reimport_queue_review(
        ctx,
        aldir,
        review_suggestion,
        review_reason,
        allow_existing=bool(existing_album_id),
        evidence=review_evidence,
        existing_album_id=existing_album_id if wanted_tracks else 0,
    )
    raise RuntimeError(
        f"Could not resolve a MusicBrainz release ID for import [reason_code={refusal_code}]"
        + ("; queued for Review without changing library files." if queued else "")
    )


def _reimport_log_preflight(log: list, preflight: Dict[str, Any], existing_album_id: int) -> None:
    target_desc = (
        f"Existing album_id {existing_album_id}"
        if existing_album_id else "Library folder"
    )
    log.append(
        f"  [preflight] {target_desc}: "
        f"{preflight.get('matches', 0)}/{preflight.get('expected', 0)} "
        f"track(s) match selected MusicBrainz release"
        + (f" ({preflight.get('release_title')})" if preflight.get("release_title") else "")
    )
    if preflight.get("release_artist") or preflight.get("folder_artist"):
        log.append(
            "  [preflight] Artist check: "
            f"folder={preflight.get('folder_artist')!r}, "
            f"MusicBrainz={preflight.get('release_artist')!r}, "
            f"score={preflight.get('artist_score', 0):.0%}"
        )
    if preflight.get("acoustid_top_release"):
        status = "mismatch" if preflight.get("acoustid_mismatch") else "checked"
        log.append(
            f"  [preflight] AcoustID {status}: selected release "
            f"{preflight.get('acoustid_target_hits', 0)} hit(s), "
            f"top release {preflight.get('acoustid_top_release')} "
            f"{preflight.get('acoustid_top_hits', 0)} hit(s)"
        )
    for line in preflight.get("examples") or []:
        log.append(line)


def _reimport_stage_missing_fill(ctx: _ReimportContext, aldir: str, mb_albumid: str, existing_album_id: int,
                                 wanted_tracks: List[Dict[str, Any]],
                                 source_is_music_library: bool) -> Tuple[str, List[Dict[str, Any]], bool, bool]:
    """A staged fill: narrow to the still-missing tracks.
    Returns (aldir, wanted_tracks, source_is_music_library, staged_missing_import_ok)."""
    log, _guess_artist, _guess_album = ctx.log, ctx.guess_artist, ctx.guess_album
    staged_missing_import_ok = False
    scan = _source_audio_missing_track_scan(aldir, existing_album_id, mb_albumid, log)
    if scan.get("ok"):
        useful_files = [Path(p) for p in (scan.get("useful_files") or [])]
        duplicate_count = len(scan.get("duplicate_files") or [])
        unknown_count = len(scan.get("unknown_files") or [])
        log.append(
            "  [import] Staged missing-track scan: "
            f"{scan.get('missing_count', 0)} still-missing, "
            f"{len(useful_files)} importable, "
            f"{duplicate_count} already-present, "
            f"{unknown_count} unknown"
        )
        if useful_files:
            wanted_tracks = _normalise_wanted_tracks(
                scan.get("wanted_tracks") or wanted_tracks)
            log.append(
                "  [import] Targeting still-missing track(s): "
                + ", ".join(_wanted_track_label(t) for t in wanted_tracks[:5])
            )
            if unknown_count:
                log.append(
                    "  [import] Ignoring "
                    f"{unknown_count} downloaded file(s) that did not "
                    "safely match requested missing MusicBrainz tracks."
                )
            staged_dir = _stage_selected_audio_files(
                aldir,
                useful_files,
                scan.get("artist") or _guess_artist,
                scan.get("album") or _guess_album,
                log,
                target_tracks=_normalise_wanted_tracks(
                    scan.get("wanted_tracks") or wanted_tracks
                ),
            )
            if staged_dir != aldir:
                # F5/F6 auto path (QA F1): the recovery carrier was
                # bound to this pre-restage folder at acquisition.
                # The subset-narrowing restage creates a NEW staged
                # path, and the merge/Plex-leg carrier lookups below
                # are keyed on the reassigned aldir -- rebind the
                # carrier to the new path FIRST (same album-equality
                # gate the helper enforces) so the merge runs under
                # carrier ownership/audit instead of degrading to a
                # carrier-less merge that leaves the carrier orphaned
                # at STAGED.
                _recovery_rebind_restaged(aldir, staged_dir, existing_album_id, log)
                aldir = staged_dir
                source_is_music_library = False
            staged_missing_import_ok = True
            log.append(
                "[import] Staged source matches still-missing "
                "MusicBrainz track(s); continuing import."
            )
    return aldir, wanted_tracks, source_is_music_library, staged_missing_import_ok


def _reimport_preflight_failed(ctx: _ReimportContext, aldir: str, mb_albumid: str, existing_album_id: int,
                               wanted_tracks: List[Dict[str, Any]], preflight: Dict[str, Any]) -> bool:
    """A failed preflight: a manual override proceeds, anything else goes to Review
    and fails the job. True when the override's in-place repair finished the job."""
    log, _guess_artist, _guess_album = ctx.log, ctx.guess_artist, ctx.guess_album
    if ctx.manual_mbid_override:
        log.append(
            "  Manual MusicBrainz release override accepted. "
            "Automatic tracklist preflight failed, but the user-provided "
            "release ID will be used."
        )
        # An approved missing-track fill imports the folder's track; repairing
        # the album in place would ignore the file and strand it.
        if existing_album_id and not ctx.review_confirmed_fill:
            _reimport_repair_in_place(
                ctx, aldir, mb_albumid,
                existing_album_id,
                manual_override=True,
            )
            return True
        log.append(
            "  Continuing import for this library folder with the "
            "provided release ID."
        )
        return False
    reason = (
        "Selected MusicBrainz release did not match this existing "
        f"library folder ({preflight.get('matches', 0)}/"
        f"{preflight.get('expected', 0)} track(s) matched"
        + (
            f", artist {preflight.get('release_artist')!r} did not match "
            f"folder artist {preflight.get('folder_artist')!r}"
            if not preflight.get("artist_ok", True) else ""
        )
        + ("; AcoustID fingerprints point to a different release"
           if preflight.get("acoustid_mismatch") else "")
        + "). "
        "Verify the release before retagging."
    )
    _reimport_queue_review(ctx,
        aldir,
        {
            "mb_albumid": mb_albumid,
            "mb_url": f"https://musicbrainz.org/release/{mb_albumid}",
            "mb_valid": True,
            "confidence": "low",
            "albumartist": _guess_artist,
            "album": _guess_album,
            "reason": reason,
        },
        reason,
        allow_existing=bool(existing_album_id),
        evidence=_ai_match_evidence_packet(
            "missing_track" if wanted_tracks else "light_confirm",
            folder_path=aldir,
            suggestion={
                "mb_albumid": mb_albumid,
                "mb_url": f"https://musicbrainz.org/release/{mb_albumid}",
                "mb_valid": True,
                "confidence": "low",
                "albumartist": _guess_artist,
                "album": _guess_album,
                "reason": reason,
            },
            folder_evidence=_build_folder_evidence(aldir),
            preflight=preflight,
            wanted_tracks=wanted_tracks,
            reason=reason,
        ),
    )
    raise RuntimeError(
        "Selected MusicBrainz release does not match this library folder; "
        "queued for Review without changing DB rows."
    )


def _reimport_queue_unimported_files(ctx: _ReimportContext, aldir: str, existing_album_id: int,
                                     comp: Dict[str, Any]) -> None:
    log = ctx.log
    # After repair, check for audio files in the folder that
    # are still not in Beets.  These won't be imported by the
    # repair path (mbsync/write/move only touches existing DB
    # items), so they'd cause the album to re-appear in Import
    # All on every run.  Route them to Import Review instead.
    try:
        _audio_exts = {
            '.flac', '.mp3', '.m4a', '.aac', '.ogg', '.opus',
            '.wav', '.aiff', '.wv', '.ape', '.dsf', '.dsd',
        }
        _disk_audio = [
            f for f in Path(aldir).iterdir()
            if f.is_file() and f.suffix.lower() in _audio_exts
        ]
        if _disk_audio:
            _db_abs: set = set()
            try:
                _existing_items = composite_workflows.find_all_items_by_album_id(existing_album_id)
                for _it in _existing_items:
                    _p = _s(_it.get("path"))
                    _abs = (
                        str(MUSIC_ROOT / _p.lstrip("/"))
                        if _p and not _p.startswith("/")
                        else _p
                    )
                    _db_abs.add(_abs)
            except Exception:
                pass
            _unimported_files = [
                f for f in _disk_audio if str(f) not in _db_abs
            ]
            if _unimported_files:
                _reason = (
                    f"Album repair complete "
                    f"({comp.get('in_library', 0)} Beets track(s)), "
                    f"but {len(_unimported_files)} audio file(s) on "
                    f"disk are not in Beets"
                    + (
                        f" ({', '.join(f.name for f in _unimported_files[:3])}"
                        + ("..." if len(_unimported_files) > 3 else "")
                        + ")"
                    )
                    + ". Review in Album Track Cleanup."
                )
                log.append(f"  [import] {_reason}")
                _reimport_queue_review(ctx,
                    aldir, None, _reason, allow_existing=True,
                )
    except Exception as _scan_ex:
        log.append(
            f"  [import] Post-repair scan warning: {_scan_ex}"
        )


def _reimport_repair_if_complete(ctx: _ReimportContext, aldir: str, mb_albumid: str, existing_album_id: int,
                                 preflight: Dict[str, Any]) -> bool:
    """True when the existing album was already complete and was repaired in place.
    A failure in here is a warning: the job continues to the source scan/import."""
    log = ctx.log
    try:
        comp = _album_mb_completeness(existing_album_id, mb_albumid, log)
        complete_existing = (
            int(comp.get("missing_count") or 0) == 0
            and int(comp.get("in_library") or 0) >= int(preflight.get("expected") or 0)
        )
        if complete_existing:
            _reimport_repair_in_place(ctx, aldir, mb_albumid, existing_album_id)
            _reimport_queue_unimported_files(ctx, aldir, existing_album_id, comp)
            return True
        log.append(
            "  [import] Folder tracklist matches the selected release, "
            f"but existing album_id {existing_album_id} is incomplete "
            f"({comp.get('in_library', 0)}/{comp.get('expected_count', 0)} present). "
            "Continuing source scan/import to complete it."
        )
    except Exception as ex:
        log.append(
            "  [import] Existing album completeness check warning: "
            f"{ex}; continuing source scan/import."
        )
    return False


def _reimport_fill_gap_without_source(ctx: _ReimportContext, aldir: str, mb_albumid: str, existing_album_id: int,
                                      wanted_tracks: List[Dict[str, Any]], preflight: Dict[str, Any],
                                      scan: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The album is missing tracks and no source file fits. Always ends the job; returns its result."""
    log, _guess_artist, _guess_album = ctx.log, ctx.guess_artist, ctx.guess_album
    duplicate_count = len(scan.get("duplicate_files") or [])
    unknown_count = len(scan.get("unknown_files") or [])
    preflight_matches = int(preflight.get("matches") or 0)
    preflight_expected = int(preflight.get("expected") or 0)
    high_confidence_partial = (
        preflight_expected > 0
        and preflight_matches < preflight_expected
        and (preflight_matches / max(1, preflight_expected)) >= 0.80
    )
    if high_confidence_partial:
        log.append(
            "[import] Existing album is missing "
            f"{int(scan.get('missing_count') or 0)} MusicBrainz "
            "track(s), but no safe source file was found for the "
            "gap. Repairing the confidently matched existing "
            "tracks instead."
        )
        if unknown_count:
            log.append(
                "  [import] Warning: "
                f"{unknown_count} file(s) did not map cleanly; "
                "leaving them in place for later review."
        )
        _reimport_repair_in_place(ctx, aldir, mb_albumid, existing_album_id, partial=True)
        _partial_missing = int(scan.get("missing_count") or 0)
        _partial_in_library = int(scan.get("in_library") or 0)
        _partial_expected = int(
            scan.get("expected_count") or preflight_expected or 0
        )
        _partial_reason = (
            f"Repaired {_partial_in_library}/"
            f"{_partial_expected} track(s) in place. "
            f"{_partial_missing} track(s) still missing — "
            "no source files found. Download missing tracks to complete."
        )
        _reimport_queue_review(ctx, aldir, None, _partial_reason, allow_existing=True)
        _invalidate_lib_cache()
        return None
    if unknown_count:
        reason_unknown = (
            "Existing album is missing tracks, but this folder "
            "contains audio that does not safely match the "
            "missing MusicBrainz tracks."
        )
        unknown_suggestion = {
            "mb_albumid": mb_albumid,
            "mb_url": f"https://musicbrainz.org/release/{mb_albumid}",
            "mb_valid": True,
            "confidence": "low",
            "albumartist": _guess_artist,
            "album": _guess_album,
            "reason": reason_unknown,
        }
        _reimport_queue_review(ctx,
            aldir,
            unknown_suggestion,
            reason_unknown,
            allow_existing=True,
            evidence=_ai_match_evidence_packet(
                "missing_track",
                folder_path=aldir,
                suggestion=unknown_suggestion,
                folder_evidence=_build_folder_evidence(aldir),
                preflight=preflight,
                wanted_tracks=scan.get("wanted_tracks") or wanted_tracks,
                reason=reason_unknown,
            ),
        )
    log.append(
        "[import] No source files matched the still-missing "
        "MusicBrainz tracks. Existing album was left unchanged "
        "and still needs completion from another source."
    )
    _invalidate_lib_cache()
    return {
        "status": "no_useful_missing_tracks",
        "existing_album_id": existing_album_id,
        "mb_albumid": mb_albumid,
        "missing_count": int(scan.get("missing_count") or 0),
        "duplicate_count": duplicate_count,
        "unknown_count": unknown_count,
        "message": (
            "Source contained no files that safely match the "
            "missing MusicBrainz tracks."
        ),
    }


def _reimport_scan_library_album(ctx: _ReimportContext, aldir: str, mb_albumid: str, existing_album_id: int,
                                 wanted_tracks: List[Dict[str, Any]], preflight: Dict[str, Any],
                                 source_is_music_library: bool) -> Tuple[bool, Optional[Dict[str, Any]], str,
                                                                         List[Dict[str, Any]], bool]:
    """An existing album's own library folder: only still-missing files may be imported.
    Returns (job finished, its result, aldir, wanted_tracks, source_is_music_library)."""
    log, _guess_artist, _guess_album = ctx.log, ctx.guess_artist, ctx.guess_album
    scan = _source_audio_missing_track_scan(aldir, existing_album_id, mb_albumid, log)
    if scan.get("ok"):
        useful_files = [Path(p) for p in (scan.get("useful_files") or [])]
        duplicate_count = len(scan.get("duplicate_files") or [])
        unknown_count = len(scan.get("unknown_files") or [])
        log.append(
            "  [import] Existing album source scan: "
            f"{scan.get('missing_count', 0)} still-missing, "
            f"{len(useful_files)} importable, "
            f"{duplicate_count} already-present, "
            f"{unknown_count} unknown"
        )
        if useful_files:
            wanted_tracks = _normalise_wanted_tracks(
                scan.get("wanted_tracks") or wanted_tracks)
            log.append(
                "  [import] Targeting still-missing track(s): "
                + ", ".join(_wanted_track_label(t) for t in wanted_tracks[:5])
            )
            staged_dir = _stage_selected_audio_files(
                aldir,
                useful_files,
                scan.get("artist") or _guess_artist,
                scan.get("album") or _guess_album,
                log,
                force_stage=True,
                target_tracks=_normalise_wanted_tracks(
                    scan.get("wanted_tracks") or wanted_tracks
                ),
            )
            if staged_dir != aldir:
                log.append(
                    "[import] Existing album detected; importing only "
                    f"{len(useful_files)} file(s) that match still-missing "
                    "MusicBrainz tracks."
                )
                aldir = staged_dir
                source_is_music_library = False
            else:
                raise RuntimeError(
                    "Could not stage the still-missing track subset; "
                    "refusing to re-import the existing library folder."
                )
        elif int(scan.get("missing_count") or 0) > 0:
            return True, _reimport_fill_gap_without_source(
                ctx, aldir, mb_albumid, existing_album_id, wanted_tracks, preflight, scan
            ), aldir, wanted_tracks, source_is_music_library
    else:
        raise RuntimeError(
            "Could not safely scan this existing album for missing tracks; "
            "refusing full library folder re-import."
        )
    return False, None, aldir, wanted_tracks, source_is_music_library


def _reimport_log_template_tokens(log: list, aldir: str) -> None:
    # ── Step 0a: Template-token file names (report only) ──────────────────
    # Files like "Artist - Album - %02i{$track} - Title.flac" are left over
    # from a previous failed rename. This step used to rename them in place
    # with a raw filesystem move; since S1 (LT-13) raw moves are refused
    # inside the music library and no engine family renames files ahead of
    # an import, so the rename is NOT performed. beet import matches by
    # tags/fingerprint, not by file name, and the import's own move/rename
    # gives the files their final template names.
    try:
        token_files = [
            f.name for f in sorted(Path(aldir).iterdir())
            if f.is_file() and f.suffix.lower() in AUDIO_EXT
            and _UNRESOLVED_TEMPLATE_TOKEN_RE.search(f.stem)
        ]
    except Exception as ex:
        token_files = []
        log.append(f"  Template-token scan warning: {ex}")
    if token_files:
        log.append(
            f"  Pre-rename skipped (not_supported): {len(token_files)} file(s) carry unresolved "
            "template tokens; raw renames are disabled for library safety -- beet import will "
            "rename them to the configured template.")


def _reimport_prepare_existing_rows(log: list, existing_album_id: int, mb_albumid: str,
                                    wanted_tracks: List[Dict[str, Any]]) -> None:
    # ── Step 0b: Existing DB rows for this folder ─────────────────────────
    # Existing albums are preserved until after the selected MB release has
    # passed preflight; deleting the current rows first can lose a valid
    # library album when the MBID is wrong.
    if existing_album_id:
        log.append(
            f"  Existing album repair: preserving current DB rows for album_id {existing_album_id}"
        )
        if wanted_tracks:
            _prune_stale_wanted_rows_before_import(
                existing_album_id, mb_albumid, wanted_tracks, log)
    else:
        # S1: the former "clear every orphan row in this folder" block
        # never worked (resolve_folder_to_albums returns a list of album
        # ids, so it always raised and logged a warning) and its comment
        # wrongly claimed it quarantined files. It is not performed;
        # rows are only ever removed through an approved rows-only
        # transaction.
        log.append("  Orphan DB-row pre-cleanup for unowned folders: not performed (not_supported)")


def _reimport_keep_for_review(ctx: _ReimportContext, aldir: str, mb_albumid: str, reason: str,
                              kept_ids: List[int], *, failure_code: str = "") -> None:
    log = ctx.log
    # Never removes the rows Beets just imported: a removal goes
    # through the transaction preview/approve flow, not this job.
    ids = ", ".join(str(i) for i in kept_ids)
    reason = f"{reason} Album_id {ids} was left in the library for review."
    # #442/#446: stamp the terminal import-failure code onto the Review row so
    # the queue store keeps it until the user explicitly dismisses it, instead
    # of silently pruning it once the staged folder is deleted / leaves no audio
    # / the kept album looks healthy.
    evidence = {"import_failure_code": _s(failure_code)} if _s(failure_code) else None
    if not _queue_folder_for_manual_review(
            aldir, {"mb_albumid": mb_albumid, "mb_valid": True, "confidence": "low",
                    "kept_album_ids": kept_ids, "reason": reason},
            reason, log, allow_existing=True, evidence=evidence):
        log.append(f"  No Review entry was written; album_id {ids} was left in the library.")
    raise RuntimeError(reason)


def _reimport_refuse_failed_import(ctx: _ReimportContext, atomic_res: Dict[str, Any], aldir: str, mb_albumid: str,
                                   existing_album_id: int) -> None:
    """The confirmed import did not succeed: queue for Review where that applies, and fail the job."""
    _guess_artist, _guess_album = ctx.guess_artist, ctx.guess_album
    if atomic_res.get("code") == "not_imported":
        review_reason = ("Beets could not confidently match this source to the selected "
                         "MusicBrainz release.")
        if atomic_res.get("skip_reason") == "canonical_artist_unresolved":
            # ADR 0008: held before anything was placed; skip_detail is the resolver's reason code.
            review_reason = ("The album's artist folder could not be verified from its MusicBrainz "
                             f"artist ID ({_s(atomic_res.get('skip_detail')) or 'unresolved'}).")
        _reimport_queue_review(ctx,
            aldir,
            {
                "mb_albumid": mb_albumid,
                "mb_url": f"https://musicbrainz.org/release/{mb_albumid}",
                "mb_valid": True,
                "confidence": "low",
                "albumartist": _guess_artist,
                "album": _guess_album,
                "reason": review_reason,
            },
            review_reason,
            allow_existing=bool(existing_album_id),
        )
        # #428: a stable code (IMPORT_REFUSAL_REASONS) so the acquisition
        # loop stops when the skip is not about this copy.
        code = BEETS_SKIP_REASON_CODES.get(_s(atomic_res.get("skip_reason")), "")
        if code:
            review_reason = f"{review_reason[:-1]} [reason_code={code}]."
        raise RuntimeError(f"{review_reason} Queued for Review without changing library files.")
    # A verification failure after Beets imported (release_group_mismatch,
    # import_ambiguous, import_verify_failed, membership_changed) keeps the
    # album rows and sends the folder to review. #455 item 4: a MOVE-mode import
    # has already emptied `aldir`, so the Review row must be stamped terminal or
    # it is auto-pruned (empty folder == "resolved") and the unconfirmed library
    # album is orphaned. #455 (QA finding D): a truthy-but-NON-terminal engine
    # code can co-occur with kept album_ids (the engine returns ``resource_busy``
    # with ``album_ids`` set), and `code or default` would keep that non-terminal
    # code. Coerce any kept-album verify failure to a terminal code.
    if atomic_res.get("album_ids"):
        failure_code = _terminal_failure_code_for_kept_album(atomic_res.get("code"))
        _reimport_keep_for_review(ctx, aldir, mb_albumid,
                                  atomic_res.get("error") or "Beets import failed verification.",
                                  atomic_res["album_ids"],
                                  failure_code=failure_code)
    raise RuntimeError(atomic_res.get("error") or "Beets import failed.")


def _reimport_merge_into_existing(ctx: _ReimportContext, aid: int, aldir: str, mb_albumid: str, planned_rg: str,
                                  existing_album_id: int, wanted_tracks: List[Dict[str, Any]],
                                  requested_tracks: List[Dict[str, Any]],
                                  replace_existing: bool) -> Tuple[int, List[Dict[str, Any]]]:
    """Gate and merge the imported album onto the existing one, then read it back.
    Returns (the album id the job now owns, requested tracks still undelivered)."""
    log, _guess_artist = ctx.log, ctx.guess_artist
    undelivered_tracks: List[Dict[str, Any]] = []
    # Missing-track fill: Beets kept the new files as their own album
    # (duplicate_action keep); merge them onto the existing album.
    if wanted_tracks:
        fp_validation = _validate_wanted_album_items_with_acoustid(
            aid, mb_albumid, wanted_tracks, log, expected_artist=_guess_artist,
            slot_authorized=_recovery_slot_authorized(aldir),
            **({"human_confirmed": True} if ctx.review_confirmed_fill else {}))
        if not fp_validation.get("ok"):
            # #442/#446 (PR #778 QA): deliberately left UNSTAMPED. An AcoustID
            # fill refusal is recoverable (re-fetch / re-fingerprint), not a
            # terminal import failure, so the Review row stays auto-prunable
            # once the folder resolves rather than requiring an explicit dismiss.
            _reimport_keep_for_review(
                ctx, aldir, mb_albumid,
                fp_validation.get("reason") or "AcoustID did not verify the downloaded "
                "file(s) for the requested missing MusicBrainz track(s).", [aid])
    imported_aid = aid

    def _merge_failed(detail: str) -> None:
        # Fail closed: the imported album row stays as it is, never
        # removed here; cleanup goes through the controlled workflow.
        log.append(f"  [merge] FAILED: imported album_id {imported_aid} remains a separate album "
                   f"row next to existing album_id {existing_album_id}; clean it up through "
                   "Review / Transactions.")
        # The fixed message comes first: the acquisition layer reads the
        # code only from it, never from the detail (engine/peer text).
        _reimport_keep_for_review(ctx, aldir, mb_albumid,
                                  f"{EXISTING_ALBUM_MERGE_FAILED_MESSAGE}: existing album_id "
                                  f"{existing_album_id}, {detail}.", [imported_aid],
                                  failure_code=EXISTING_ALBUM_MERGE_FAILED)

    # A missing-track fill must end with the delivered tracks on the
    # existing album; a format replacement stays a separate row
    # until its Preview is approved, so only fills are read back.
    verify_fill = bool(wanted_tracks) and not replace_existing
    fill_item_ids: List[int] = []
    if verify_fill:
        try:
            imported_rows = composite_workflows.find_all_items_by_album_id(int(aid))
        except Exception as ex:
            _merge_failed(f"could not read the imported items ({ex})")
        fill_item_ids = [int(r["id"]) for r in imported_rows
                         if any(_wanted_track_matches(r, t) for t in wanted_tracks)]
        # A row in a requested slot that is not the requested recording is
        # a conflict, not an extra track: refuse before merging it (#447
        # QA N1). No requested track at all means nothing to merge (N2).
        conflicts = [int(r["id"]) for r in imported_rows
                     if int(r["id"]) not in fill_item_ids
                     and (int(r.get("disc") or 1), int(r.get("track") or 0)) in {
                         (int(t.get("disc") or 1), int(t.get("track") or 0))
                         for t in wanted_tracks if int(t.get("track") or 0)}]
        if conflicts or not fill_item_ids:
            _merge_failed("the imported file(s) are not the requested recording(s)"
                          + (f" (item_id(s) {', '.join(map(str, conflicts))} sit in a requested "
                             "slot with another recording)" if conflicts else ""))
    try:
        aid = _merge_imported_album_into_existing(
            aid, existing_album_id, aldir, log, mb_albumid=mb_albumid,
            replace_existing_item_ids=ctx.replace_existing_item_ids)
    except _ExistingAlbumMergeFailed as ex:
        _merge_failed(str(ex))
    if verify_fill:
        try:
            existing_rows = composite_workflows.find_all_items_by_album_id(int(existing_album_id))
        except Exception as ex:
            _merge_failed(f"could not read back existing album_id {existing_album_id} ({ex})")
        on_existing = {int(r.get("id") or 0) for r in existing_rows}
        unmerged = [i for i in fill_item_ids if i not in on_existing]
        if aid != existing_album_id or not fill_item_ids or unmerged:
            _merge_failed("the requested track(s) are not on the existing album"
                          + (f" (item_id(s) {', '.join(map(str, unmerged))})" if unmerged else ""))
        log.append(f"  [merge] Verified {len(fill_item_ids)} requested track(s) on existing "
                   f"album_id {existing_album_id}.")
        # The read-back covers what the source delivered. Originally
        # requested tracks still absent from the album are reported,
        # not failed (QA N1); the source scan narrows wanted_tracks.
        undelivered_tracks = [t for t in requested_tracks
                              if not any(_wanted_track_matches(r, t) for r in existing_rows)]
        if undelivered_tracks:
            log.append(f"  [merge] The source did not deliver {len(undelivered_tracks)} requested "
                       f"track(s), still missing from album_id {existing_album_id}: "
                       + ", ".join(_wanted_track_label(t) for t in undelivered_tracks[:8]))
    merged = composite_workflows.get_album(aid) or {}
    if (_s(merged.get("mb_albumid")).strip().lower() != mb_albumid
            or _s(merged.get("mb_releasegroupid")).strip().lower() != planned_rg):
        # #442/#446 (PR #778 QA): a post-merge release/RG mismatch is a terminal
        # import failure -- stamp ``release_group_mismatch`` (already in the
        # terminal immune set) so the Review row survives folder-gone / no-audio
        # / cleanup-stale pruning until the user dismisses it, instead of being
        # silently auto-prunable.
        _reimport_keep_for_review(ctx, aldir, mb_albumid,
                                  f"Album_id {aid} does not carry the selected release and "
                                  "Release Group after the merge.", [aid],
                                  failure_code="release_group_mismatch")
    return aid, undelivered_tracks


def _reimport_pin_albumartist(ctx: _ReimportContext, aid: int) -> None:
    log, forced_albumartist = ctx.log, ctx.forced_albumartist
    cur = composite_workflows.get_album(aid) or {}
    if _s(cur.get("albumartist")) != forced_albumartist:
        up_aa = composite_workflows.update_album_metadata(
            aid, {"albumartist": forced_albumartist}, force_write_tags=True)
        if not up_aa.get("ok"):
            raise RuntimeError(f"Engine update albumartist failed for album {aid}")
        rel_res = composite_workflows.relocate_album(aid, mode="rename")
        if not rel_res.get("ok"):
            raise RuntimeError(f"Engine relocate_album failed for album {aid}")
        log.append(f"  [albumartist] Set to the requested '{forced_albumartist}'.")


def _reimport_embed_art(log: list, album_ids: List[int]) -> None:
    # ── Fetch and embed album art ─────────────────────────────────────────
    # Wave 25 round (independent review): BeetsClient had no
    # repair_album_artwork method at all -- every call here raised
    # AttributeError, silently swallowed by this try/except, so
    # artwork was never actually fetched for any import. Best-effort
    # by design (matches the pre-Wave-25 local `beet fetchart`/`beet
    # embedart` behavior this replaces): missing cover art must not
    # fail an otherwise-successful import, but the failure is now a
    # real, checked result rather than a guaranteed no-op.
    for _art_aid in album_ids:
        try:
            _art_res = composite_workflows.fetch_and_embed_album_art(int(_art_aid))
            if not _art_res.get("ok"):
                log.append(f"  [artwork] Warning: {_art_res.get('error')}")
        except Exception as _ae:
            log.append(f"  [artwork] Warning: {_ae}")


def _reimport_plex_sync_leg(log: list, aldir: str) -> None:
    # F9: the Plex-sync tail of a missing-track recovery. The merge above
    # drove the carrier to imported+IMPORTED; trigger its best-effort Plex
    # refresh and advance to PLEX_SYNCED. A carrier-less reimport is a no-op
    # and still takes the generic (workflow-gated) refresh below. The carrier
    # lookup is best-effort: an unavailable/unwritable carrier store must
    # never fail a completed import (as the merge lookup already tolerates).
    try:
        _recovery_leg_carrier = recovery_carrier.load_for_folder(aldir)
    except Exception as _rc_ex:
        _recovery_leg_carrier = None
        log.append(f"  [recovery] Plex-leg carrier lookup skipped ({type(_rc_ex).__name__}).")
    _recovery_plex_sync_leg(_recovery_leg_carrier, log)


# Service behind POST /api/albums/reimport-disk (ARCH-001): request-free,
# returns (json_body, http_status); the route and in-process callers share it.
def start_reimport_disk(payload_in: Dict[str, Any], *, human_review: bool = False,
                        review_confirmed_fill: bool = False) -> Tuple[Any, int]:
    """Tag & import audio files that are already in the music folder but not in the beets DB.
    Body: {aldir, mb_albumid}
    Uses a temp config with copy/move disabled + zero threshold so beets matches in-place.

    ARCH-003 Wave 33 bugfix: every plan_album_mb_track_repair() call in this
    function passes allow_establish_release_group=True. Without it, this
    function is a real, confirmed-live case of album_mb_track_repair_v1's
    repair_rg_not_established guard: a fresh reimport genuinely can be the
    FIRST time this specific album row's mb_releasegroupid gets set (a
    brand-new album, or an existing album row that predates this project's
    RG tracking), and the engine's default (correct for a plain repair
    caller) refuses to silently establish that identity as a side effect.
    Before this fix, that refusal was surfaced here as a raised
    RuntimeError, silently failing the entire reimport rather than
    completing it -- this function's whole premise is that mb_albumid was
    already independently confirmed (a real beets import against a chosen
    MB release, or explicit user/caller selection), so establishing the
    corresponding Release Group here is the correct, evidence-backed
    behavior, not a silent side effect. A real identity CONFLICT
    (repair_identity_mismatch -- the album already has a DIFFERENT
    established Release Group) is never bypassed by this flag and still
    fails the reimport exactly as before.
    """
    payload    = payload_in
    aldir      = payload.get("aldir", "").strip()
    mb_albumid = _s(payload.get("mb_albumid")).strip()
    if not mb_albumid:
        # #264 / #260 QA-2: a Release Group alone is accepted; the resolver
        # then picks a Release inside that group only (fail closed).
        rgid = _extract_mb_uuid(_s(payload.get("mb_releasegroupid")).strip())
        if rgid:
            mb_albumid = f"https://musicbrainz.org/release-group/{rgid}"
    manual_mbid_override = bool(
        payload.get("manual_mbid_override")
        or payload.get("force_mbid")
        or payload.get("force_release")
        or payload.get("manual_mbid")
    )
    # Optional: override the albumartist that will be pinned after mbsync.
    # Useful when files are in a mis-named artist folder and need to land under a different artist.
    forced_albumartist = _artist_folder_name_without_mbid(payload.get("albumartist") or "").strip()
    try:
        existing_album_id = int(payload.get("existing_album_id") or payload.get("album_id") or 0)
    except Exception:
        existing_album_id = 0
    wanted_tracks = _normalise_wanted_tracks(
        payload.get("wanted_tracks") or payload.get("missing_tracks") or [])
    replace_existing_item_ids = _import_positive_item_ids(payload.get("replace_existing_item_ids"))
    replace_existing = bool(payload.get("replace_existing") or replace_existing_item_ids)
    queue_review_on_uncertain = payload.get("queue_review", True) is not False
    light_confirm = bool(payload.get("light_confirm"))
    strict_edition_guard = bool(
        payload.get("strict_edition_guard") or payload.get("library_import_all")
    )
    skip_import_lock = bool(payload.get("skip_import_lock"))
    if not aldir:
        return {"ok": False, "error": "aldir required"}, 400
    if not mb_albumid:
        return {"ok": False, "error": "mb_albumid required"}, 400
    import_source_evidence, source_refusal = _reimport_inspect_source(aldir)
    if source_refusal:
        return source_refusal
    if not import_source_evidence.get("ok"):
        return {"ok": False, "error": "Import source rejected."}, 400
    # Only the engine's own canonical path is ever used from here on --
    # the raw client-supplied aldir is never reused after this point.
    aldir = str(import_source_evidence["path"])
    # The Review page imports a row with an existing album here: an
    # informational quality-upgrade row is refused like every import path.
    if _pending_review_is_quality_upgrade(aldir):
        return dict(QUALITY_UPGRADE_INFORMATIONAL), 409
    if not existing_album_id:
        try:
            existing_ids = _library_album_ids_for_folder(aldir)
            if len(existing_ids) == 1:
                existing_album_id = int(existing_ids[0])
        except Exception:
            existing_album_id = 0
    # A person approving a missing-track Review row (``human_review``, the
    # HTTP route only): the stored row names the album the track belongs to.
    if human_review and not review_confirmed_fill:
        review_album_id = _pending_review_missing_track_album_id(aldir)
        if review_album_id and existing_album_id in (0, review_album_id):
            existing_album_id = review_album_id
            review_confirmed_fill = True
    review_source = aldir  # the Review row's folder; a fill restages a copy

    def _do(log, cancel_event=None):
        nonlocal aldir, mb_albumid, existing_album_id, wanted_tracks
        requested_tracks = list(wanted_tracks)  # before the source scan narrows it

        # Accept a release UUID, release URL, release-group UUID/URL, or a blank
        # value that can be resolved from the folder/artist context.  The rest
        # of this job expects a concrete MusicBrainz release ID.
        _guess_artist = forced_albumartist or _artist_folder_name_without_mbid(Path(aldir).parent.name)
        _guess_album = _restore_time_colon_title(
            re.sub(r'\s*[\(\[]\d{4}[\)\]]\s*$', '', Path(aldir).name).strip()
        )
        source_is_music_library = str(aldir).rstrip("/").startswith(str(MUSIC_ROOT).rstrip("/") + "/")
        ctx = _ReimportContext(
            log=log, cancel_event=cancel_event, guess_artist=_guess_artist, guess_album=_guess_album,
            queue_review_on_uncertain=queue_review_on_uncertain, light_confirm=light_confirm,
            manual_mbid_override=manual_mbid_override, replace_existing_item_ids=replace_existing_item_ids,
            forced_albumartist=forced_albumartist, review_confirmed_fill=review_confirmed_fill)
        # SEC-002 Wave 8 final mutation binding: torrent-staged sources are no
        # longer preserved here as a separate up-front step. reimport_source_atomic()
        # (called at the actual import mutation below) detects a torrent-staged
        # source itself and performs the protective copy internally, immediately
        # before the same Beets import it protects -- preserving here AND letting
        # the atomic endpoint preserve again would silently double-copy. aldir
        # stays the original canonical torrent source throughout preflight; only
        # the final mutation call operates on the engine's own preserved copy.
        if existing_album_id:
            requested_album_id = existing_album_id
            existing_album_id = _reimport_current_existing_album(log, existing_album_id, mb_albumid, _guess_album)
            if ctx.review_confirmed_fill and existing_album_id != requested_album_id:
                # The approval was for the row's album only (fail closed).
                log.append("  [import] The approved album changed; the Review approval does not carry over.")
                ctx = _dc_replace(ctx, review_confirmed_fill=False)
        _resolved_mbid = _resolve_album_release_for_import(
            mb_albumid,
            _guess_artist,
            _guess_album,
            "",
            0,
            log,
            source_folder=aldir,
            existing_album_id=existing_album_id,
            allow_provided_release_override=manual_mbid_override,
            allow_oversized_partial=not strict_edition_guard,
            wanted_tracks=wanted_tracks,
        )
        if not _resolved_mbid:
            _reimport_refuse_unresolved_release(ctx, aldir, mb_albumid, existing_album_id, wanted_tracks)
        if _resolved_mbid != mb_albumid:
            log.append(f"  Using MusicBrainz release ID: {_resolved_mbid}")
            mb_albumid = _resolved_mbid
        if ctx.review_confirmed_fill and existing_album_id and not wanted_tracks:
            # The Review row stores no track list: the album's missing tracks
            # are the targets, and the source scan narrows them to the file.
            try:
                comp = _album_mb_completeness(existing_album_id, mb_albumid, log)
            except Exception as ex:
                log.append(f"  [import] Album completeness check failed: {type(ex).__name__}")
                comp = {}
            wanted_tracks = _normalise_wanted_tracks(comp.get("missing") or [])
            if not wanted_tracks:
                # No target means no AcoustID gate: never merge unchecked.
                raise RuntimeError(
                    f"Nothing is missing from album {existing_album_id} to fill (or MusicBrainz could "
                    "not be reached); nothing was imported and the file stays in Review.")
            requested_tracks = list(wanted_tracks)
            log.append(f"  [import] Approved missing-track Review row: filling album_id {existing_album_id} "
                       f"({len(wanted_tracks)} missing track(s) targeted).")

        if existing_album_id or source_is_music_library:
            # #574: the same wanted_tracks evidence Import All discovery used.
            preflight = _folder_release_preflight(
                aldir, mb_albumid, existing_album_id=existing_album_id, log=log,
                wanted_tracks=wanted_tracks)
            _reimport_log_preflight(log, preflight, existing_album_id)
            staged_missing_import_ok = False
            if replace_existing and existing_album_id and wanted_tracks and not source_is_music_library:
                log.append(
                    "  [import] Replacement mode: importing verified staged file "
                    "instead of treating the requested track as already present."
                )
            if existing_album_id and wanted_tracks and not source_is_music_library and not replace_existing:
                aldir, wanted_tracks, source_is_music_library, staged_missing_import_ok = _reimport_stage_missing_fill(
                    ctx, aldir, mb_albumid, existing_album_id, wanted_tracks, source_is_music_library)
            # Fingerprints naming another release send a passing tracklist to
            # Review too (never set for fills or recoveries).
            if (not preflight.get("ok") or preflight.get("acoustid_mismatch")) \
                    and not staged_missing_import_ok:
                if _reimport_preflight_failed(ctx, aldir, mb_albumid, existing_album_id, wanted_tracks, preflight):
                    return
            if existing_album_id and not replace_existing and int(preflight.get("matches") or 0) >= int(preflight.get("expected") or 0):
                if _reimport_repair_if_complete(ctx, aldir, mb_albumid, existing_album_id, preflight):
                    return
            if existing_album_id and source_is_music_library:
                finished, result, aldir, wanted_tracks, source_is_music_library = _reimport_scan_library_album(
                    ctx, aldir, mb_albumid, existing_album_id, wanted_tracks, preflight, source_is_music_library)
                if finished:
                    return result

        _reimport_log_template_tokens(log, aldir)
        _reimport_prepare_existing_rows(log, existing_album_id, mb_albumid, wanted_tracks)

        # Web Manager mounts the downloads root and (read-only) the library
        # in the documented compose, so the audio policy reads the files here.
        # #567: a hardlinked download is copied and its rejected files kept.
        # #568: so is one a qBittorrent Review row is at, inside or above.
        if ctx.review_confirmed_fill and wanted_tracks:
            # The verdict runs on the source BEFORE anything is imported, so a
            # refusal leaves the library, the file and its Review row as they were.
            pre = _validate_wanted_album_items_with_acoustid(
                existing_album_id, mb_albumid, wanted_tracks, log, expected_artist=_guess_artist,
                human_confirmed=True, source_rows=_source_audio_rows(aldir))
            if not pre.get("ok"):
                raise RuntimeError(f"{pre.get('reason') or 'The file was not verified.'} "
                                   "Nothing was imported; the file stays in Review.")
        keep_hardlinked_source = not source_is_music_library and _has_hardlinked_file(aldir)
        review_torrent_source = not source_is_music_library and _review_row_is_torrent_source(aldir)
        _validate_import_source_audio(aldir, log, reject_downloads=True,
                                      preserve_source=True if (keep_hardlinked_source or review_torrent_source) else None)
        log.append(f"[1/3] Importing '{Path(aldir).name}' with Beets as MB release {mb_albumid}…")
        import_timeout = _beet_import_timeout_for_count(import_source_evidence.get("audio_file_count", 0))
        # Beets' own importer does the work (beet import -q --search-id
        # <mb_albumid>) through the confirmed-import family: Beets looks the
        # Release up, applies it and places the files; a source Beets cannot
        # confidently match is skipped by Beets and goes to review. A library
        # folder is imported in place; a download source is moved unless it
        # is a preserved torrent source, which is copied (D10).
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        # The Release Group the import must land in; apply_confirmed_import
        # refuses an album Beets tagged into any other one.
        planned_rg = _s((_fetch_mb_release_tracklist(mb_albumid, log) or {}).get("release_group")).strip().lower()
        if not planned_rg:
            raise RuntimeError(
                "Could not look up the Release Group of the selected MusicBrainz release; "
                "nothing was imported.")
        plan_res = composite_workflows.plan_confirmed_import({
            "source_folder": aldir,
            "existing_album_id": existing_album_id,
            "mb_albumid": mb_albumid,
            "mb_releasegroupid": planned_rg,
            "use_move": (not source_is_music_library and not _preserve_torrent_source_path(aldir)
                         and not keep_hardlinked_source and not review_torrent_source),
            "in_place": source_is_music_library,
            "duplicate_action": "keep" if existing_album_id else "skip",
            # A missing-track fill holds only the missing tracks; Beets would
            # otherwise always skip it. AcoustID still gates the merge below.
            "allow_missing_tracks": bool(existing_album_id and wanted_tracks),
        })
        atomic_res = composite_workflows.apply_confirmed_import(
            plan_res["operation_id"], timeout=import_timeout + 15.0)
        if not atomic_res.get("ok"):
            _reimport_refuse_failed_import(ctx, atomic_res, aldir, mb_albumid, existing_album_id)

        # Beets applied the confirmed Release (tags, file placement, write) and
        # apply_confirmed_import verified exactly one new album with that
        # mb_albumid and the planned Release Group. Web Manager does not retag
        # it (ARCH-024).
        aid = int(atomic_res["album_id"])
        log.append(f"[2/3] Beets imported album_id {aid} as release {mb_albumid} "
                   f"(Release Group {planned_rg}, verified).")

        undelivered_tracks: List[Dict[str, Any]] = []
        if existing_album_id:
            aid, undelivered_tracks = _reimport_merge_into_existing(
                ctx, aid, aldir, mb_albumid, planned_rg, existing_album_id, wanted_tracks, requested_tracks,
                replace_existing)

        if forced_albumartist:
            _reimport_pin_albumartist(ctx, aid)
        log.append("[3/3] Tags and file placement were done by Beets' importer.")
        album_ids = [aid]

        _reimport_embed_art(log, album_ids)

        # The History row fences itself by the transaction id (#893 F7, N3).
        _record_recent_import_for_album(album_ids[0] if album_ids else None, log,
                                        mb_albumid=mb_albumid, aldir=aldir,
                                        transaction_id=_s(atomic_res.get("operation_id")))
        # #893 review F7: never after a rollback of this import won the race.
        if not composite_workflows.while_import_stands(_s(atomic_res.get("operation_id")),
                                                       lambda: _remove_pending_review_for_path(aldir, log)):
            log.append("  [bookkeeping] The import was rolled back meanwhile; History and Review were left as the rollback set them.")
        elif ctx.review_confirmed_fill and review_source != aldir:
            # The fill imported a restaged copy: the Review row's own folder is
            # deleted only on fingerprint/byte proof, and its row goes with it.
            if _delete_source_if_proven_in_library(review_source, existing_album_id, planned_rg, log).get("deleted"):
                _remove_pending_review_for_path(review_source, log)
            else:
                log.append(f"  [import] The Review row's folder was kept: {review_source}")
                # Closed, so it cannot be approved (and imported) a second time.
                _mark_pending_review_status(
                    review_source, "imported",
                    f"Added to album {existing_album_id}. This folder was kept because it could not be "
                    "proven to be the same file; delete it from Review when you are done.")
        _invalidate_lib_cache()
        _reimport_plex_sync_leg(log, aldir)
        _trigger_plex_refresh(log)
        log.append(f"✓ Done — '{Path(aldir).name}' imported by Beets"
                   + (" in place." if source_is_music_library else " into the library structure."))
        return {
            "album_ids": [int(aid) for aid in album_ids if str(aid).isdigit()],
            "item_ids": [],
            "aldir": aldir,
            "mb_albumid": mb_albumid,
            "existing_album_id": int(existing_album_id or 0),
            "undelivered_tracks": undelivered_tracks,
        }

    def _do_locked(log, cancel_event=None, update_state=None):
        # WB-01: structured stage for a parent download (no log parsing).
        stage = update_state or (lambda *_a, **_k: None)
        if skip_import_lock:
            log.append("[reimport] Running inside parent import slot…")
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("cancelled")
            stage(import_stage="importing")
            return _do(log, cancel_event)
        log.append("[reimport] Queued — waiting for import worker slot…")
        stage(import_stage="awaiting_import_slot")
        with _IMPORT_JOB_LOCK:
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("cancelled")
            log.append("[reimport] Import slot acquired — starting…")
            # The slot, held durably: one import at a time across processes.
            with job_contract.held("import-slot", log=log, cancel_event=cancel_event):
                stage(import_stage="importing")
                return _do(log, cancel_event)

    def _do_reimport_job(log, cancel_event=None, update_state=None):
        try:
            return _do_locked(log, cancel_event, update_state)
        except AudioInspectionIncomplete as ex:
            # A structured failure the parent's _wait_for_child_job carries
            # back (ChildJobFailed.reason_code): the files were kept, retry.
            return {"ok": False, "error": str(ex), "reason_code": ex.reason_code}

    job = jobs.start_python(_do_reimport_job, label=f"Tag+Import disk: {Path(aldir).name}",
                            metadata={"aldir": aldir, "mb_albumid": mb_albumid,
                                      "existing_album_id": existing_album_id,
                                      "skip_import_lock": skip_import_lock,
                                      "missing_track_count": len(wanted_tracks),
                                      "type": "reimport-disk"})
    return {"ok": True, "job_id": job.job_id}, 200


def _source_audio_rows(folder: str) -> List[Dict[str, Any]]:
    """The audio files of a source folder as item-like rows (position and
    title from the file name, no recording id) for the AcoustID gate."""
    rows: List[Dict[str, Any]] = []
    try:
        files = sorted((p for p in Path(folder).rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXT),
                       key=lambda p: str(p).lower())
    except OSError:
        files = []
    for n, p in enumerate(files, 1):
        disc, track = _audio_position_from_path(str(p))
        rows.append({"id": -n, "title": _slskd_title_guess_from_name(p.name) or p.stem, "path": str(p),
                     "disc": int(disc or 1), "track": int(track or 0), "mb_trackid": "", "length": 0})
    return rows


def _validate_wanted_album_items_with_acoustid(album_id: int, mb_albumid: str,
                                               wanted_tracks: List[Dict[str, Any]],
                                               log: list,
                                               expected_artist: str = "",
                                               slot_authorized: bool = False,
                                               human_confirmed: bool = False,
                                               source_rows: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Gate merging downloaded missing-track files into an existing album.

    Merging reassigns audio to the album, so it needs deterministic proof
    (#244 F1, #297 N2): ``ok`` is True only when AcoustID confirms the
    requested Recording ID for every downloaded file. A different song
    (``mismatches``), an unconfirmed or ambiguous match (``unverified``),
    a fingerprint with no AcoustID result (``no_result``) and a fingerprint
    that was never checked (``not_checked``: no key, rejected key, outage,
    fpcalc) all send the folder to review with ``reason``. Nothing here
    ever deletes a download (#244 F2).

    ARCH-030 B4: ``slot_authorized`` is the recovery carrier's own
    gate-authorized slot decision (matching_decision.action_allowed is True,
    VERIFIED_SUBSET / DETERMINISTIC_METADATA_SLOT -- docs/adr/0007), read by
    the caller from the folder-bound carrier and never recomputed here. When it
    is set, a fingerprint that AcoustID has no result for (``no_result``) is
    expected -- the gate already corroborated that slot deterministically under
    the Option C policy -- so it no longer blocks the merge of the authorized
    wanted subset. Everything stronger still refuses even when authorized: a
    different-song ``mismatch``, an infra ``not_checked`` failure, and a file
    that maps to no requested track (``unverified``, i.e. outside the authorized
    subset) all keep the strict behavior.

    ``human_confirmed``: a person approved this file in Review. A REVIEW
    verdict or no AcoustID result for a file in a requested slot then stands
    on that decision; a REJECT (a different song), an unchecked fingerprint
    and a file in no requested slot still refuse.

    ``source_rows``: check these source files (``_source_audio_rows``) instead
    of album ``album_id``'s items, to decide before anything is imported."""
    wanted = _normalise_wanted_tracks(wanted_tracks)
    if not album_id or not mb_albumid or not wanted:
        return {"ok": True, "checked": 0, "mismatches": []}

    def _refuse(reason: str) -> Dict[str, Any]:
        log.append(f"  AcoustID missing-track validation: {reason}")
        return {"ok": False, "checked": 0, "confirmed": 0, "unverified": [], "no_result": 0,
                "not_checked": [], "mismatches": [], "reason": reason}

    mb = _fetch_mb_release_tracklist(mb_albumid, log)
    if not mb.get("ok"):
        return _refuse("the MusicBrainz release could not be loaded, so the downloaded files were not "
                       f"verified ({mb.get('error') or 'lookup failed'}).")
    mb_tracks = mb.get("tracks") or []
    # The recording id decides when both sides carry one (#447); the
    # disc/track slot is only the fallback, for targets and for items.
    target_tracks = [t for t in mb_tracks
                     if any(_wanted_track_matches(t, w) for w in wanted)]
    if not target_tracks:
        return _refuse("none of the requested tracks is on the selected MusicBrainz release.")

    try:
        raw_items = (source_rows if source_rows is not None
                     else composite_workflows.find_all_items_by_album_id(int(album_id)))
        rows = sorted(
            raw_items,
            key=lambda it: (
                int(it.get("disc") or 1),
                int(it.get("track") or 0),
                int(it.get("id") or 0),
            )
        )
    except Exception as ex:
        return _refuse(f"the imported tracks could not be read from Beets ({ex}).")

    checked = 0
    no_result = 0
    confirmed = 0
    unverified: List[Dict[str, Any]] = []
    not_checked: List[Dict[str, Any]] = []
    mismatches: List[Dict[str, Any]] = []
    for row in rows:
        item = {
            "title": _s(row["title"]),
            "path": _s(row["path"]),
            "disc": int(row["disc"] or 1),
            "track": int(row["track"] or 0),
            "mb_trackid": _s(row["mb_trackid"]),
            "length": float(row["length"] or 0),
        }
        item_mbid = _s(item.get("mb_trackid", "")).strip().lower()
        target = next((t for t in target_tracks if _wanted_track_matches(item, t)), None)
        # A fuzzy title/length match never overrides a recording-id conflict.
        fuzzy_targets = [t for t in target_tracks if not (item_mbid and t.get("mb_trackid"))]
        fuzzy_only = False
        if not target and fuzzy_targets:
            best = _best_album_track_match(item, fuzzy_targets)
            if float(best.get("score") or 0) >= _MB_TRACK_PREFLIGHT_MATCH_THRESHOLD:
                target = best.get("track") or {}
                fuzzy_only = True
        if not target:
            # A downloaded file that maps to no requested track is not proven
            # to belong in this album.
            unverified.append({"item_id": int(row["id"]), "title": item.get("title", ""),
                               "reason": "does not match a requested track"})
            continue

        path = _album_item_abs_path(item.get("path", ""))
        lookup = _acoustid_lookup_cached_outcome(path) if path else None
        failure = acoustid_failure_status(lookup) if lookup is not None else "lookup_failed"
        if failure:
            not_checked.append({"item_id": int(row["id"]), "title": item.get("title", ""), "status": failure})
            continue
        cands = list(lookup.data or [])
        if not cands:
            if fuzzy_only:
                # #447 mixed fill: a title/length match alone is textual
                # evidence. Without a fingerprint result nothing proves the
                # file, and the slot authorization covers requested slots
                # only, so it must not ride along with the proven tracks.
                unverified.append({"item_id": int(row["id"]), "title": item.get("title", ""),
                                   "reason": "only a title/length match, no AcoustID result",
                                   "requested_slot": True})
                continue
            no_result += 1
            continue
        checked += 1
        target_trackid = _s(target.get("mb_trackid", "")).strip().lower()
        # MI-7: the canonical requested-audio check decides. Only the
        # target Recording ID counts -- membership of the target *release*
        # in a hit's releases proves nothing about which track this is --
        # and only hits at/above the canonical floor, with the ambiguity
        # window, are evidence. A reject (a different song) blocks the
        # merge; a review outcome is recorded as unverified, never as
        # confirmed and never as grounds to delete the download.
        verdict = verify_audio_against_request(
            cands,
            expected_title=_s(target.get("title") or ""),
            expected_artist=_s(target.get("artist") or expected_artist),
            expected_recording_id=target_trackid,
            expected_duration_ms=target.get("duration_ms"),
            expected_disambiguation=_s(target.get("disambiguation") or ""),
            embedded_recording_id=item_mbid,
            file_duration_s=item.get("length"),
            disambiguation_fn=lambda rid: helpers_mb.mb_recording_disambiguation(rid),
        ) if target_trackid else {"decision": "review", "recording_id": ""}
        if verdict.get("decision") == "accept":
            confirmed += 1
            eq = verdict.get("equivalence") or {}
            if verdict.get("reason_code") == "equivalent_recording":
                log.append(
                    f"  AcoustID equivalent recording accepted for item {int(row['id'])} "
                    f"'{item.get('title', '')}': matched {eq.get('matched_recording_id')} as wanted "
                    f"{eq.get('wanted_recording_id')} ({eq.get('rule')}; score {eq.get('score')}, "
                    f"length {eq.get('wanted_duration_s')}s wanted vs {eq.get('matched_duration_s')}s "
                    f"matched, file {eq.get('file_duration_s')}s).")
            continue
        if verdict.get("decision") != "reject":
            unverified.append({"item_id": int(row["id"]), "title": item.get("title", ""),
                               "reason": _s(verdict.get("reason") or "no target recording ID"),
                               "requested_slot": True})
            continue
        rejected_id = _s(verdict.get("recording_id") or "")
        top = next((c for c in cands if _s(c.get("mb_trackid", "")).strip().lower() == rejected_id), cands[0])
        mismatches.append({
            "item_id": int(row["id"]),
            "title": item.get("title", ""),
            "path": path,
            "target": target,
            "candidate": top,
        })

    log.append(
        "  AcoustID missing-track validation: "
        f"{checked} checked, {confirmed} confirmed, {len(unverified)} unverified, "
        f"{no_result} without an AcoustID result, {len(not_checked)} not checked, "
        f"{len(mismatches)} mismatch(es)."
    )
    if not_checked:
        log.append(f"  {ACOUSTID_FAILURE_MESSAGES[not_checked[0]['status']]}")
    reason = ""
    if mismatches:
        reason = "AcoustID identified a different song than the requested missing MusicBrainz track(s)."
    elif not_checked:
        reason = ("The downloaded file(s) were not merged: "
                  f"{ACOUSTID_FAILURE_MESSAGES[not_checked[0]['status']]}")
    elif unverified or no_result or not confirmed:
        # ARCH-030 B4: honor an already gate-authorized NO_RESULT slot. A carrier
        # whose matching_decision.action_allowed is True was deterministically
        # corroborated (docs/adr/0007, Option C), so AcoustID having no result
        # for its tracks is expected and no longer strands the fill as a separate
        # album. ``unverified`` is never relaxed -- those files map to no
        # requested track (outside the authorized subset) -- and mismatches /
        # not_checked were already refused above.
        if human_confirmed and (unverified or no_result) and all(u.get("requested_slot") for u in unverified):
            log.append(
                "  AcoustID missing-track validation: not confirmed by AcoustID; merged on the "
                "person's approval in Review.")
        elif slot_authorized and not unverified:
            log.append(
                "  AcoustID missing-track validation: no AcoustID result for "
                f"{no_result} authorized track(s); merge honored under the carrier's "
                "deterministic-metadata-slot authorization (docs/adr/0007)."
            )
        else:
            reason = ("AcoustID did not confirm that the downloaded file(s) are the requested MusicBrainz "
                      "recording(s), so they were not merged into the existing album.")
    for mismatch in mismatches[:5]:
        cand = mismatch.get("candidate") or {}
        target = mismatch.get("target") or {}
        log.append(
            "  AcoustID mismatch: "
            f"{mismatch.get('title')!r} should be {target.get('title')!r}, "
            f"fingerprint points to {cand.get('artist', '')} - "
            f"{cand.get('title', '')} ({cand.get('album', '')})"
        )
    return {
        "ok": not reason,
        "checked": checked,
        "confirmed": confirmed,
        "unverified": unverified,
        "no_result": no_result,
        "not_checked": not_checked,
        "mismatches": mismatches,
        "reason": reason,
    }


def _beet_import_timeout(source_path: str, minimum: int = 300, maximum: int = 1200) -> int:
    """Scale beet import timeout with album size while keeping a hard cap."""
    count = 0
    try:
        root = Path(source_path)
        if root.is_file():
            count = 1 if root.suffix.lower() in AUDIO_EXT else 0
        elif root.exists():
            count = sum(1 for p in root.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXT)
    except Exception:
        count = 0
    return _beet_import_timeout_for_count(count, minimum, maximum)


def _audio_validation_inspection_failed(row: Dict[str, Any]) -> bool:
    """True when ffprobe could not run or finish (not a verdict on the audio)."""
    return bool(not row.get("ok") and row.get("inspection_incomplete"))


def _filter_import_review_selected_audio_files(audio_files: List[Path], log: list, *,
                                               preserve_source: Optional[bool] = None) -> List[Path]:
    """Keep partial imports moving while leaving uninspectable selected files in review.
    ``preserve_source=True`` keeps a rejected file in place (a copied torrent source)."""
    prefs = _music_format_preferences()
    accepted: List[Path] = []
    deferred: List[Path] = []
    rejected: List[Path] = []
    handled_results: List[Dict[str, Any]] = []
    try:
        music_root_resolved = MUSIC_ROOT.resolve(strict=False)
    except Exception:
        music_root_resolved = MUSIC_ROOT
    for path in audio_files:
        row = {"path": str(path), **_validate_audio_file_preferences(str(path), prefs)}
        if row.get("ok"):
            msg = row.get("message") or "Accepted: audio matches Music Format Preferences"
            log.append(f"  [audio] {msg}: {path.name}")
            accepted.append(path)
            continue
        msg = row.get("message") or "Rejected download: audio does not match Music Format Preferences"
        if _audio_validation_inspection_failed(row):
            log.append(f"  [audio] {msg}; source kept in review: {path.name}")
            deferred.append(path)
            continue
        log.append(f"  [audio] {msg}: {path.name}")
        rejected.append(path)
        try:
            source_is_library = _path_is_under(path.resolve(strict=False), music_root_resolved)
        except Exception:
            source_is_library = False
        if not source_is_library:
            handled_results.append(_handle_rejected_audio_download(str(path), prefs, log=log,
                                                                   preserve_source=preserve_source))
    if not accepted:
        if deferred:
            # Retryable, also when some files were rejected: the uninspected
            # ones were kept, so this is not a terminal policy outcome.
            raise _music_format_inspection_incomplete_error(len(deferred), len(rejected), handled_results, prefs)
        raise RuntimeError(
            _music_format_policy_rejection_error(len(rejected), handled_results, prefs)
        )
    if deferred:
        log.append(
            f"  [audio] Continuing partial import with {len(accepted)} inspected file(s); "
            f"{len(deferred)} file(s) remain in review."
        )
    if rejected:
        log.append(
            f"  [audio] Continuing partial import with {len(accepted)} accepted file(s); "
            f"{len(rejected)} rejected file(s) handled according to settings."
        )
    return accepted


def _resolve_import_review_db_music_path(
    raw: Any,
    *,
    expected_type: Optional[str] = None,
    require_exists: bool = True,
) -> Tuple[Optional[Path], Optional[str]]:
    text = os.fsdecode(raw) if isinstance(raw, (bytes, bytearray)) else _s(raw)
    text = text.strip()
    error = _import_review_path_text_error(text, allow_relative=True)
    if error:
        return None, error
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = MUSIC_ROOT / candidate
    return _resolve_import_review_source_path(
        str(candidate),
        allow_music=True,
        expected_type=expected_type,
        require_exists=require_exists,
    )


_IMPORT_LOG_TAIL_BYTES = 8 * 1024 * 1024


def _read_log_tail(path: Any, max_bytes: int = _IMPORT_LOG_TAIL_BYTES) -> List[str]:
    """The lines in the last ``max_bytes`` of a log, without reading the rest (F18)."""
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - max_bytes))
            data = fh.read()
    except FileNotFoundError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[1:] if size > max_bytes else lines  # first line may be cut


def _import_skipped_items(limit: int = 500, *, deep_scan: bool = True,
                          max_log_lines: int = 0) -> List[Dict[str, Any]]:
    # ponytail: only the last 8 MB of beet.log is scanned; older skips drop off.
    lines = _read_log_tail(LOG_FILE)
    if max_log_lines > 0:
        lines = lines[-max_log_lines:]

    # Skips recorded by Web Manager imports first (newest first), then beet.log.
    entries: List[Tuple[str, str]] = [(r["path"], _s(r.get("reason"))) for r in _load_recorded_import_skips()]
    for line in reversed(lines):
        stripped = line.strip()
        # Match lines like: "skip /path/to/folder" or "skip /a/b; /c/d"
        if not stripped.lower().startswith("skip "):
            continue
        rest = stripped[5:].strip()
        # Multiple folders can be separated by "; "; read newest entries first.
        entries.extend((p.strip(), "") for p in reversed(rest.split(";")))

    skipped = []
    seen: set = set()
    for part, reason in entries:
        if not part or part in seen:
            continue
        seen.add(part)
        # Filter out stale log entries, but stop as soon as the caller's
        # requested page is filled instead of scanning the entire import log.
        p = Path(part)
        if p.exists():
            if p.is_file():
                has_audio = p.suffix.lower() in AUDIO_EXT
            elif deep_scan:
                has_audio = any(
                    f.suffix.lower() in AUDIO_EXT
                    for f in p.rglob("*") if f.is_file()
                )
            else:
                has_audio = True
            if not has_audio:
                continue
        else:
            continue  # folder gone entirely; already imported/moved
        skipped.append({
            "path":     part,
            "filename": p.name,
            "folder":   str(p.parent),
            "reason":   reason,
        })
        if len(skipped) >= limit:
            return skipped

    return skipped


def _target_preview_source_files(folder_path: str, existing_album_id: int = 0) -> List[Path]:
    files: List[Path] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        key = str(path).casefold()
        if key not in seen:
            files.append(path)
            seen.add(key)

    if existing_album_id:
        try:
            items = composite_workflows.find_all_items_by_album_id(int(existing_album_id))
            sorted_items = sorted(
                items,
                key=lambda it: (
                    int(it.get("disc") or 1),
                    int(it.get("track") or 0),
                    _s(it.get("title") or ""),
                    int(it.get("id") or 0),
                ),
            )
            for item in sorted_items:
                raw_path = item.get("path")
                if raw_path:
                    db_path, _error = _resolve_import_review_db_music_path(
                        raw_path,
                        expected_type="file",
                        require_exists=True,
                    )
                    if db_path and db_path.suffix.lower() in AUDIO_EXT:
                        _add(db_path)
        except BeetsUnavailableError:
            raise
        except Exception:
            pass

    source, source_error = _resolve_import_review_source_path(
        folder_path,
        allow_music=True,
        expected_type=None,
        require_exists=True,
    ) if _s(folder_path).strip() else (None, "source path missing")
    if source_error or source is None:
        return files
    try:
        if source.is_file() and source.suffix.lower() in AUDIO_EXT:
            _add(source)
        elif source.is_dir():
            for path in sorted(
                [p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXT],
                key=lambda p: str(p).lower(),
            ):
                selected = _resolve_import_review_selected_audio_file(str(path), source)
                if selected:
                    _add(selected)
    except Exception:
        pass
    return files


def _source_stat_identity(path: Any) -> Tuple[Optional[int], Optional[int]]:
    """``(size, mtime_ns)`` of a source file, or ``(None, None)`` if unreadable.

    Mirrors the AcoustID file cache's freshness key
    (``acoustid_service._audio_cache_file_identity``: resolved path + size +
    ``st_mtime_ns``), so a file byte-identical to what was fingerprinted at
    review-build compares equal and a file changed since does not -- the #821 R2
    freshness proof for reusing a cached confirmed recording id."""
    try:
        st = os.stat(str(path))
    except OSError:
        return None, None
    return int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))


def _pending_review_confirmed_recordings(folder_path: str) -> Dict[str, List[str]]:
    """Reuse the AcoustID-confirmed per-file recording ids ALREADY computed when
    this folder's Import Review item was built, so a human-confirmed
    Import-with-ID does not fingerprint + look up every file a second time
    (#821 perf; the duplicate lookups serialized under MusicBrainz' rate limit
    dominated a divergent-title classical import).

    Source: the stored review item's server-computed ``track_mapping``
    (``suggestion.track_mapping`` == the ``comparison`` rows). A row with
    ``status == 'acoustid_verified'`` means the server's OWN canonical
    fingerprint check (``_album_track_fingerprint_check`` ->
    ``_acoustid_confirmed_recording``) confirmed that physical file's recording
    to be the row's ``mb_trackid`` -- the SAME canonical rule (MI-5) and the
    SAME single value ``_acoustid_fingerprint_ids`` returns for that file, so a
    reused entry is byte-for-byte what recomputation would produce for it.

    Freshness (#821 R2): a reused id is only valid while the file is byte-for-byte
    what was fingerprinted. The recompute path this replaces re-derives from the
    file (its AcoustID cache is keyed by path+size+mtime_ns), so reuse must NOT
    forward a review-build id for a file whose audio changed since. Each row
    carries the file's ``source_size``/``source_mtime_ns`` captured at
    review-build; a row is reused ONLY when the file's CURRENT size+mtime_ns
    still match. A missing stamp (an older review item) or any mismatch falls
    back to recomputation for that file (fail closed -> fresh fingerprint of the
    current content), so a changed file can never relax the text bar for a stale
    recording.

    Keyed by the absolute source path resolved through the SAME trusted resolver
    the recompute path uses, so keys match exactly and no basename guessing is
    needed. A row that is not acoustid_verified, carries no valid recording id,
    has no freshness stamp, is stale, or whose source path does not resolve into
    this folder is simply omitted. Only the stored, server-side evidence is
    trusted here; the client request payload is never consulted."""
    key = _pending_review_path_key(folder_path)
    if not key:
        return {}
    source_root, source_error = _resolve_import_review_source_path(
        folder_path, allow_music=True, expected_type=None, require_exists=True)
    if source_error or source_root is None:
        return {}
    try:
        items = _load_pending_reviews(prune_resolved=False)
    except Exception:
        return {}
    cached: Dict[str, List[str]] = {}
    for item in items:
        item = item if isinstance(item, dict) else {}
        if _pending_review_path_key(_s(item.get("path"))) != key:
            continue
        suggestion = item.get("suggestion") if isinstance(item.get("suggestion"), dict) else {}
        mapping = suggestion.get("track_mapping")
        for row in (mapping if isinstance(mapping, list) else []):
            row = row if isinstance(row, dict) else {}
            if _s(row.get("status")).strip().lower() != "acoustid_verified":
                continue
            rid = _s(row.get("mb_trackid") or row.get("recording_id")).strip().lower()
            raw_source = _review_path_text(row.get("source_path"))
            if not rid or not _MB_UUID_RE.match(rid) or not raw_source:
                continue
            resolved = _resolve_import_review_selected_audio_file(raw_source, source_root)
            if not resolved:
                continue
            # #821 R2 freshness proof: reuse the review-build id only while the
            # file is byte-for-byte what was fingerprinted. No stamp (older item)
            # or any size/mtime change -> skip, so the file is recomputed fresh.
            stamp_size = row.get("source_size")
            stamp_mtime = row.get("source_mtime_ns")
            if not isinstance(stamp_size, int) or not isinstance(stamp_mtime, int):
                continue
            cur_size, cur_mtime = _source_stat_identity(resolved)
            if cur_size is None or cur_size != stamp_size or cur_mtime != stamp_mtime:
                continue
            cached[os.path.abspath(str(resolved))] = [rid]
    return cached


def _confirmed_recording_evidence(folder_path: str, existing_album_id: int = 0,
                                  cached: Optional[Dict[str, List[str]]] = None) -> Dict[str, List[str]]:
    """Per-source-file AcoustID-confirmed recording ids for the human-confirmed
    fingerprint-primary import path (plugin 1.23.0 ``fingerprint_confirmed``).

    A pinned ``beet import --search-id`` session does NOT reliably populate
    chroma's in-session fingerprint evidence (its lookup is a separate live
    AcoustID network call that is often empty or returns a different
    recording-id shape for classical/divergent releases), so Web Manager
    supplies its OWN reliable, cached per-file evidence here -- the same
    canonical AcoustID recording identity used everywhere else
    (_acoustid_fingerprint_ids / MI-5: confirmed-only, never a different
    recording). The plugin accepts the pinned Release irrespective of text
    distance only when every imported file's mapped recording is confirmed
    here; a file with no confirmed recording is simply absent, so the plugin
    keeps Beets' strong text bar for it (fail closed).

    ``cached`` (#821) holds confirmed recording ids already computed when the
    review item was built, keyed by the same absolute source path. When present
    for a file it is used verbatim instead of fingerprinting + looking the file
    up a second time; any file not covered falls back to recomputation, so the
    returned map is identical to a full recompute while skipping the duplicate
    external AcoustID work for the already-verified files."""
    cached = cached or {}
    evidence: Dict[str, List[str]] = {}
    for path in _target_preview_source_files(folder_path, existing_album_id):
        abs_key = os.path.abspath(str(path))
        rids = cached.get(abs_key)
        if not rids:
            try:
                rids = _acoustid_fingerprint_ids(str(path))
            except Exception:
                rids = []
        if rids:
            evidence[abs_key] = [_s(r).strip().lower() for r in rids if _s(r).strip()]
    return {k: v for k, v in evidence.items() if v}


_IMPORT_REVIEW_IMPORTABLE_STATUSES = {"matched", "fuzzy", "verified_match", "acoustid_verified"}


_IMPORT_REVIEW_LEFT_BEHIND_STATUSES = {"extra", "unmatched_extra", "ignored_for_this_import"}


IMPORT_REVIEW_AUTO_IMPORT_CONFIDENCE_THRESHOLD = 0.60


_IMPORT_REVIEW_AUTO_IMPORTS_FILE = Path(
    os.environ.get("IMPORT_REVIEW_AUTO_IMPORTS_FILE", "/config/import_review_auto_imports.json")
)


_import_review_auto_lock = threading.RLock()


_IMPORT_TARGET_PREVIEW_CACHE_TTL = _env_int("IMPORT_TARGET_PREVIEW_CACHE_TTL", 20, minimum=0)


_IMPORT_TARGET_PREVIEW_CACHE: Dict[str, Dict[str, Any]] = {}


_IMPORT_TARGET_PREVIEW_CACHE_LOCK = threading.Lock()


def _import_review_selected_source_files(
    folder_path: str,
    selected_source_files: Optional[List[Any]] = None,
    track_mapping: Optional[List[Any]] = None,
) -> List[Path]:
    """Return verified source files selected by Import Review, never extras."""
    source_root, source_error = _resolve_import_review_source_path(
        folder_path,
        allow_music=True,
        expected_type=None,
        require_exists=True,
    ) if _s(folder_path).strip() else (None, "source path missing")
    if source_error or source_root is None:
        return []

    raw_files: List[Any] = list(selected_source_files or [])
    if not raw_files and track_mapping:
        for raw_row in track_mapping:
            row = raw_row if isinstance(raw_row, dict) else {}
            status = _s(row.get("status")).strip().lower()
            if status in _IMPORT_REVIEW_IMPORTABLE_STATUSES:
                raw_source = _review_path_text(row.get("source_path"))
                if raw_source:
                    raw_files.append(raw_source)

    selected: List[Path] = []
    seen: set = set()
    for raw in raw_files:
        resolved = _resolve_import_review_selected_audio_file(raw, source_root)
        if not resolved:
            continue
        key = str(resolved).casefold()
        if key in seen:
            continue
        seen.add(key)
        selected.append(resolved)
    return selected


def _import_target_preview_cache_key(payload: Dict[str, Any]) -> str:
    tracks: List[Dict[str, Any]] = []
    raw_mapping = payload.get("track_mapping") or payload.get("tracks") or []
    if isinstance(raw_mapping, list):
        for row in raw_mapping:
            if not isinstance(row, dict):
                continue
            tracks.append({
                "status": _s(row.get("status")).strip().lower(),
                "source_path": _review_path_text(row.get("source_path")),
                "title": _s(row.get("title") or row.get("mb_title") or row.get("local_title")).strip(),
                "num": _s(row.get("num") or row.get("track")).strip(),
            })
    source_path = _review_path_text(payload.get("path"))
    source_marker: Dict[str, Any] = {"path": source_path}
    source_for_stat, _source_error = _resolve_import_review_source_path(
        source_path,
        allow_music=True,
        expected_type=None,
        require_exists=True,
    ) if source_path else (None, "source path missing")
    if source_for_stat is not None:
        source_marker["canonical_path"] = str(source_for_stat)
        # Containment validation alone does not invalidate the cache when
        # the folder's own contents change (a file added/replaced/removed)
        # without the path itself changing -- restore the same freshness
        # signal the pre-security-fix implementation had, now computed from
        # the already-validated canonical path rather than raw request text.
        try:
            st = source_for_stat.stat()
            source_marker["size"] = int(st.st_size)
            source_marker["mtime_ns"] = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
        except Exception:
            pass
    material = {
        "version": 1,
        "source": source_marker,
        "release_group_id": _s(payload.get("release_group_id") or payload.get("mb_releasegroupid")).strip().lower(),
        "representative_release_id": _s(payload.get("representative_release_id") or payload.get("mb_albumid")).strip().lower(),
        "artist": _s(payload.get("artist") or payload.get("albumartist")).strip(),
        "album": _s(payload.get("album")).strip(),
        "year": _s(payload.get("year")).strip(),
        "existing_album_id": _s(payload.get("existing_album_id") or payload.get("album_id")).strip(),
        "identity_validated": payload.get("identity_validated"),
        "candidate_identity_error": _s(payload.get("candidate_identity_error")).strip(),
        "tracks": tracks,
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _cached_import_target_preview(payload: Dict[str, Any]) -> Dict[str, Any]:
    if _IMPORT_TARGET_PREVIEW_CACHE_TTL <= 0:
        preview = _build_import_target_preview(payload)
        preview["plan_cache_key"] = _import_target_preview_cache_key(payload)
        return preview
    key = _import_target_preview_cache_key(payload)
    now = time.time()
    with _IMPORT_TARGET_PREVIEW_CACHE_LOCK:
        cached = _IMPORT_TARGET_PREVIEW_CACHE.get(key)
        if cached and (now - float(cached.get("ts") or 0)) < _IMPORT_TARGET_PREVIEW_CACHE_TTL:
            preview = copy.deepcopy(cached.get("payload") or {})
            preview["cache_hit"] = True
            preview["plan_cache_key"] = key
            return preview
    preview = _build_import_target_preview(payload)
    preview["cache_hit"] = False
    preview["plan_cache_key"] = key
    with _IMPORT_TARGET_PREVIEW_CACHE_LOCK:
        _IMPORT_TARGET_PREVIEW_CACHE[key] = {"ts": now, "payload": copy.deepcopy(preview)}
    return preview


def _beets_track_positions(release: Dict[str, Any]) -> Tuple[Dict[str, Dict[str, int]], Dict[str, Any]]:
    """Beets' numbering for each recording on the cached release, as
    beetsplug.musicbrainz assigns it: the release-wide index (``track``),
    ``disc``, the position on the disc and the disc's track count; plus the
    release's disc and track totals and media formats. Empty when the release
    is not cached or Beets would number it differently (a pregap, data or
    video track). A recording that appears twice gets no number."""
    media = (release.get("beets_release") or {}).get("media")
    tracks = release.get("tracks")
    if not media or not isinstance(tracks, list) or any(m.get("special_tracks") for m in media):
        return {}, {}
    totals = {m.get("position"): m.get("track_count") for m in media}
    positions: Dict[str, Dict[str, int]] = {}
    repeated = set()
    for index, track in enumerate(tracks, 1):
        recording = _s(track.get("mb_trackid")).strip().lower() if isinstance(track, dict) else ""
        disc = int(track.get("disc") or 0) if isinstance(track, dict) else 0
        if not recording or disc not in totals:
            return {}, {}
        if recording in positions:
            repeated.add(recording)
        positions[recording] = {"track": index, "disc": disc, "medium_index": int(track.get("track") or 0),
                                "medium_total": int(totals[disc] or 0)}
    for recording in repeated:
        positions.pop(recording)
    return positions, {"disctotal": len(media), "tracktotal": len(tracks),
                       "media_formats": sorted({_s(m.get("format")) for m in media})}


def _beets_destination_preview(album: Dict[str, Any], items: List[Dict[str, Any]],
                               media_formats: Optional[List[str]] = None) -> Dict[str, Any]:
    """Beets' own destinations for prospective tracks, or ``reliable`` False
    with a reason when Beets cannot say (unavailable, refused, malformed)."""
    album_fields = {k: v for k, v in album.items() if v not in (None, "")}
    if "year" in album_fields:
        try:
            album_fields["year"] = int(album_fields["year"])
        except (TypeError, ValueError):
            album_fields.pop("year")
    try:
        res = beets_adapter.preview_destinations(album_fields, items, media_formats or [])
    except BeetsError as ex:
        logging.getLogger(__name__).warning("Beets destination preview unavailable (%s)", getattr(ex, "error_code", type(ex).__name__))
        return {"reliable": False, "reasons": ["Beets is not available to compute it"], "items": []}
    reasons = [_s(r) for r in res.get("reasons") or [] if _s(r)]
    reliable = res.get("reliable") is True and not reasons
    return {**res, "reliable": reliable, "reasons": reasons}


def _build_import_target_preview(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return a read-only target path preview for Import Review.

    The folder and file names come from embedded Beets: its ``paths:``
    config, evaluated by Item.destination for the selected release's
    metadata (beets_adapter.preview_destinations). When Beets says the path
    depends on something only known after import, or Beets is unavailable,
    no path is shown (``destination_source`` "unavailable") and the reason
    is a warning. It performs no filesystem or library writes.
    """
    folder_path = _review_path_text(payload.get("path"))
    release_group_id = _extract_mb_uuid(
        _s(payload.get("release_group_id") or payload.get("mb_releasegroupid"))
    )
    representative_release_id = _extract_mb_uuid(
        _s(payload.get("representative_release_id") or payload.get("mb_albumid"))
    )
    try:
        existing_album_id = int(payload.get("existing_album_id") or payload.get("album_id") or 0)
    except Exception:
        existing_album_id = 0
    raw_mapping = payload.get("track_mapping") or payload.get("tracks") or []
    track_mapping = raw_mapping if isinstance(raw_mapping, list) else []
    identity_validated = payload.get("identity_validated")
    candidate_identity_error = _s(payload.get("candidate_identity_error")).strip()
    identity_invalid = bool(identity_validated is False or candidate_identity_error)
    if identity_invalid:
        track_mapping = []

    blocked: List[str] = []
    warnings: List[str] = []
    trusted_folder_path = folder_path
    trusted_source_path: Optional[Path] = None
    if not folder_path:
        blocked.append("source path missing")
    else:
        trusted_source_path, source_path_error = _resolve_import_review_source_path(
            folder_path,
            allow_music=True,
            expected_type=None,
            require_exists=True,
        )
        if source_path_error or trusted_source_path is None:
            blocked.append(source_path_error or "source path is not allowed")
            trusted_folder_path = ""
        else:
            trusted_folder_path = str(trusted_source_path)
    if not _MB_UUID_RE.match(release_group_id):
        blocked.append("Release Group ID missing or invalid")
    if representative_release_id and not _MB_UUID_RE.match(representative_release_id):
        blocked.append("representative release ID invalid")
    if not track_mapping:
        blocked.append("track mapping incomplete")
    if identity_invalid:
        blocked.append(
            candidate_identity_error
            or "Target preview unavailable until Release Group identity is verified."
        )

    source_files = _target_preview_source_files(trusted_folder_path, existing_album_id)

    unresolved_paths = 0
    release_id_path_warnings = 0
    conflict_count = 0
    already_imported_count = 0
    tracks_to_import_count = 0
    unmatched_extra_count = 0
    rejected_cleanup_count = 0
    missing_album_track_count = 0
    source_index = 0
    tracks: List[Dict[str, Any]] = []
    # Importable rows; their target paths are filled in from Beets below.
    pending: List[Tuple[Dict[str, Any], Path, Dict[str, Any]]] = []
    recordings: List[str] = []
    for idx, raw_row in enumerate(track_mapping):
        row = raw_row if isinstance(raw_row, dict) else {}
        status = _s(row.get("status")).strip().lower()
        track_num_raw = row.get("num") or row.get("track") or idx + 1
        try:
            track_num = int(track_num_raw or idx + 1)
        except Exception:
            track_num = idx + 1

        if status == "missing":
            missing_album_track_count += 1
            continue
        if status in _IMPORT_REVIEW_LEFT_BEHIND_STATUSES:
            unmatched_extra_count += 1
            continue
        if status == "different" or status == "conflicting":
            rejected_cleanup_count += 1
            tracks.append({
                "track": track_num,
                "status": status,
                "source_path": _review_path_text(row.get("source_path")),
                "target_filename": "",
                "target_path": "",
                "target_exists": False,
                "target_conflict": False,
                "already_imported": False,
                "same_as_source": False,
                "unresolved_placeholder": False,
                "uses_release_id_in_path": False,
            })
            continue
        if status not in _IMPORT_REVIEW_IMPORTABLE_STATUSES:
            continue

        source_file: Optional[Path] = None
        row_source_str = _review_path_text(row.get("source_path"))
        if row_source_str and trusted_source_path is not None:
            # SEC-002 CodeQL repository-wide closure finding: this preview
            # endpoint took row["source_path"] straight from the request
            # body with no containment check, unlike every sibling
            # Import Review helper (_resolve_import_review_selected_audio_file
            # / _remaining_audio_files / _target_preview_source_files), which
            # all route through _resolve_import_review_source_path() first.
            # Low real impact here (this function performs no filesystem
            # writes -- see its docstring -- so the worst case was an
            # unvalidated .resolve()/.suffix comparison), but tightened to
            # match the established validated-source-file pattern rather
            # than leaving an inconsistent, CodeQL-flagged exception to it.
            resolved_row_source, _row_source_error = _resolve_import_review_cleanup_file(
                row_source_str, trusted_source_path
            )
            source_file = resolved_row_source
        if source_file is None:
            if source_index < len(source_files):
                source_file = source_files[source_index]
            source_index += 1
        if not source_file:
            blocked.append(f"track {track_num} source file missing")
            continue

        # Beets names the track from the release's title; a local title is
        # not what Beets writes, so it is left out (the preview then says so).
        # Numbering comes from the cached release below (Beets numbers by
        # release-wide index, not the per-disc position in "num").
        beets_fields: Dict[str, Any] = {"ext": (source_file.suffix or ".")[1:]}
        mb_title = _s(row.get("mb_title")).strip()
        if mb_title:
            beets_fields["title"] = mb_title
        entry: Dict[str, Any] = {
            "track": track_num,
            "status": status or "unknown",
            "source_path": str(source_file),
            "target_filename": "",
            "target_path": "",
            "target_exists": False,
            "target_conflict": False,
            "already_imported": False,
            "same_as_source": False,
            "unresolved_placeholder": False,
            "uses_release_id_in_path": False,
        }
        tracks.append(entry)
        pending.append((entry, source_file, beets_fields))
        recordings.append(_s(row.get("mb_trackid")).strip().lower())

    # Beets writes the release's canonical artist name (or its credit text
    # with `artist_credit` on), its title, date and track numbering, not what
    # the match shows, so they come from the cached release. Not cached: those
    # fields stay unknown and Beets reports the path as not computable.
    release = _cached_mb_release_tracklist(representative_release_id) or {}
    beets_release = release.get("beets_release") or {}
    positions, release_fields = _beets_track_positions(release)
    for (_entry, _src, fields), recording in zip(pending, recordings):
        fields.update(positions.get(recording) or {})
    album_fields = {
        "albumartist": beets_release.get("artist"), "albumartist_credit": beets_release.get("artist_credit"),
        "mb_albumartistid": beets_release.get("artist_id"),
        "album": _s(release.get("release_title")) if beets_release else "",
        "year": _target_preview_year(release.get("date")) if beets_release else "",
        "mb_releasegroupid": release_group_id, "mb_albumid": representative_release_id,
        **{k: v for k, v in release_fields.items() if k != "media_formats"},
    }
    destination = _beets_destination_preview(
        album_fields, [fields for _entry, _src, fields in pending], release_fields.get("media_formats"),
    ) if pending and not identity_invalid else {"reliable": False, "reasons": [], "items": []}
    destinations: List[Path] = []
    if destination["reliable"]:
        # Only a path inside Beets' library directory is shown or stat-ed;
        # Beets' legalization should guarantee that, this makes it certain.
        libdir = os.path.realpath(_s(destination.get("library_directory")) or str(MUSIC_ROOT))
        for row in destination["items"]:
            real = os.path.realpath(_s(row.get("destination") if isinstance(row, dict) else ""))
            if not real.startswith(libdir.rstrip(os.sep) + os.sep):
                destinations = []
                destination["reasons"] = ["Beets gave a path outside its library directory"]
                break
            destinations.append(Path(real))
    album_path: Optional[Path] = None
    if destinations:
        try:
            album_path = Path(os.path.commonpath([str(d.parent) for d in destinations]))
        except ValueError:
            album_path = None
    elif pending and not identity_invalid:
        reason = "; ".join(destination["reasons"]) or "Beets could not compute the destination"
        warnings.append(f"Beets will choose the destination folder at import ({reason}).")

    artist_folder, album_folder = "", ""
    if album_path is not None:
        # Relative to Beets' library directory, for the "Final album folder" line.
        try:
            rel = album_path.relative_to(_s(destination.get("library_directory")) or "/")
        except ValueError:
            rel = Path(album_path.name)
        album_folder = rel.as_posix()
        artist_folder = rel.parts[0] if len(rel.parts) > 1 else ""

    target_folder_exists = False
    target_folder_conflict = False
    if album_path is not None:
        try:
            target_folder_exists = album_path.exists()
            # album_path is already a realpath, and the trusted source path
            # is resolved and symlink-free, so their text compares directly.
            target_folder_conflict = bool(
                target_folder_exists
                and trusted_source_path is not None
                and os.path.normcase(str(album_path)) != os.path.normcase(trusted_folder_path)
            )
        except Exception:
            target_folder_exists = False
            target_folder_conflict = False
    if target_folder_conflict:
        blocked.append("target album folder already exists")

    for idx, (entry, source_file, _fields) in enumerate(pending):
        if not destinations:
            tracks_to_import_count += 1
            continue
        target_path = destinations[idx]
        target_exists = False
        same_as_source = False
        try:
            target_exists = target_path.exists()
            same_as_source = target_path.resolve(strict=False) == source_file.resolve(strict=False)
        except Exception:
            target_exists = False
            same_as_source = False
        target_conflict = bool(target_exists and not same_as_source)
        if target_conflict:
            conflict_count += 1
        else:
            tracks_to_import_count += 1
        if same_as_source:
            already_imported_count += 1
        target_text = str(target_path)
        unresolved = bool(_UNRESOLVED_TEMPLATE_TOKEN_RE.search(target_text))
        if unresolved:
            unresolved_paths += 1
        uses_release_id = bool(
            representative_release_id
            and release_group_id
            and representative_release_id != release_group_id
            and representative_release_id in target_text
        )
        if uses_release_id:
            release_id_path_warnings += 1
        entry.update({
            "target_filename": target_path.name,
            "target_path": target_text,
            "target_exists": target_exists,
            "target_conflict": target_conflict,
            "already_imported": same_as_source,
            "same_as_source": same_as_source,
            "unresolved_placeholder": unresolved,
            "uses_release_id_in_path": uses_release_id,
        })

    if track_mapping and not tracks_to_import_count:
        blocked.append("no verified local tracks selected for import")
    if conflict_count:
        if tracks_to_import_count > 0:
            warnings.append(f"{conflict_count} target file conflict(s) will stay in review")
        else:
            blocked.append(f"{conflict_count} target file(s) already exist")
    if unresolved_paths:
        blocked.append(f"{unresolved_paths} target path(s) contain unresolved placeholders")
    if release_id_path_warnings:
        # Beets' own `paths:` config names the folder; using the release ID
        # there is the operator's choice, so it is reported, not refused.
        warnings.append("Beets' path format puts the release ID, not the Release Group ID, in the target path")
    if not source_files and trusted_folder_path:
        warnings.append("No source audio files found for preview")
    if unmatched_extra_count:
        warnings.append(
            f"{unmatched_extra_count} unmatched local file(s) will stay in review"
        )
    if rejected_cleanup_count:
        warnings.append(
            f"{rejected_cleanup_count} rejected local file(s) are ready for cleanup"
        )
    if missing_album_track_count:
        warnings.append(
            f"{missing_album_track_count} album track(s) are missing and can be acquired later"
        )

    # Keep reasons stable and compact.
    blocked_unique = list(dict.fromkeys(reason for reason in blocked if reason))
    warnings_unique = list(dict.fromkeys(reason for reason in warnings if reason))
    safe = not blocked_unique
    cleanup_required_count = (unmatched_extra_count + rejected_cleanup_count) if track_mapping and not tracks_to_import_count else 0
    if safe and tracks_to_import_count > 0:
        next_action = "import"
    elif cleanup_required_count and not conflict_count and not target_folder_conflict:
        next_action = "verify_or_cleanup_unmatched"
    elif conflict_count or target_folder_conflict:
        next_action = "resolve_conflict"
    else:
        next_action = "blocked"
    return {
        "ok": True,
        "safe": safe,
        "status": "safe" if safe else "blocked",
        "next_action": next_action,
        "cleanup_required_count": cleanup_required_count,
        "blocked_reasons": blocked_unique,
        "warnings": warnings_unique,
        "path_template": _s(destination.get("path_format")) if album_path is not None else "",
        # "beets": album_path and track target paths are where Beets will
        # write; "unavailable": no path is shown (see destination_reasons).
        "destination_source": "beets" if album_path is not None else "unavailable",
        "destination_reasons": [_s(r) for r in destination.get("reasons") or []],
        "release_group_id": release_group_id,
        "representative_release_id": representative_release_id,
        "artist_folder": artist_folder,
        "album_folder": album_folder,
        "album_path": str(album_path) if album_path is not None else "",
        "album_folder_uses_release_group_id": bool(
            release_group_id and release_group_id in album_folder
        ),
        "target_folder_exists": target_folder_exists,
        "target_folder_conflict": target_folder_conflict,
        "existing_folder_reuse": bool(target_folder_exists and not target_folder_conflict),
        "already_imported_count": already_imported_count,
        "conflict_count": conflict_count,
        "real_conflict_count": conflict_count,
        "placeholder_warning_count": unresolved_paths,
        "release_id_path_warning_count": release_id_path_warnings,
        "source_file_count": len(source_files),
        "track_count": tracks_to_import_count,
        "tracks_to_import_count": tracks_to_import_count,
        "unmatched_extra_count": unmatched_extra_count,
        "rejected_cleanup_count": rejected_cleanup_count,
        "missing_album_track_count": missing_album_track_count,
        "tracks": tracks,
    }


def _import_review_confidence_score(value: Any) -> Optional[float]:
    if isinstance(value, str):
        text = value.strip().rstrip("%")
        if not text:
            return None
        try:
            score = float(text)
        except Exception:
            return None
    else:
        try:
            score = float(value)
        except Exception:
            return None
    if not math.isfinite(score) or score < 0:
        return None
    return score / 100.0 if score > 1 else score


def _import_review_auto_state() -> Dict[str, Any]:
    try:
        if _IMPORT_REVIEW_AUTO_IMPORTS_FILE.exists():
            data = json.loads(_IMPORT_REVIEW_AUTO_IMPORTS_FILE.read_text())
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _write_import_review_auto_state(state: Dict[str, Any]) -> None:
    try:
        _IMPORT_REVIEW_AUTO_IMPORTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _IMPORT_REVIEW_AUTO_IMPORTS_FILE.write_text(json.dumps(state, indent=2))
    except Exception:
        pass


def _import_review_auto_update(key: str, **updates) -> None:
    if not key:
        return
    with _import_review_auto_lock:
        state = _import_review_auto_state()
        entry = dict(state.get(key) or {})
        entry.update(updates)
        entry["updated_at"] = time.time()
        state[key] = entry
        _write_import_review_auto_state(state)


def _import_review_auto_key(payload: Dict[str, Any], selected_files: List[Path],
                            release_group_id: str, representative_release_id: str) -> str:
    basis = {
        "version": 1,
        "review_item_id": _review_path_text(payload.get("review_item_id")),
        "path": _review_path_text(payload.get("path")),
        "release_group_id": release_group_id,
        "representative_release_id": representative_release_id,
        "selected_files": sorted(str(path.resolve(strict=False)) for path in selected_files),
    }
    raw = json.dumps(basis, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def evaluate_import_eligibility(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Single backend gate for Import Review auto-enqueue decisions."""
    payload = payload or {}
    selected_match = payload.get("selected_match") if isinstance(payload.get("selected_match"), dict) else {}
    folder_path = _s(payload.get("path"))  # literal paths (#565)
    if not folder_path.strip():
        folder_path = ""
    review_item_id = _s(payload.get("review_item_id"))
    release_group_id = _extract_mb_uuid(
        _s(payload.get("mb_releasegroupid") or payload.get("release_group_id") or selected_match.get("release_group_id"))
    )
    representative_release_id = _extract_mb_uuid(
        _s(payload.get("mb_albumid") or payload.get("representative_release_id") or selected_match.get("representative_release_id"))
    )
    track_mapping = payload.get("track_mapping") if isinstance(payload.get("track_mapping"), list) else []
    confidence = _import_review_confidence_score(
        payload.get("confidence_score", selected_match.get("confidence_score"))
    )
    selected_files = _import_review_selected_source_files(
        folder_path,
        payload.get("selected_source_files") if isinstance(payload.get("selected_source_files"), list) else [],
        track_mapping,
    )
    identity_invalid = bool(
        payload.get("identity_validated") is False
        or selected_match.get("identity_validated") is False
    )
    candidate_identity_error = _s(
        payload.get("candidate_identity_error") or selected_match.get("candidate_identity_error")
    ).strip()
    # #596: auto-enqueue needs proven identity (artist gate passed or the
    # AcoustID shortcut), the same rule as Import All (#584). Unresolved
    # (None) goes to manual review; a manual import stays allowed.
    identity_proven = not identity_invalid and (
        payload.get("identity_validated") is True or selected_match.get("identity_validated") is True)

    blockers: List[str] = []
    warnings: List[str] = []
    if not folder_path:
        blockers.append("source path missing")
    elif _pending_review_is_quality_upgrade(folder_path):
        blockers.append(QUALITY_UPGRADE_INFORMATIONAL["error"])
    elif not Path(folder_path).exists():
        blockers.append("source path not found")
    if review_item_id and not _pending_review_matches(folder_path, review_item_id):
        blockers.append("review item does not match source folder")
    if not release_group_id or not _MB_UUID_RE.match(release_group_id):
        blockers.append("Release Group ID missing or invalid")
    if not representative_release_id or not _MB_UUID_RE.match(representative_release_id):
        blockers.append("representative release ID missing or invalid")
    if identity_invalid:
        blockers.append(
            candidate_identity_error
            or "Representative Release ID rejected: it does not belong to selected Release Group"
        )
    elif not identity_proven:
        blockers.append("Artist identity unresolved: the folder artist could not be compared with the release")
    if confidence is None or confidence < IMPORT_REVIEW_AUTO_IMPORT_CONFIDENCE_THRESHOLD:
        blockers.append("confidence below 60% auto-import threshold")
    if selected_match.get("preflight_status") and selected_match.get("preflight_status") != "passed":
        blockers.append("track preflight is not passed")
    # ARCH-002: the canonical album decision is authoritative. The confidence
    # threshold above may only narrow it -- a candidate the canonical
    # evaluator refused (matching_decision.action_allowed=False, surfaced by
    # _import_review_build_revalidated_match as is_importable=False) must never
    # be auto-enqueued because a separate confidence number cleared 60%.
    canonical_decision = (
        selected_match.get("matching_decision") if isinstance(selected_match.get("matching_decision"), dict) else {}
    )
    if (
        selected_match.get("matching_decision_blocks_import")
        or (canonical_decision and not canonical_decision.get("action_allowed", False))
    ):
        blockers.append("canonical matching decision requires review")
    elif selected_match.get("is_importable") is False:
        blockers.append("revalidated match is not importable")
    if not selected_files:
        blockers.append("no verified local tracks selected for import")

    preview_payload = {
        "path": folder_path,
        "release_group_id": release_group_id,
        "representative_release_id": representative_release_id,
        "artist": payload.get("artist") or selected_match.get("artist") or "",
        "album": payload.get("album") or selected_match.get("album") or "",
        "year": payload.get("year") or selected_match.get("year") or "",
        "existing_album_id": payload.get("existing_album_id") or payload.get("album_id") or 0,
        "track_mapping": track_mapping,
        "selected_source_files": [str(path) for path in selected_files],
        # #584: an unresolved identity (None) stays unresolved, never True.
        "identity_validated": False if identity_invalid else (True if identity_proven else None),
        "candidate_identity_error": candidate_identity_error,
    }
    preview = _cached_import_target_preview(preview_payload)
    if not preview.get("safe"):
        blockers.extend(_s(reason) for reason in (preview.get("blocked_reasons") or []))
    preview_import_count = int(preview.get("tracks_to_import_count") or 0)
    if int(preview.get("real_conflict_count") or 0) > 0:
        blockers.append("real target conflicts exist")
    if preview_import_count < 1:
        blockers.append("no safe verified tracks selected for import")
    if preview_import_count > 0 and preview.get("destination_source") != "beets":
        # Unattended imports need a known target folder (its existing-folder
        # check cannot run otherwise); manual Import with ID stays allowed.
        blockers.append("Beets could not compute the target folder; confirm this import manually")
    if selected_files and preview_import_count != len(selected_files):
        blockers.append("selected file count does not match target preview")
    warnings.extend(_s(reason) for reason in (preview.get("warnings") or []))

    blockers = list(dict.fromkeys(reason for reason in blockers if reason))
    warnings = list(dict.fromkeys(reason for reason in warnings if reason))
    eligible = not blockers
    idempotency_key = _import_review_auto_key(
        payload, selected_files, release_group_id, representative_release_id
    ) if eligible else ""
    return {
        "eligible": eligible,
        "review_item_id": review_item_id,
        "confidence": confidence,
        "identity_verified": bool(release_group_id and representative_release_id),
        "release_group_verified": bool(release_group_id),
        "release_group_id": release_group_id,
        "representative_release_id": representative_release_id,
        "selected_file_paths": [str(path) for path in selected_files],
        "selected_track_count": len(selected_files),
        "unmatched_file_count": int(preview.get("unmatched_extra_count") or 0),
        "missing_release_track_count": int(preview.get("missing_album_track_count") or 0),
        "real_conflict_count": int(preview.get("real_conflict_count") or 0),
        "blocking_reasons": blockers,
        "informational_warnings": warnings,
        "target_preview": preview,
        "idempotency_key": idempotency_key,
    }


@dataclass(frozen=True)
class _FolderImportContext:
    """What one import-with-id job was asked to do. The identity it settles as
    it runs (mb_albumid, selected_releasegroupid) stays in its body and reaches
    each step as arguments."""
    log: list
    cancel_event: Any
    folder_path: str
    ai_suggestion: Dict[str, Any]
    raw_mb_input: str
    input_looks_like_release_group: bool
    queue_review_on_uncertain: bool
    light_confirm: bool
    existing_album_id: int
    wanted_tracks: List[Dict[str, Any]]
    source_is_library: bool
    selected_subset_import: bool
    review_confirmed_fill: bool = False  # see _ReimportContext
    review_row_path: str = ""  # the approved Review row's path: the folder, or one selected file
    selected_source_files: List[Path] = field(default_factory=list)


def _folder_import_parse_ids(raw_mb_albumid: str, raw_mb_releasegroupid: str) -> Tuple[str, str, str, bool]:
    """(raw_mb_input, mb_albumid, selected_releasegroupid, input_looks_like_release_group)."""
    raw_mb_input = raw_mb_albumid or raw_mb_releasegroupid
    mb_albumid = _extract_mb_uuid(raw_mb_input)
    selected_releasegroupid = _extract_mb_uuid(raw_mb_releasegroupid)
    if not selected_releasegroupid and "release-group" in raw_mb_input.casefold():
        selected_releasegroupid = mb_albumid
    # Wave 25 Docker acceptance round: mb_albumid currently holds a
    # release-group UUID rather than a genuine, directly-importable release
    # UUID exactly when selected_releasegroupid ended up equal to it -- either
    # because the caller supplied mb_releasegroupid explicitly with no
    # separate release id (mb_albumid fell back to the release-group value
    # above), or because a release-group URL/ID was pasted into the generic
    # release-id field and detected by the check just above. In both cases
    # the value must be resolved to a representative release before beet
    # import can use it. This flag was referenced below but never assigned,
    # so every real fresh-import call raised NameError -- only surfaced once
    # the real two-service Docker acceptance run exercised this production
    # route end to end.
    input_looks_like_release_group = (
        bool(selected_releasegroupid) and selected_releasegroupid == mb_albumid
    )
    return raw_mb_input, mb_albumid, selected_releasegroupid, input_looks_like_release_group


def _folder_import_carrier_identity(_auth_carrier: Dict[str, Any], raw_mb_releasegroupid: str,
                                    wanted_tracks: List[Dict[str, Any]]) -> Tuple[Any, ...]:
    """(raw_mb_releasegroupid, raw_mb_input, mb_albumid, selected_releasegroupid,
    input_looks_like_release_group, existing_album_id, wanted_tracks) from the carrier alone."""
    # C3: an UNATTENDED auto-insert is bound to the carrier's OWN identity.
    # The client payload only had to pass the divergence check above; the
    # actual target (release group / representative release / existing album
    # / wanted subset) is re-derived here from the carrier record, so a
    # crafted payload can never redirect the authorized insert (e.g. via a
    # bare release UUID in a different release group).
    raw_mb_releasegroupid = _s(_auth_carrier.get("mb_releasegroupid")).strip() or raw_mb_releasegroupid
    raw_mb_albumid = _s(_auth_carrier.get("release_id")).strip() or raw_mb_releasegroupid
    raw_mb_input, mb_albumid, selected_releasegroupid, input_looks_like_release_group = _folder_import_parse_ids(
        raw_mb_albumid, raw_mb_releasegroupid)
    existing_album_id = int(_auth_carrier.get("existing_album_id") or 0)
    wanted_tracks = _normalise_wanted_tracks(
        _auth_carrier.get("expected_tracks")
        or _auth_carrier.get("wanted_tracks") or wanted_tracks)
    return (raw_mb_releasegroupid, raw_mb_input, mb_albumid, selected_releasegroupid,
            input_looks_like_release_group, existing_album_id, wanted_tracks)


def _folder_import_reentry_identity(folder_path: str, existing_album_id: int,
                                    wanted_tracks: List[Dict[str, Any]]) -> Tuple[int, List[Dict[str, Any]]]:
    # F4: a recovery re-entering from Review recovers its STRUCTURED identity
    # from the carrier bound to this folder (never re-derived from the folder
    # name): the existing album and the still-missing tracks, so the single
    # verified track routes through the existing-album missing-track merge
    # instead of importing a second album row. A staged downloads folder lives
    # outside MUSIC_ROOT, so _library_album_ids_for_folder cannot recover this.
    if not existing_album_id or not wanted_tracks:
        try:
            _reentry_carrier = recovery_carrier.load_for_folder(folder_path)
        except Exception:
            _reentry_carrier = None
        if _reentry_carrier and int(_reentry_carrier.get("existing_album_id") or 0):
            if not existing_album_id:
                existing_album_id = int(_reentry_carrier.get("existing_album_id") or 0)
            if not wanted_tracks:
                wanted_tracks = _normalise_wanted_tracks(_reentry_carrier.get("wanted_tracks") or [])
    return existing_album_id, wanted_tracks


def _folder_import_review_and_raise(ctx: _FolderImportContext, mb_albumid: str, selected_releasegroupid: str,
                                    reason: str) -> None:
    log, folder_path, ai_suggestion = ctx.log, ctx.folder_path, ctx.ai_suggestion
    # A provided ID that cannot be imported inside its own Release
    # Group goes to review (D1); it never falls back to a free search.
    if ctx.queue_review_on_uncertain or ctx.light_confirm:
        _queue_folder_for_manual_review(
            folder_path,
            {**(ai_suggestion or {}),
             "mb_albumid": "" if ctx.input_looks_like_release_group else mb_albumid,
             "mb_releasegroupid": selected_releasegroupid,
             "provided_mb_id": ctx.raw_mb_input,
             "album": Path(folder_path).name, "reason": reason},
            reason, log, allow_existing=bool(ctx.existing_album_id or ctx.source_is_library))
    else:
        log.append(f"  Skipped Pending Review (no-review): {reason}")
    raise RuntimeError(f"{reason} No library files were changed.")


def _folder_import_review_payload(ctx: _FolderImportContext, mb_albumid: str, selected_releasegroupid: str,
                                  target_album_id: int, reason: str,
                                  scan_result: Optional[Dict[str, Any]] = None) -> tuple:
    folder_path, ai_suggestion, wanted_tracks = ctx.folder_path, ctx.ai_suggestion, ctx.wanted_tracks
    sug = dict(ai_suggestion or {})
    sug.update({
        "mb_albumid": mb_albumid,
        "mb_url": f"https://musicbrainz.org/release/{mb_albumid}",
        "mb_releasegroupid": selected_releasegroupid,
        "mb_releasegroup_url": (
            f"https://musicbrainz.org/release-group/{selected_releasegroupid}"
            if selected_releasegroupid else ""
        ),
        # PR3/Lane C: mb_valid is ONLY syntactic ("the provided album MBID is a
        # well-formed UUID"); it is NOT a readiness/verified signal. This folder
        # is being queued precisely because the provided ID could not be
        # imported, so a well-formed id must never read downstream as "ready".
        # Readiness is the authoritative deterministic verdict stamped below
        # (slice-1 contract, read by import_review_decision).
        "mb_valid": bool(_MB_UUID_RE.match(_s(mb_albumid).strip().lower())),
        "confidence": "low",
        "albumartist": sug.get("albumartist") or Path(folder_path).parent.name,
        "album": sug.get("album") or Path(folder_path).name,
        "reason": reason,
    })
    pre = None
    try:
        pre = _folder_release_preflight(
            folder_path,
            mb_albumid,
            existing_album_id=target_album_id,
            log=None,
        )
    except Exception:
        pass
    evidence = _ai_match_evidence_packet(
        "missing_track" if (scan_result or {}).get("wanted_tracks") or wanted_tracks else "light_confirm",
        folder_path=folder_path,
        suggestion=sug,
        folder_evidence=_build_folder_evidence(folder_path),
        preflight=pre,
        wanted_tracks=(scan_result or {}).get("wanted_tracks") or wanted_tracks,
        reason=reason,
    )
    # PR3/Lane C: this review payload is built ONLY when a provided ID could not
    # be imported, so stamp the authoritative slice-1 verdict as an explicit
    # refusal. The Review "Ready" bucket is verdict-driven (import_review_decision.
    # pending_ai_auto_import_verdict), so without this an unimportable-but-
    # syntactically-valid id (mb_valid True) would still read as Ready. Reuse the
    # deterministic_decision contract; do not invent a parallel readiness notion.
    if not isinstance(evidence.get("deterministic_decision"), dict):
        evidence["deterministic_decision"] = {
            "auto_import": {"eligible": False, "reasons": ["manual_review_required"]}
        }
    return sug, evidence


def _folder_import_queue_library_review(ctx: _FolderImportContext, mb_albumid: str, selected_releasegroupid: str,
                                        target_album_id: int, reason: str, scan: Dict[str, Any]) -> None:
    log, folder_path = ctx.log, ctx.folder_path
    review_sug, review_evidence = _folder_import_review_payload(
        ctx, mb_albumid, selected_releasegroupid, target_album_id, reason, scan)
    if _queue_folder_for_manual_review(
            folder_path, review_sug, reason, log,
            allow_existing=True, evidence=review_evidence):
        log.append("[import] Library folder needs manual release review; no files were changed.")
    else:
        log.append("[import] Existing library album skipped; no pending item was added.")


def _folder_import_handoff_useful_files(ctx: _FolderImportContext, mb_albumid: str, selected_releasegroupid: str,
                                        target_album_id: int, scan: Dict[str, Any], useful_files: List[Path]) -> None:
    log, folder_path, wanted_tracks = ctx.log, ctx.folder_path, ctx.wanted_tracks
    source_is_library, cancel_event = ctx.source_is_library, ctx.cancel_event
    staged_dir = _stage_selected_audio_files(
        folder_path,
        useful_files,
        scan.get("artist") or Path(folder_path).parent.name,
        scan.get("album") or Path(folder_path).name,
        log,
        force_stage=source_is_library,
        target_tracks=_normalise_wanted_tracks(
            scan.get("wanted_tracks") or wanted_tracks
        ),
    )
    if source_is_library and staged_dir == folder_path:
        raise RuntimeError(
            "Could not stage the still-missing track subset; "
            "refusing to import the existing library folder."
        )
    handoff_tracks = _normalise_wanted_tracks(scan.get("wanted_tracks") or wanted_tracks)
    # F5/F6: the still-missing subset was restaged to a new path; a
    # recovery carrier bound to the original review folder is rebound
    # to it so the merge below (load_for_folder on staged_dir) runs
    # under carrier ownership/audit and reaches IMPORTED/PLEX_SYNCED.
    _recovery_rebind_restaged(folder_path, staged_dir, target_album_id, log)
    log.append(
        f"[import] Existing album detected; importing {len(useful_files)} "
        f"still-missing track(s) into album_id {target_album_id}"
    )
    child_job_id = _start_reimport_disk_job_internal(
        staged_dir,
        mb_albumid,
        albumartist=scan.get("artist") or "",
        existing_album_id=target_album_id,
        wanted_tracks=handoff_tracks,
        skip_import_lock=True,
    )
    log.append(f"[import] Missing-track import job {child_job_id} started; waiting for completion…")
    _wait_for_child_job(child_job_id, log, cancel_event, prefix="import", timeout=1200)
    if not scan.get("unknown_files"):
        _delete_source_if_proven_in_library(folder_path, target_album_id, selected_releasegroupid, log)
    log.append("[import] Existing album merge complete.")


def _folder_import_handoff(ctx: _FolderImportContext, mb_albumid: str, selected_releasegroupid: str,
                           candidate_album_ids: List[int]) -> bool:
    """Handle Beets album-duplicate skips as an existing-album missing-track import."""
    log, folder_path = ctx.log, ctx.folder_path
    existing_album_id, source_is_library = ctx.existing_album_id, ctx.source_is_library
    selected_subset_import = ctx.selected_subset_import
    target_album_id = existing_album_id or (int(candidate_album_ids[0]) if candidate_album_ids else 0)
    if not target_album_id:
        return False

    scan = _source_audio_missing_track_scan(folder_path, target_album_id, mb_albumid, log)
    if not scan.get("ok"):
        return False
    log.append(
        "  Existing album source scan: "
        f"{len(scan.get('useful_files') or [])} still-missing, "
        f"{len(scan.get('duplicate_files') or [])} already-present, "
        f"{len(scan.get('unknown_files') or [])} unknown"
    )
    if source_is_library and scan.get("unknown_files"):
        reason = (
            f"Selected MusicBrainz release did not match this library folder "
            f"({len(scan.get('unknown_files') or [])} file(s) did not map cleanly). "
            "Choose the correct edition/release before tagging."
        )
        _folder_import_queue_library_review(ctx, mb_albumid, selected_releasegroupid, target_album_id, reason, scan)
        return True
    useful_files = [Path(p) for p in (scan.get("useful_files") or [])]
    if useful_files:
        _folder_import_handoff_useful_files(ctx, mb_albumid, selected_releasegroupid, target_album_id, scan,
                                            useful_files)
        return True

    if scan.get("audio_count") and not scan.get("unknown_files"):
        if int(scan.get("missing_count") or 0):
            log.append(
                "[import] Source folder did not contain any tracks that are still "
                "missing from this MusicBrainz release."
            )
        else:
            log.append("[import] Existing album is already complete for this MusicBrainz release.")
        _delete_source_if_proven_in_library(folder_path, target_album_id, selected_releasegroupid, log)
        return True

    if selected_subset_import and not useful_files and scan.get("duplicate_files"):
        # unknown_files counts ANY file in the source folder that
        # wasn't selected for this job — completely unrelated to what
        # was actually requested. Don't let unrelated files block
        # recognizing that the selected file(s) are already present
        # (they showed up as duplicate_files, not useful_files).
        # Unlike the "fully complete" branch above, do not delete the
        # folder here: the unrelated files may still need review.
        log.append(
            "[import] Selected file(s) are already present in the library; "
            "unrelated files remain in the source folder for review."
        )
        return True

    if source_is_library:
        reason = (
            "Selected MusicBrainz release did not match the current library track list. "
            "Choose the correct edition/release before tagging."
        )
        _folder_import_queue_library_review(ctx, mb_albumid, selected_releasegroupid, target_album_id, reason, scan)
        return True

    return False


def _folder_import_library_handoff(ctx: _FolderImportContext, mb_albumid: str, selected_releasegroupid: str) -> bool:
    """A library folder that fails preflight goes through the handoff or is refused.
    True when the handoff finished the job."""
    log, folder_path = ctx.log, ctx.folder_path
    candidate_album_ids = _library_album_ids_for_folder(folder_path)
    if candidate_album_ids:
        try:
            pre = _folder_release_preflight(
                folder_path,
                mb_albumid,
                existing_album_id=int(candidate_album_ids[0]),
                log=log,
            )
        except Exception as ex:
            pre = {"ok": False, "error": str(ex), "matches": 0, "expected": 0}
        log.append(
            "[import] Library source preflight before Beets import: "
            f"{pre.get('matches', 0)}/{pre.get('expected', 0)} "
            "track(s) matched selected MusicBrainz release"
        )
        if not pre.get("ok"):
            if _folder_import_handoff(ctx, mb_albumid, selected_releasegroupid,
                                      [int(aid) for aid in candidate_album_ids]):
                return True
            raise RuntimeError(
                "Selected MusicBrainz release does not match this library folder; "
                "refusing to run beet import against existing library files."
            )
    return False


def _folder_import_recovery_handoff(ctx: _FolderImportContext, mb_albumid: str, selected_releasegroupid: str) -> bool:
    # F4/F5: a recovery re-entering from Review is a staged downloads folder
    # (not a library folder, so the source_is_library handoff above does not
    # fire) that carries a carrier naming the existing album. Route it through
    # the existing-album missing-track merge so the verified track is MERGED
    # onto that album under carrier ownership/audit, instead of importing a
    # second album row via the generic confirmed-import path below.
    folder_path, existing_album_id = ctx.folder_path, ctx.existing_album_id
    if ctx.review_confirmed_fill:
        # An approved missing-track Review row: the same existing-album fill as
        # Repair with ID, never a second, one-track album.
        file_row = bool(ctx.review_row_path) and ctx.review_row_path != folder_path
        fill_source = folder_path
        if file_row:
            # A file-keyed (singleton) row: fill from a copy of that file alone,
            # never the folder's other loose tracks.
            fill_source = _stage_selected_audio_files(folder_path, ctx.selected_source_files, "", "",
                                                      ctx.log, force_stage=True)
        child_job_id = _start_reimport_disk_job_internal(
            fill_source, mb_albumid, existing_album_id=int(existing_album_id),
            skip_import_lock=True, review_confirmed_fill=True)
        ctx.log.append(f"[import] Adding the approved track to album_id {existing_album_id} "
                       f"(job {child_job_id})…")
        _wait_for_child_job(child_job_id, ctx.log, ctx.cancel_event, prefix="import", timeout=1200)
        if file_row:
            _remove_pending_review_for_path(ctx.review_row_path, ctx.log)
        return True
    try:
        _reentry = recovery_carrier.load_for_folder(folder_path)
    except Exception:
        _reentry = None
    if _reentry and int(_reentry.get("existing_album_id") or 0) == int(existing_album_id):
        return _folder_import_handoff(ctx, mb_albumid, selected_releasegroupid, [int(existing_album_id)])
    return False


def _selected_sources_need_copy(paths: Iterable[Path]) -> bool:
    """F8: True when any selected Review file must stay where it is: a
    preserved torrent source (the shared rule, which fails closed) or a file
    that is not a single-link regular file (a hardlink shares its bytes with a
    seeding torrent; a symlink or an unreadable file is unproven). The partial
    import then copies and never moves or deletes the selected sources."""
    for p in paths:
        if composite_workflows._preserved_torrent_file(str(p)):
            return True
        try:
            st = os.lstat(p)
        except OSError:
            return True
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            return True
    return False


def _folder_import_selected_sources(folder_path: str, payload: Dict[str, Any]) -> Tuple[Any, Any]:
    """(selected source files, None), or (None, the HTTP refusal)."""
    raw_track_mapping = payload.get("track_mapping") if isinstance(payload.get("track_mapping"), list) else []
    selected_source_files = _import_review_selected_source_files(
        folder_path,
        payload.get("selected_source_files") if isinstance(payload.get("selected_source_files"), list) else [],
        raw_track_mapping,
    )
    if raw_track_mapping and any(
        _s((row if isinstance(row, dict) else {}).get("status")).strip().lower()
        in _IMPORT_REVIEW_IMPORTABLE_STATUSES
        for row in raw_track_mapping
    ) and not selected_source_files:
        return None, ({"ok": False, "error": "No verified selected source files were found for import."}, 400)
    return selected_source_files, None


def _folder_import_settle_release_group(ctx: _FolderImportContext, mb_albumid: str,
                                        selected_releasegroupid: str) -> Tuple[Dict[str, Any], str, str]:
    """(MusicBrainz identity, its Release Group, the selected Release Group); a mismatch goes to review."""
    log = ctx.log
    mb_identity = _fetch_mb_release_tracklist(mb_albumid, log)
    if not mb_identity.get("ok"):
        raise RuntimeError(
            "The selected MusicBrainz release could not be loaded. "
            "Import was not started."
        )
    resolved_releasegroupid = _s(mb_identity.get("release_group") or "").strip().lower()
    if selected_releasegroupid and resolved_releasegroupid and selected_releasegroupid != resolved_releasegroupid:
        _folder_import_review_and_raise(
            ctx, mb_albumid, selected_releasegroupid,
            f"MusicBrainz release {mb_albumid} is in release group {resolved_releasegroupid}, "
            f"not the selected release group {selected_releasegroupid}; it was not imported.")
    if resolved_releasegroupid and not selected_releasegroupid:
        selected_releasegroupid = resolved_releasegroupid
    if not selected_releasegroupid:
        _folder_import_review_and_raise(
            ctx, mb_albumid, selected_releasegroupid,
            f"The Release Group of MusicBrainz release {mb_albumid} is unknown, so the "
            "import could not be verified; it was not imported.")
    return mb_identity, resolved_releasegroupid, selected_releasegroupid


def _folder_import_log_native_diagnostics(log: list, ex: Exception) -> None:
    # Round 4 (found while adding this very diagnostics feature):
    # BeetsClient._request() raises BeetsError/BeetsUnavailableError
    # for every non-2xx response (standard urllib behavior) -- it
    # never returns a plain {"ok": False, ...} dict for those, so a
    # `if not apply_res.get("ok")` check here would be dead code for
    # every real rejection this route can produce (Plan/Apply both
    # respond 400/409 on failure, never 200 with ok:false). The
    # exception itself is the only thing that ever reaches this line,
    # and its own .diagnostics attribute (populated by _request() from
    # the agent's error JSON) is what carries the real native Beets
    # stdout/stderr -- surfaced into this job's own log here so it is
    # visible to whoever is debugging a real failure, including the
    # Docker acceptance script's own [FAIL] report.
    diag = getattr(ex, "diagnostics", None) or {}
    if diag.get("returncode") is not None:
        log.append(f"[import] Native Beets exit code: {diag['returncode']}")
    if diag.get("stdout_excerpt"):
        log.append(f"[import] Native Beets stdout: {diag['stdout_excerpt']}")
    if diag.get("stderr_excerpt"):
        log.append(f"[import] Native Beets stderr: {diag['stderr_excerpt']}")


def _folder_import_refuse_failed_apply(ctx: _FolderImportContext, apply_res: Dict[str, Any], mb_albumid: str,
                                       selected_releasegroupid: str) -> None:
    log, folder_path = ctx.log, ctx.folder_path
    reason = apply_res.get("error") or "Beets import failed."
    kept_ids = apply_res.get("album_ids") or []
    if kept_ids:
        # Verification failed after Beets imported: keep the rows (a
        # removal goes through preview/approve) and send the folder to review.
        # #455 (QA finding B): this is the primary folder-import apply path,
        # parallel to _reimport_refuse_failed_import. In MOVE mode the source is
        # now empty, so the Review row MUST be stamped with a terminal
        # import_failure_code or it is auto-pruned ("no audio" == resolved) on
        # the next queue load -- orphaning the unconfirmed library album with no
        # Review row. Coerce the engine code to a terminal one (handles the
        # engine's non-terminal ``resource_busy`` returned with album_ids).
        reason = (f"{reason} Album_id {', '.join(str(i) for i in kept_ids)} "
                  "was left in the library for review.")
        _queue_folder_for_manual_review(
            folder_path, {"mb_albumid": mb_albumid, "mb_valid": True, "confidence": "low",
                          "kept_album_ids": kept_ids, "reason": reason},
            reason, log, allow_existing=True,
            evidence={"import_failure_code": _terminal_failure_code_for_kept_album(apply_res.get("code"))})
    elif apply_res.get("code") == "not_imported":
        # #813: Beets skipped the whole folder as a duplicate -- the release is
        # already in the library. Say that plainly (no new row was inserted)
        # instead of the ambiguous "no confident match, or already in library".
        if _s(apply_res.get("skip_reason")).strip().lower() == "duplicate":
            # _folder_import_review_and_raise raises; no new row was inserted
            # (duplicate_action=skip), so the library is unchanged.
            _folder_import_review_and_raise(
                ctx, mb_albumid, selected_releasegroupid,
                f"This release is already in your library; nothing was imported. "
                f"(MusicBrainz release {mb_albumid}, release group {selected_releasegroupid}.)")
        # #829: the specific guard that refused the pinned match (plugin
        # ``skip_detail``), so the job log says exactly why rather than only the
        # generic "no confident match". Observability only -- outcome unchanged.
        skip_detail = _s(apply_res.get("skip_detail")).strip()
        if (_s(apply_res.get("skip_reason")).strip().lower() == "no_candidates"
                and beets_metadata_source_loaded() is False):
            # Q1b-D03: the pinned lookup found nothing because Beets has no
            # metadata source at all -- say that, not "no confident match".
            skip_detail = NO_METADATA_SOURCE_REASON.rstrip(".")
        detail_suffix = f" Detail: {skip_detail}." if skip_detail else ""
        if skip_detail:
            log.append(f"[import] Pinned match was not accepted: {skip_detail}")
        _folder_import_review_and_raise(
            ctx, mb_albumid, selected_releasegroupid,
            f"Beets could not confidently match this source to MusicBrainz release "
            f"{mb_albumid} (release group {selected_releasegroupid}): {reason}{detail_suffix}")
    raise RuntimeError(reason)


_APP_STAGING_SIDECARS = frozenset({KEPT_STAGING_MARKER, RECOVERY_ORIGINAL_NAMES_SIDECAR})


def _is_app_staging_folder(folder: Path) -> bool:
    """#554: ``folder`` is a real (non-symlink) top-level folder of the app's
    recovery staging root, where only the app writes those sidecars."""
    root = recovery_service._staging_root()
    return bool(root) and not os.path.islink(folder) and os.path.realpath(os.path.dirname(os.path.normpath(str(folder)))) == root


def _folder_import_clean_source(log: list, source_folder_path: str, album_ids: List[int], selected_subset_import: bool,
                                partial_remaining_audio: List[Path]) -> None:
    # ── Move orphaned artwork to canonical album folder, then remove source ──
    # After beet move, audio files are at the library path.  Any image files
    # (cover.jpg, folder.jpg, Artwork/ …) left in the source folder are moved
    # to the same canonical folder.  The source is then removed only when it
    # contains no unknown (non-image) files.
    src_dir = Path(source_folder_path)
    try:
        if src_dir.is_dir():
            if selected_subset_import and partial_remaining_audio:
                log.append(
                    f"  [cleanup] Source folder kept: {len(partial_remaining_audio)} unmatched audio file(s) awaiting review."
                )
            else:
                # Move artwork to the canonical album folder before cleanup
                _move_artwork_to_target(src_dir, list(album_ids), log)
                # Walk remaining files; skip directories (already handled above)
                remaining_files = [f for f in src_dir.rglob("*") if f.is_file()]
                markers = [f for f in remaining_files if f.name == APP_DOWNLOAD_MARKER and app_download_marker_valid(f.parent)]
                if _is_app_staging_folder(src_dir):  # #554: the app's own retry marker and names sidecar
                    markers += [f for f in remaining_files if f.parent == src_dir and f.name in _APP_STAGING_SIDECARS]
                unknown = [f for f in remaining_files if f.suffix.lower() not in _ART_EXTS and f not in markers]
                if unknown:
                    log.append(
                        f"  [cleanup] {len(unknown)} unknown file(s) in source — not removing: "
                        + ", ".join(f.name for f in unknown[:5])
                    )
                else:
                    # Only residual art files (already moved) or empty — safe to remove.
                    # Wave 25 round (independent review): folder_cleanup_v1's Plan
                    # reads payload["source"]/["source_folder"] and
                    # action in {"remove_empty_source","remove_empty",
                    # "safe_rename","rename_folder","merge_source_files","merge"}
                    # -- the previous {"path": ..., "action": "delete"}
                    # payload matched none of that, so Plan always
                    # returned {"ok": False, "error": "source folder
                    # required"} and this source folder was never
                    # actually removed (silently caught by the outer
                    # except below, logged as "cleanup skipped").
                    # remove_empty is the correct action: Apply only
                    # rmdir()s if the directory is verified truly empty,
                    # failing closed (not raising) otherwise.
                    for marker in markers:  # the app's own ownership proof, not content
                        # F6: a regular file only, re-checked right before the
                        # delete; anything else stays and keeps the folder.
                        if stat.S_ISREG(os.lstat(marker).st_mode):
                            composite_workflows.delete_file(str(marker))
                    p_cl = composite_workflows.plan_folder_cleanup({"source": str(src_dir), "action": "remove_empty"})
                    if not p_cl.get("ok") or not p_cl.get("operation_id"):
                        raise RuntimeError(p_cl.get("error") or f"Engine plan_folder_cleanup failed for {src_dir}")
                    app_cl = composite_workflows.apply_folder_cleanup(p_cl["operation_id"])
                    if not app_cl.get("ok"):
                        raise RuntimeError(app_cl.get("error") or f"Engine apply_folder_cleanup failed for {src_dir}")
                    log.append(f"  [cleanup] Source folder removed: {src_dir.name}")
    except Exception as ex:
        log.append(f"  (source folder cleanup skipped: {ex})")


def _folder_import_dedupe_artist_folders(log: list, music_root: str, album_ids: List[int]) -> None:
    try:
        for aid in album_ids:
            album_obj = lib.get_album(int(aid))
            if album_obj:
                _auto_merge_case_duplicate_artist_folder(
                    music_root, _s(getattr(album_obj, "albumartist", "") or ""), log,
                )
    except Exception as ex:
        log.append(f"  [auto-dedup] artist-folder check skipped: {ex}")


def _folder_import_record_ai_history(log: list, folder_path: str, ai_suggestion: Dict[str, Any],
                                     ai_confidence_label: str, mb_albumid: str, selected_releasegroupid: str) -> None:
    # History records a suggestion only when it named what Beets imported
    # (verified above): an operator's override or a bare origin is not a match.
    if _ai_suggestion_names_import(ai_suggestion, mb_albumid, selected_releasegroupid):
        try:
            _record_ai_match(folder_path, {
                **ai_suggestion,
                "mb_albumid": mb_albumid,
                "mb_releasegroupid": selected_releasegroupid,
                "mb_url": f"https://musicbrainz.org/release/{mb_albumid}",
                "confidence": ai_confidence_label,
            })
        except Exception as ex:
            log.append(f"  [history] AI match history was not updated ({type(ex).__name__}).")


def _folder_import_in_slot(do: Callable[..., Any], log: list, cancel_event: Any, *, folder_path: str,
                           selected_source_files: List[Path], auto_import_idempotency_key: str,
                           review_item_id: str) -> Any:
    """Run the job body in the import slot, keeping the auto-import state current."""
    log.append("[import] Queued — waiting for import worker slot…")
    with _IMPORT_JOB_LOCK:
        try:
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("cancelled")
            if auto_import_idempotency_key:
                _import_review_auto_update(
                    auto_import_idempotency_key,
                    status="running",
                    review_item_id=review_item_id,
                    path=folder_path,
                )
            log.append(f"[import] Import slot acquired — starting… selected_files={len(selected_source_files)}")
            # The slot, held durably: one import at a time across processes.
            with job_contract.held("import-slot", log=log, cancel_event=cancel_event):
                # #556: a recovery's staged folder is not restaged under this import.
                with recovery_service.staging_reservation(folder_path, log):
                    result = do(log, cancel_event)
            if auto_import_idempotency_key:
                _import_review_auto_update(
                    auto_import_idempotency_key,
                    status="completed",
                    completed_at=time.time(),
                )
            return result
        except Exception as ex:
            reason = str(ex)
            if auto_import_idempotency_key:
                if _is_music_format_policy_handled_error(reason):
                    outcome = _finalize_pending_review_format_policy_rejection(
                        folder_path,
                        reason,
                        idempotency_key=auto_import_idempotency_key,
                        log=log,
                    )
                    _import_review_auto_update(
                        auto_import_idempotency_key,
                        status=outcome.get("status"),
                        error=outcome.get("note"),
                    )
                else:
                    _import_review_auto_update(auto_import_idempotency_key, status="failed", error=reason)
                    _mark_pending_review_status(
                        folder_path,
                        "auto_enqueue_failed",
                        reason,
                        idempotency_key=auto_import_idempotency_key,
                    )
            raise


# Service behind POST /api/folders/import-with-id (ARCH-001): request-free,
# returns (json_body, http_status); the route and in-process callers share it.
def _multi_disc_part_refusal(folder: Path) -> Optional[Dict[str, Any]]:
    """#894 QA F4: Import with ID on ONE disc ("Album/CD1") while the other
    discs or media of the release sit beside it would split the release.
    When the parent folder is a verified multi-disc album (the same layout
    and tag checks as Stage 1), the answer names that folder to import
    instead (``conflict: multi_disc_part``, ``unit_path``); otherwise the
    relationship is ambiguous and the folder stays in Review
    (``mixed_editions`` or the parent's own conflict). None when ``folder``
    has no sibling parts."""
    siblings = sibling_media_folders(folder)
    if not siblings:
        return None
    parent = folder.parent
    parent_layout: Optional[Dict[str, Any]] = {"conflict": "mixed_editions", "reason": SIBLING_MEDIA_REASON}
    _ok, parent_error = _resolve_import_review_source_path(str(parent), allow_music=True, expected_type="dir")
    parent_dir = None if parent_error else _contained_real_dir(parent)
    if parent_dir is not None:
        parent_layout = folder_edition_layout(str(parent_dir))
    if parent_dir is not None and parent_layout is None:
        return {"ok": False, "conflict": "multi_disc_part", "unit_path": str(parent_dir),
                "edition_parts": [str(folder), *siblings][:50],
                "error": (f"This folder is one disc of a multi-disc album. Import the album folder "
                          f"{parent_dir.name} instead, so Beets keeps the discs together as one album.")}
    return {"ok": False, "conflict": str(parent_layout.get("conflict") or "mixed_editions"),
            "edition_parts": [str(folder), *siblings][:50],
            "error": (f"{SIBLING_MEDIA_REASON} It is kept in Review. "
                      + (str(parent_layout.get("reason") or "") if parent_dir is not None else "")).strip()}


def start_folder_import_with_id(payload_in: Dict[str, Any], *, human_review: bool = False) -> Tuple[Any, int]:
    """Import a folder as a confirmed MusicBrainz Release with Beets' own
    importer (beet import -q --search-id). Beets applies the Release and
    places the files; a source Beets would not confidently match is skipped
    and goes to review. Web Manager does not retag afterwards (ARCH-024).
    Body: {
      "path": "/data/torrents/music/...",
      "mb_albumid": "representative-release-uuid",
      "mb_releasegroupid": "canonical-release-group-uuid"
    }
    """
    payload    = payload_in if isinstance(payload_in, dict) else {}
    folder_path   = _review_path_text(payload.get("path"))
    raw_mb_albumid = _s(payload.get("mb_albumid") or payload.get("mbid")).strip()
    raw_mb_releasegroupid = _s(
        payload.get("mb_releasegroupid")
        or payload.get("release_group")
        or payload.get("release_group_id")
    ).strip()
    raw_mb_input, mb_albumid, selected_releasegroupid, input_looks_like_release_group = _folder_import_parse_ids(
        raw_mb_albumid, raw_mb_releasegroupid)
    raw_ai_suggestion = payload.get("ai_suggestion")   # optional: a proposed identity and its origin
    use_move      = bool(payload.get("move", False))
    # Wave 25 Round 4: test-only pass-through for the dedicated Docker
    # acceptance crash/resume scenario. Inert in every real deployment --
    # the engine only honors it when its OWN container was booted with
    # BEETS_ACCEPTANCE_MODE=1 (see beets_control_agent.ACCEPTANCE_MODE),
    # which no production compose file ever sets, regardless of what any
    # caller of this route sends.
    acceptance_failpoint = _s(payload.get("_acceptance_failpoint")).strip() or None
    try:
        existing_album_id = int(payload.get("existing_album_id") or payload.get("album_id") or 0)
    except Exception:
        existing_album_id = 0
    queue_review_on_uncertain = payload.get("queue_review", True) is not False
    light_confirm = bool(payload.get("light_confirm"))
    auto_import = bool(payload.get("auto_import"))
    review_item_id = _s(payload.get("review_item_id")).strip()
    auto_import_idempotency_key = _s(payload.get("auto_import_idempotency_key")).strip()
    trigger_plex_refresh_after = bool(payload.get("trigger_plex"))
    trigger_plex_context = _s(payload.get("trigger_plex_context") or payload.get("plex_context") or payload.get("workflow") or "").strip().casefold()
    wanted_tracks = _normalise_wanted_tracks(
        payload.get("wanted_tracks") or payload.get("missing_tracks") or [])
    replace_existing_item_ids = _import_positive_item_ids(payload.get("replace_existing_item_ids"))
    if not folder_path:
        return {"ok": False, "error": "path required"}, 400
    # Wave 25 Docker acceptance round (found only by actually exercising
    # this real production route against the documented two-service
    # deployment): requiring local existence made _resolve_import_review_source_path
    # call candidate.exists()/is_symlink() against a path this process (the
    # web-manager container) has no filesystem visibility into at all --
    # docker-compose.yml/docker-compose.full.yml mount ONLY
    # /web-manager-data into beets-web-manager, by design (the engine
    # container owns /data/media/music and /data/torrents). Every real
    # import-with-id call was therefore guaranteed to fail with "Source
    # path does not exist", 404, regardless of whether the folder was
    # genuinely there -- the frontend calls this route directly
    # (api/client.ts), so this broke the confirm-and-import workflow
    # entirely in the real, security-hardened deployment topology, not
    # just some rare edge case. Root-containment (a pure string
    # comparison, no filesystem access) is still checked here and remains
    # a real, fast, meaningful rejection of an out-of-bounds path.
    # Existence and symlink-safety are the engine's job -- it has the
    # actual mount -- and create_import_folder_plan() below already does
    # real, disk-backed root-containment + symlink-component checks with
    # a real fail-closed existence requirement of its own.
    trusted_folder, folder_error = _resolve_import_review_source_path(
        folder_path,
        allow_music=True,
        expected_type="dir",
        require_exists=False,
    )
    if folder_error or trusted_folder is None:
        return {"ok": False, "error": folder_error or "Source path is not allowed."}, 400
    folder_path = str(trusted_folder)
    # A quality-upgrade Review row is informational: replacing the library
    # album is not available yet, so no import may start from its folder.
    if _pending_review_is_quality_upgrade(folder_path):
        return dict(QUALITY_UPGRADE_INFORMATIONAL), 409
    # ARCH-030 Step 4: an UNATTENDED recovery auto-insert is marked by
    # recovery_carrier_id (set by the advancer; a human Review confirm never
    # sends it). The ONLY authorization to auto-insert the staged files is the
    # matching contract's action_allowed=True, consumed from the carrier's
    # server-side matching_decision -- never recomputed here. action_allowed!=True
    # refuses synchronously, before any job starts or any file is touched, and
    # keeps the carrier in manual review with the contract's reason.
    _recovery_auto_insert_id = _s(payload.get("recovery_carrier_id")).strip()
    if _recovery_auto_insert_id:
        _gate = _recovery_auto_insert_authorized(
            folder_path, _recovery_auto_insert_id,
            client_releasegroupid=selected_releasegroupid or raw_mb_releasegroupid,
            client_existing_album_id=existing_album_id)
        if not _gate.get("ok"):
            return {"ok": False,
                    "error": _gate.get("reason") or "recovery auto-insert not authorized",
                    "code": _gate.get("code") or "recovery_action_not_allowed"}, 409
        (raw_mb_releasegroupid, raw_mb_input, mb_albumid, selected_releasegroupid,
         input_looks_like_release_group, existing_album_id, wanted_tracks) = _folder_import_carrier_identity(
            _gate.get("carrier") or {}, raw_mb_releasegroupid, wanted_tracks)
    # F16: the caller (the Review page, or the auto-import replaying a stored
    # suggestion) proposes an identity; its evidence is never kept. The review
    # paths below queue only this, and revalidation recomputes the evidence.
    ai_suggestion = {**_client_review_suggestion(raw_ai_suggestion),
                     **_client_review_origin(raw_ai_suggestion, folder_path)}
    raw_confidence = _s(raw_ai_suggestion.get("confidence")).strip().lower() \
        if isinstance(raw_ai_suggestion, dict) else ""
    ai_confidence_label = raw_confidence if raw_confidence in {"high", "medium", "low"} else ""
    if not raw_mb_input:
        return {
            "ok": False,
            "error": "MusicBrainz release-group ID or representative release ID required",
        }, 400
    if not mb_albumid:
        return {
            "ok": False,
            "error": "Enter a valid MusicBrainz release-group ID or release ID.",
        }, 400

    selected_source_files, selection_refusal = _folder_import_selected_sources(folder_path, payload)
    if selection_refusal:
        return selection_refusal
    selected_subset_import = bool(selected_source_files)
    # #894 N6 / INVARIANT D: the same layout rule as the batch. A whole-folder
    # import of a unit with several editions/media or an ambiguous layout is
    # refused before any job starts (Beets would split or merge it); importing
    # one part folder, or selected files (staged on their own), still works.
    layout_conflict = None
    if not selected_subset_import:
        # Containment again, in a form static analysis recognises, right
        # before the walk (the resolver above already checked it).
        real_folder = _contained_real_dir(folder_path)
        # N-g: never import unchecked. The resolver above already contained
        # the path (a folder this process cannot see is contained too), so
        # None means it changed or the roots disagree: refuse.
        if real_folder is None:
            return {"ok": False, "error": "This folder is not inside an approved import folder, so it was not "
                    "imported.", "conflict": "unverifiable_folder"}, 409
        layout_conflict = folder_edition_layout(str(real_folder))
        if not layout_conflict and real_folder.is_dir():  # a folder not visible here: the engine checks it
            part_refusal = _multi_disc_part_refusal(real_folder)
            if part_refusal:
                return part_refusal, 409
    if layout_conflict:
        hint = ("" if layout_conflict["conflict"] == "unverifiable_folder" else
                " To import one part now, import its own folder or select its files.")
        return {"ok": False, "error": layout_conflict["reason"] + hint, "conflict": layout_conflict["conflict"],
                "edition_parts": layout_conflict["parts"][:50]}, 409
    # The explicit, human-driven Confirm/Import-with-ID path: a person picked
    # this exact Release after Web Manager verified it. NOT an auto-import
    # replay (auto_import) and NOT an unattended recovery auto-insert
    # (recovery_carrier_id). Only this path relaxes Beets' pinned-match bar to
    # medium for a fingerprint-backed release; auto/recovery keep the strong
    # bar unchanged.
    human_confirmed_import = not auto_import and not _recovery_auto_insert_id
    preserve_torrent_source = (_preserve_torrent_source_path(folder_path)
                               or _review_row_is_torrent_source(folder_path))
    if not existing_album_id:
        try:
            existing_ids = _library_album_ids_for_folder(folder_path)
            if len(existing_ids) == 1:
                existing_album_id = int(existing_ids[0])
        except Exception:
            existing_album_id = 0
    existing_album_id, wanted_tracks = _folder_import_reentry_identity(folder_path, existing_album_id, wanted_tracks)
    # Confirming a missing-track Review row: the track fills the stored album.
    review_confirmed_fill = False
    review_row_path = folder_path
    if human_review and human_confirmed_import:  # the HTTP route only
        review_album_id = _pending_review_missing_track_album_id(folder_path)
        if not review_album_id and len(selected_source_files) == 1:
            # A singleton Review row (#983) is stored under its file, not the folder.
            review_row_path = str(selected_source_files[0])
            review_album_id = _pending_review_missing_track_album_id(review_row_path)
        if review_album_id and existing_album_id in (0, review_album_id):
            existing_album_id, review_confirmed_fill = review_album_id, True

    def _do(log, cancel_event=None):
        nonlocal mb_albumid, selected_releasegroupid
        music_root = str(MUSIC_ROOT)
        source_folder_path = folder_path
        import_folder_path = folder_path
        # Wave 25 Docker acceptance round (second NameError found by the same
        # real fresh-import scenario, after fixing input_looks_like_release_group
        # above): source_is_library is referenced extensively below (library-
        # source validation, rollback, and messaging branches) but was never
        # assigned anywhere in this function either. True when the caller is
        # re-tagging/re-validating a folder that is already inside the music
        # library, as opposed to importing from staging/downloads.
        source_is_library = _path_is_under(Path(folder_path), Path(music_root))
        ctx = _FolderImportContext(
            log=log, cancel_event=cancel_event, folder_path=folder_path, ai_suggestion=ai_suggestion,
            raw_mb_input=raw_mb_input, input_looks_like_release_group=input_looks_like_release_group,
            queue_review_on_uncertain=queue_review_on_uncertain, light_confirm=light_confirm,
            existing_album_id=existing_album_id, wanted_tracks=wanted_tracks,
            source_is_library=source_is_library, selected_subset_import=selected_subset_import,
            review_confirmed_fill=review_confirmed_fill, review_row_path=review_row_path,
            selected_source_files=list(selected_source_files))

        def _review_and_raise(reason: str) -> None:
            _folder_import_review_and_raise(ctx, mb_albumid, selected_releasegroupid, reason)

        if input_looks_like_release_group:
            log_start = len(log)
            resolved_release = _resolve_album_release_for_import(
                # #264: the URL form takes the fail-closed release-group branch
                # directly; a bare UUID could be mistaken for a Release ID.
                f"https://musicbrainz.org/release-group/{selected_releasegroupid}",
                Path(folder_path).parent.name,
                Path(folder_path).name,
                "",
                len(wanted_tracks),
                log,
                source_folder=folder_path,
                existing_album_id=existing_album_id,
            )
            if not resolved_release:
                refusal = " ".join([line.strip() for line in log[log_start:]
                                    if "REFUSED" in line or "rejected by" in line
                                    or "WARN" in line][-3:])
                _review_and_raise(
                    f"Release group {selected_releasegroupid} has no release that matches "
                    f"this folder; it was not imported. {refusal}".strip())
            log.append(
                "[import] Using representative MusicBrainz release "
                f"{resolved_release} for selected release group {selected_releasegroupid}."
            )
            mb_albumid = resolved_release

        if source_is_library:
            if _folder_import_library_handoff(ctx, mb_albumid, selected_releasegroupid):
                _invalidate_lib_cache()
                return

        if existing_album_id and not source_is_library:
            if _folder_import_recovery_handoff(ctx, mb_albumid, selected_releasegroupid):
                _invalidate_lib_cache()
                return

        # ── Step 1: import with specific MB release ID + permissive threshold ──────────

        if preserve_torrent_source and use_move:
            log.append(
                "[torrent] Move requested, but source is under a protected "
                "torrent root; using --copy so qBittorrent source files remain."
            )
        # #567: a moved hardlinked file shares its inode with the other link
        # (e.g. a seeding torrent), so tag writes would rewrite that copy too.
        # #586: checked in copy mode too, so cleanup, artwork moves and the
        # rejected-file rule leave a hardlinked source alone.
        keep_hardlinked_folder = (not selected_subset_import and not preserve_torrent_source
                                  and _has_hardlinked_file(folder_path))
        if keep_hardlinked_folder:
            log.append("[import] A source file is hardlinked; using --copy and keeping the source folder.")
        keep_whole_source = preserve_torrent_source or keep_hardlinked_folder
        # F8: a selected torrent source or hardlinked file is copied and kept.
        keep_selected_sources = selected_subset_import and (
            preserve_torrent_source or _selected_sources_need_copy(selected_source_files))
        if keep_selected_sources:
            log.append("[torrent] A selected file is a protected torrent source or hardlinked; "
                       "using --copy and keeping the source files.")
        if selected_subset_import:
            import_mode = "--copy" if keep_selected_sources else "--move"
        else:
            import_mode = "--copy" if keep_whole_source or not use_move else "--move"
        # The confirmed Release is imported as confirmed: never swapped for
        # another Release (or Release Group) here.
        mb_identity, resolved_releasegroupid, selected_releasegroupid = _folder_import_settle_release_group(
            ctx, mb_albumid, selected_releasegroupid)
        log.append(f"[import] Canonical MusicBrainz release-group ID: {selected_releasegroupid}")
        if selected_subset_import:
            active_selected_source_files = _filter_import_review_selected_audio_files(
                selected_source_files, log, preserve_source=True if keep_selected_sources else None)
            log.append("  [audio] Selected partial-import files passed pre-stage audio validation.")
            import_folder_path = _stage_selected_audio_files(
                folder_path,
                active_selected_source_files,
                _s(mb_identity.get("artist")),
                _s(mb_identity.get("title")),
                log,
                target_tracks=wanted_tracks,
            )
        else:
            _validate_import_source_audio(folder_path, log, reject_downloads=True,
                                          preserve_source=keep_whole_source)
        log.append(f"[1/2] Importing '{Path(folder_path).name}' with MB ID {mb_albumid}…")
        import_timeout = _beet_import_timeout(import_folder_path)

        # Wave 25 Round 3: routed through confirmed_import_v1, NOT
        # import_folder_v1/reimport_source_atomic. This workflow's whole
        # premise is a human reviewing and confirming an identity for
        # PREVIOUSLY-UNTAGGED source audio -- reimport_source_atomic's
        # verify_deterministic_identity() gate requires the source's OWN
        # embedded MusicBrainz tags to already match the target, which
        # fresh untagged downloads never have by construction (that gate
        # remains untouched and still correctly protects genuine reimports
        # of already-tagged library content via BeetsClient.reimport_source
        # / POST /imports/reimport). confirmed_import_v1 instead binds
        # authorization to an immutable source manifest digest (re-checked
        # at Apply), this already-resolved concrete Release ID + Release
        # Group, and best-effort track/fingerprint alignment.
        plan_res = composite_workflows.plan_confirmed_import({
            "source_folder": import_folder_path,
            "existing_album_id": existing_album_id,
            "mb_albumid": mb_albumid,
            "mb_releasegroupid": selected_releasegroupid,
            "mb_release_group_resolved": resolved_releasegroupid,
            "mb_tracks": mb_identity.get("tracks") or [],
            # The mode decided above: a preserved torrent source is copied.
            "use_move": import_mode == "--move",
            # A folder already inside the library is imported where it is.
            "in_place": source_is_library and not selected_subset_import,
            "duplicate_action": "keep" if existing_album_id else "skip",
            # Explicit human confirm: let Beets accept this fingerprint-backed
            # pinned Release at the medium bar (operations._pinned_partial_match).
            "human_confirmed": human_confirmed_import,
            # Web Manager's OWN per-file AcoustID evidence (plugin 1.23.0):
            # {source_file: [recording_id]}. The plugin reads this instead of
            # chroma's unreliable in-session _matches when deciding the
            # fingerprint-primary override, so a pinned --search-id import of a
            # divergent-title (e.g. classical) release actually engages live.
            # Only computed/sent on the human path; absent -> strong bar kept.
            # #821: reuse the recording evidence the review item already carries
            # (keyed by the ORIGINAL review folder, which equals import_folder_path
            # for a full-album import; a staged subset simply misses and recomputes)
            # so a human-confirmed Import-with-ID does not fingerprint + look up
            # every file a second time. Only on the human path; byte-for-byte the
            # same map a full recompute would produce.
            "fingerprint_confirmed": (
                _confirmed_recording_evidence(
                    import_folder_path, existing_album_id,
                    cached=_pending_review_confirmed_recordings(folder_path) if review_item_id else None)
                if human_confirmed_import else {}
            ),
            # A deliberate human-confirmed subset holds only some of the
            # Release's tracks; without this Beets caps a missing-track match at
            # medium and skips it. Only on the human path, only for a subset.
            "allow_missing_tracks": human_confirmed_import and selected_subset_import,
        })
        if not plan_res.get("ok"):
            raise RuntimeError(f"Import planning failed: {plan_res.get('error') or 'unknown error'}")
        try:
            apply_res = composite_workflows.apply_confirmed_import(
                plan_res["operation_id"], acceptance_failpoint=acceptance_failpoint,
                timeout=import_timeout + 15.0,
            )
        except (BeetsError, BeetsUnavailableError) as ex:
            _folder_import_log_native_diagnostics(log, ex)
            raise
        if not apply_res.get("ok"):
            _folder_import_refuse_failed_apply(ctx, apply_res, mb_albumid, selected_releasegroupid)
        log.append(f"[import] Beets import completed: {import_folder_path}")
        # Beets applied the confirmed Release (tags, placement, write) and
        # apply_confirmed_import verified exactly one new album with that
        # mb_albumid and the planned Release Group. Web Manager does not retag
        # it (ARCH-024); a verification failure above raised with the rows kept.
        album_ids = [int(apply_res["album_id"])]
        log.append(f"[2/2] Beets imported album_id {album_ids[0]} as release {mb_albumid} "
                   f"(Release Group {apply_res.get('mb_releasegroupid') or '?'}, verified).")
        # History (F9). The existing-album handoff above records through
        # start_reimport_disk instead, so each import adds exactly one row.
        # It fences itself by the transaction id (#893 review F7, N3).
        _record_recent_import_for_album(album_ids[0], log, mb_albumid=mb_albumid,
                                        transaction_id=_s(apply_res.get("operation_id")))

        partial_remaining_audio: List[Path] = []
        scan_errored = False
        if selected_subset_import:
            removed_selected = 0
            music_root_path = Path(music_root).resolve(strict=False)
            for src in active_selected_source_files:
                if keep_selected_sources:
                    log.append(f"  [cleanup] Kept protected source file: {Path(src).name}")
                    continue
                try:
                    resolved_src = Path(src).resolve(strict=False)
                    try:
                        resolved_src.relative_to(music_root_path)
                        log.append(f"  [cleanup] Kept selected library source file: {resolved_src.name}")
                        continue
                    except Exception:
                        pass
                    composite_workflows.delete_file(str(resolved_src))
                    removed_selected += 1
                except Exception as ex:
                    log.append(f"  [cleanup] WARN could not remove imported source file {src}: {ex}")
            try:
                partial_remaining_audio = _remaining_audio_files(source_folder_path)
            except OSError as ex:
                # #455 item 1: an unreadable/stale source scan must KEEP the
                # source folder AND the Review row -- an empty list here would
                # otherwise clean the source and prune the row, unprotecting a
                # folder whose unmatched audio simply could not be read.
                log.append(f"  [cleanup] WARN source scan failed; keeping source folder + Review row: {type(ex).__name__}")
                partial_remaining_audio = []
                scan_errored = True
            if keep_selected_sources:  # the kept, imported files are not unmatched
                imported = {Path(p).resolve(strict=False) for p in active_selected_source_files}
                partial_remaining_audio = [p for p in partial_remaining_audio
                                           if Path(p).resolve(strict=False) not in imported]
            if partial_remaining_audio:
                log.append(
                    f"Partial import complete. {len(partial_remaining_audio)} unmatched file(s) remain in review."
                )
            else:
                log.append(f"Partial import complete. Removed {removed_selected} imported source file(s).")
        if keep_selected_sources or (keep_whole_source and not selected_subset_import):
            # A copied torrent source keeps every file, its artwork included.
            log.append("  [cleanup] Source folder kept: it holds protected torrent or hardlinked files.")
        elif scan_errored:
            log.append("  [cleanup] Source folder kept: the source scan failed, so cleaning it is not safe.")
        else:
            _folder_import_clean_source(log, source_folder_path, album_ids, selected_subset_import,
                                        partial_remaining_audio)

        if selected_subset_import and import_folder_path != source_folder_path:
            try:
                composite_workflows.delete_file(import_folder_path)
            except Exception as ex:
                log.append(f"  [cleanup] WARN staging cleanup skipped: {ex}")
        if selected_subset_import and partial_remaining_audio:
            log.append("  Pending Review kept for unmatched files left in the source folder.")
            if auto_import_idempotency_key:
                _mark_pending_review_status(
                    folder_path,
                    "remaining_files_review",
                    f"Partial import complete. {len(partial_remaining_audio)} unmatched file(s) remain in review.",
                    idempotency_key=auto_import_idempotency_key,
                )
        elif scan_errored:
            # #455 item 1: never prune the Review row on an unreadable scan --
            # that would unprotect the (kept) source folder for the recovery
            # delete sweep. Keep it for manual review until the folder re-reads.
            log.append("  Pending Review kept: the source scan failed; left for manual review.")
            if auto_import_idempotency_key:
                _mark_pending_review_status(
                    folder_path,
                    "remaining_files_review",
                    "Source folder could not be scanned after import; kept for review.",
                    idempotency_key=auto_import_idempotency_key,
                )
        elif not composite_workflows.while_import_stands(
                _s(apply_res.get("operation_id")), lambda: _remove_pending_review_for_path(folder_path, log)):
            log.append("  [bookkeeping] The import was rolled back meanwhile; History and Review were left as the rollback set them.")
        _folder_import_dedupe_artist_folders(log, music_root, album_ids)
        _invalidate_lib_cache()
        if trigger_plex_refresh_after:
            _trigger_plex_refresh(log, workflow=trigger_plex_context)
        else:
            log.append("  [plex] Refresh skipped for Import Review; playlist/batch jobs trigger Plex separately.")
        log.append(f"Done — '{Path(folder_path).name}' imported and tagged.")
        _folder_import_record_ai_history(log, folder_path, ai_suggestion, ai_confidence_label, mb_albumid,
                                         selected_releasegroupid)

    def _do_locked(log, cancel_event=None):
        return _folder_import_in_slot(
            _do, log, cancel_event, folder_path=folder_path, selected_source_files=selected_source_files,
            auto_import_idempotency_key=auto_import_idempotency_key, review_item_id=review_item_id)

    job = jobs.start_python(_do_locked, label=f"Import+Tag: {Path(folder_path).name}",
                            metadata={"path": folder_path, "mb_albumid": mb_albumid,
                                      "mb_releasegroupid": selected_releasegroupid,
                                      "existing_album_id": existing_album_id,
                                      "missing_track_count": len(wanted_tracks),
                                      "selected_source_file_count": len(selected_source_files),
                                      "selected_source_files": [str(p) for p in selected_source_files],
                                      "partial_subset_import": selected_subset_import,
                                      "trigger_plex_refresh": trigger_plex_refresh_after,
                                      "auto_import": auto_import,
                                      "review_item_id": review_item_id,
                                      "import_review_auto_idempotency_key": auto_import_idempotency_key,
                                      "type": "import-folder"})
    return {"ok": True, "job_id": job.job_id}, 200


_LIBRARY_IMPORT_ALL_LAST_FILE = Path("/config/library_import_all_last.json")


_library_import_all_last_lock = threading.Lock()


def _coerce_library_import_all_album(raw: Dict[str, Any], idx: int) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    aldir = _s(raw.get("aldir") or raw.get("path")).strip()
    if not aldir:
        return None
    mb_albumid = _s(raw.get("mb_albumid") or raw.get("mbid")).strip()
    albumartist = _artist_folder_name_without_mbid(_s(raw.get("albumartist") or raw.get("artist")).strip())
    try:
        existing_album_id = int(raw.get("existing_album_id") or raw.get("album_id") or 0)
    except Exception:
        existing_album_id = 0
    wanted_tracks = _normalise_wanted_tracks(
        raw.get("wanted_tracks") or raw.get("missing_tracks") or [])
    album_title = _s(raw.get("album") or Path(aldir).name).strip()
    if albumartist and album_title and albumartist.lower() not in album_title.lower():
        label = f"{albumartist} — {album_title}"
    else:
        label = album_title or f"album {idx}"
    return {
        "aldir": aldir,
        "mb_albumid": mb_albumid,
        "albumartist": albumartist,
        "existing_album_id": existing_album_id,
        "wanted_tracks": wanted_tracks,
        "album": album_title,
        "label": label,
    }


def _library_import_all_retry_payload(album: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "aldir": _s(album.get("aldir")).strip(),
        "mb_albumid": _s(album.get("mb_albumid")).strip(),
        "existing_album_id": int(album.get("existing_album_id") or 0),
        "albumartist": _s(album.get("albumartist")).strip(),
        "album": _s(album.get("album") or album.get("label")).strip(),
        "wanted_tracks": _normalise_wanted_tracks(album.get("wanted_tracks") or []),
    }


def _library_import_all_record(album: Dict[str, Any], message: str = "",
                               child_job_id: str = "") -> Dict[str, Any]:
    return {
        "label": _s(album.get("label") or album.get("album") or Path(_s(album.get("aldir"))).name),
        "aldir": _s(album.get("aldir")),
        "mb_albumid": _s(album.get("mb_albumid")),
        "existing_album_id": int(album.get("existing_album_id") or 0),
        "wanted_track_count": len(_normalise_wanted_tracks(album.get("wanted_tracks") or [])),
        "message": _s(message),
        "child_job_id": _s(child_job_id),
        "album": _library_import_all_retry_payload(album),
    }


def _library_import_all_read_last() -> Dict[str, Any]:
    try:
        with _library_import_all_last_lock:
            if not _LIBRARY_IMPORT_ALL_LAST_FILE.exists():
                return {}
            data = json.loads(_LIBRARY_IMPORT_ALL_LAST_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _library_import_all_write_last(data: Dict[str, Any]) -> None:
    try:
        with _library_import_all_last_lock:
            atomic_write_json(_LIBRARY_IMPORT_ALL_LAST_FILE, data, indent=2)
    except Exception:
        pass


# ── Import ────────────────────────────────────────────────────────────────────

_IMPORT_SOURCE_ALLOWED_ROOTS = tuple(TORRENT_SOURCE_ROOTS) + (MUSIC_ROOT,)


def _resolve_import_source_path(raw: Any) -> Tuple[Optional[Path], Optional[str]]:
    """Validate a caller-supplied import source path against the configured
    torrent-source roots (or the music library root, for the "already
    organized, just untracked" reimport case) before any filesystem
    operation touches it. Mirrors the _folder_cleanup_path()/_path_is_under()
    allowlist pattern already used elsewhere in this file.

    SEC-002 CodeQL repository-wide closure finding: /api/import and
    /api/import/preflight previously called Path(path).mkdir(), .exists()
    and os.walk(path) against the raw request body value with no
    containment check at all -- an authenticated caller could point `path`
    at any absolute filesystem path the container process can reach,
    causing arbitrary-directory creation (mkdir) and filesystem-layout
    enumeration (os.walk) outside the intended torrent-source/library
    roots. This validator must run before any of those operations, not
    just before the eventual composite_workflows hand-off (the engine-side
    reimport_source_atomic() validation is a separate, later boundary and
    does not protect the web-manager-side probes made before it runs).
    """
    text = _s(raw).strip()
    if not text:
        return None, "Path is required"
    try:
        candidate = Path(text)
        if not candidate.is_absolute():
            return None, "Path must be absolute"
        resolved = candidate.resolve(strict=False)
    except Exception:
        return None, "Invalid path."
    if not any(
        _path_is_under(resolved, root) or resolved == root.resolve(strict=False)
        for root in _IMPORT_SOURCE_ALLOWED_ROOTS
    ):
        return None, "Path is outside the allowed import source roots"
    return resolved, None


# The batch import's scan-root rule (F3/F4) is _resolve_import_scan_root in
# backend/serializers.py, next to the Import Review validator it extends, so
# the batch walk in ai_service can re-check it too.
