"""Library, artist and album services over Beets (ARCH-001).
"""

from __future__ import annotations
from backend.json_state import atomic_write_json

import backend.provider_boundary as provider_boundary
import json, os, re, sqlite3, stat, threading, time, unicodedata
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from backend.app_runtime import _app_logger, AUDIO_EXT, DOWNLOADS_ALLOWED_ROOTS, DOWNLOADS_ROOT, EDITABLE_FIELDS, MUSIC_ROOT, PLAYLIST_DOWNLOAD_ROOT, ROOT_FOLDER_REPAIR_LAST_FILE, TORRENT_SOURCE_MOVE_ALLOWED, TORRENT_SOURCE_ROOTS, WEB_MANAGER_DATA_DIR, _ANSI_RE, _LITERAL_PLACEHOLDER_RE, _MB_TRACK_REPAIR_MATCH_THRESHOLD, _MB_UUID_RE, _UNRESOLVED_TEMPLATE_TOKEN_RE, _YEAR_SFXRE, _s, _up, _ur
from backend.ai_evidence_service import _AI_EVIDENCE_DISC_FOLDER_RE, _ai_evidence_clean_artist_guess, _ai_evidence_clean_segment, _ai_evidence_extract_year, _ai_evidence_scene_guess, _ai_evidence_weak_album_guess, _ai_evidence_weak_artist_guess, _ai_suggest_genre, _enrich_track_ai_candidate, _item_ai_abs_path, _score_track_ai_candidate
from backend.pending_review_store import _apply_review_origin, _is_music_root_path, _load_pending_reviews, _pending_review_torrent_rows, _queue_folder_for_manual_review, _remove_pending_review_for_path
from backend.playlist_service import _artist_folder_merge_key, _safe_artist_folder_name
from backend.import_reconciliation_service import _apply_artist_folder_reconcile_resilient
from backend.cleanup_service import _album_cleanup_file_info, _album_cleanup_quality_tuple, _album_cleanup_remove_empty_tree, _album_cleanup_verified_same_file, _artist_alias_key, _unique_dest
from backend.app_runtime import PLAYLIST_DOWNLOAD_ALLOWED_ROOTS, _path_is_under, _path_under, _redact_security_text, _safe_inventory_error_message, _split_beets_multi, _split_collab_credit, _split_mbid_values
from backend.import_guard import release_track_matches_missing_target as _guard_release_track_matches_missing_target
from backend.title_normalize import restore_time_colon_title as _restore_time_colon_title
from helpers_mb import _mb_recording_search, _mb_release_search, _clean_for_mb, _resolve_release_group_to_release, _resolve_mb_release_id, _fetch_mb_release_candidate, _mb_release_group_candidates
from backend.beets_adapter import beets_adapter, lib, BeetsError, BeetsUnavailableError, BeetsAuthError, BeetsBadRequestError, BeetsNotFoundError
import backend.composite_workflows as composite_workflows
from backend.ai_batch_state_service import _load_album_mb_suggestions
from backend.library_cache import library_cache
import backend.library_snapshot as library_snapshot
from backend.library_paths import PathRootResolver, is_not_imported, path_key, spellings, to_absolute
from backend.listenbrainz_mapping import listenbrainz_recording_candidates
import backend.recording_review as recording_review
from backend.acoustid_service import _acoustid_lookup_cached_outcome, _album_item_abs_path, _album_track_norm, _artist_folder_fingerprint_confirms, _normalize_albumartist, _read_file_media_tags, same_recording_proof
from backend.artwork_service import _album_dir_for_art, _ART_EXTS, _artist_name_key, _attach_artist_image_cache_urls, _get_album_item_dir, _mbid_values
from backend.slskd_service import _normalise_wanted_tracks, _slskd_title_guess_from_name
from backend.slskd import APP_DOWNLOAD_LEGACY_NAME_UNTIL, APP_DOWNLOAD_MARKER, APP_DOWNLOAD_NAME_RE, app_download_key_path, app_download_marker_valid
from backend.matching_service import _ai_api_key, _album_mb_completeness, _album_title_match, _artist_folder_name_without_mbid, _STAMP_UUID_IN_NAME_RE, _audio_position_from_path, _best_album_track_match, _fast_album_mb_health_fields, _fetch_mb_release_tracklist, _folder_release_preflight, _invalidate_lib_cache, _preflight_oversized_subset_complete, _preflight_rejection_reason, _stamp_artist_folder_album_mbid_counts
from backend.app_runtime import jobs
from job_engine import DuplicateJobError
from backend.musicbrainz_service import _artist_album_index, _artist_folder_key, _mb_artist_lookup_by_id, _mb_artist_search_one, _mb_canonical_for_artist_entries, _mb_release_has_tracks, _mb_release_search_by_folder_tracks
from backend.serializers import _DOWNLOADS_ROOTS, _format_duration, _import_review_path_text_error, _leaked_db_paths_summary, _resolve_import_review_source_path, _review_origin_payload
from backend.plex_service import _trigger_plex_refresh

from backend.artwork_service import _art_repair_build_report, _art_repair_save_last, _repair_album_art

# ── ARCH-001 extracted code ──


class AttachRecordingCancelled(RuntimeError):
    """Raised when an attach-recording / recording-ID-rollback stage was
    cancelled while running in the job engine (rc=-9), so callers can
    tell an intentional cancellation apart from an ordinary failure."""


def _require_attach_stage_success(result, stage: str) -> None:
    """Fail closed for every supported attach/rollback IPC result shape."""
    if isinstance(result, dict):
        if result.get("ok") is True:
            return
        if result.get("ok") is False:
            detail = result.get("error") or result.get("code") or "remote stage returned ok=false"
            raise RuntimeError(f"{stage} failed: {detail}")
        raise RuntimeError(f"{stage} returned an ambiguous result")
    if hasattr(result, "returncode"):
        rc = int(getattr(result, "returncode"))
        if rc == 0:
            return
        if rc == -9:
            raise AttachRecordingCancelled(f"{stage} cancelled")
        if rc == 124:
            raise RuntimeError(f"{stage} timed out")
        raise RuntimeError(f"{stage} failed")
    raise RuntimeError(f"{stage} returned an unsupported result")


def _album_folder_for_album_id(album_id: int) -> str:
    """Return a best-effort library folder path for an album row."""
    if not album_id:
        return ""
    try:
        items = composite_workflows.find_all_items_by_album_id(int(album_id))
    except BeetsUnavailableError:
        raise
    except Exception:
        items = []
    if not items:
        return ""
    sorted_items = sorted(
        items,
        key=lambda it: (int(it.get("disc") or 1), int(it.get("track") or 0), int(it.get("id") or 0)),
    )
    return _album_folder_from_item_path(sorted_items[0].get("path"))


def _album_folder_from_item_path(item_path: Any) -> str:
    """The album folder of one item path: its parent, with a Disc/CD folder collapsed."""
    raw = _s(item_path or "")
    if not raw:
        return ""
    fpath = Path(raw)
    if not fpath.is_absolute():
        fpath = MUSIC_ROOT / raw
    folder = fpath.parent
    if re.match(r'^(?:disc|cd|disk)\s*\d+$', folder.name, re.I):
        folder = folder.parent
    return str(folder)


def _source_audio_missing_track_scan(folder_path: str, existing_album_id: int,
                                     mb_albumid: str, log: list) -> Dict[str, Any]:
    """Classify source audio files against the still-missing MB tracks."""
    result: Dict[str, Any] = {
        "ok": False,
        "existing_album_id": int(existing_album_id or 0),
        "artist": "",
        "album": "",
        "audio_count": 0,
        "expected_count": 0,
        "in_library": 0,
        "missing_count": 0,
        "useful_files": [],
        "duplicate_files": [],
        "unknown_files": [],
        "wanted_tracks": [],
    }
    if not existing_album_id or not mb_albumid:
        return result
    source = Path(folder_path)
    if not source.exists() or not source.is_dir():
        return result

    try:
        comp = _album_mb_completeness(existing_album_id, mb_albumid, log)
    except Exception as ex:
        log.append(f"  [import] Existing-album scan warning: {ex}")
        return result
    missing = _normalise_wanted_tracks(comp.get("missing") or [])
    result["artist"] = _s(comp.get("artist", ""))
    result["album"] = _s(comp.get("album", ""))
    result["expected_count"] = int(comp.get("expected_count") or 0)
    result["in_library"] = int(comp.get("in_library") or 0)
    result["missing_count"] = len(missing)

    audio_files: List[Path] = []
    inspect_evidence: Optional[Dict[str, Any]] = None
    try:
        if source.exists() and source.is_dir():
            audio_files = sorted(
                [p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXT],
                key=lambda p: str(p).lower(),
            )
    except Exception as ex:
        log.append(f"  [import] Source scan warning: {ex}")

    if not audio_files and folder_path:
        try:
            inspect_res = composite_workflows.inspect_import_source(folder_path, "reimport")
            if inspect_res.get("ok"):
                inspect_evidence = inspect_res
        except Exception as ex:
            log.append(f"  [import] Remote source inspection warning: {ex}")

    if inspect_evidence:
        audio_entries = inspect_evidence.get("audio_files") or []
        result["audio_count"] = len(audio_entries)
    else:
        result["audio_count"] = len(audio_files)

    if not audio_files and not inspect_evidence:
        result["ok"] = True
        return result

    mb = _fetch_mb_release_tracklist(mb_albumid, log)
    mb_tracks = mb.get("tracks") or []
    if not mb_tracks:
        return result

    release_title_counts: Dict[str, int] = {}
    for mbt in mb_tracks:
        title_norm = _album_track_norm(mbt.get("title", ""))
        if title_norm:
            release_title_counts[title_norm] = release_title_counts.get(title_norm, 0) + 1

    missing_mb_tracks = [
        t for t in mb_tracks
        if _guard_release_track_matches_missing_target(
            t,
            missing,
            title_norm_fn=_album_track_norm,
            release_title_counts=release_title_counts,
        )
    ]
    if not missing_mb_tracks:
        missing_mb_tracks = [
            {
                "disc": int(t.get("disc") or 1),
                "track": int(t.get("track") or 0),
                "title": _s(t.get("title", "")),
                "title_norm": _album_track_norm(t.get("title", "")),
                "mb_trackid": _s(t.get("mb_trackid", "")).strip().lower(),
                "duration_ms": int(t.get("duration_ms") or 0),
            }
            for t in missing
        ]

    scan_candidates: List[Tuple[Path, str, int, int]] = []
    if inspect_evidence:
        for entry in inspect_evidence.get("audio_files") or []:
            rel = _s(entry.get("relative_path"))
            fpath = Path(folder_path) / rel if rel else Path(folder_path)
            props = entry.get("properties") if isinstance(entry.get("properties"), dict) else {}
            disc = int(props.get("disc") or 0)
            track = int(props.get("track") or 0)
            if not track or not disc:
                path_disc, path_track = _audio_position_from_path(str(fpath))
                if not track:
                    track = path_track
                if not disc or disc == 1:
                    disc = path_disc or 1
            title = _s(props.get("title")) or _slskd_title_guess_from_name(fpath.name) or fpath.stem
            scan_candidates.append((fpath, title, disc, track))
    else:
        for fpath in audio_files:
            disc, track = _audio_position_from_path(str(fpath))
            title = _slskd_title_guess_from_name(fpath.name) or fpath.stem
            scan_candidates.append((fpath, title, disc, track))

    selected_by_key: Dict[tuple, Dict[str, Any]] = {}
    for fpath, title, disc, track in scan_candidates:
        item = {
            "title": title,
            "path": str(fpath),
            "track": int(track or 0),
            "disc": int(disc or 1),
            "mb_trackid": "",
            "length": 0,
        }
        best_missing = _best_album_track_match(item, missing_mb_tracks)
        missing_idx = int(best_missing.get("idx", -1))
        missing_score = float(best_missing.get("score") or 0.0)
        if missing_idx >= 0 and missing_score >= _MB_TRACK_REPAIR_MATCH_THRESHOLD:
            mbt = best_missing.get("track") or {}
            key = (
                int(mbt.get("disc") or 1),
                int(mbt.get("track") or 0),
                _s(mbt.get("mb_trackid", "")).strip().lower(),
            )
            if key in selected_by_key:
                result["duplicate_files"].append(str(fpath))
                continue
            selected_by_key[key] = {
                "path": str(fpath),
                "disc": int(mbt.get("disc") or 1),
                "track": int(mbt.get("track") or 0),
                "title": _s(mbt.get("title", "")),
                "mb_trackid": _s(mbt.get("mb_trackid", "")).strip().lower(),
                "score": round(missing_score, 3),
            }
            continue

        best = _best_album_track_match(item, mb_tracks)
        idx = int(best.get("idx", -1))
        score = float(best.get("score") or 0.0)
        if idx >= 0 and score >= _MB_TRACK_REPAIR_MATCH_THRESHOLD:
            result["duplicate_files"].append(str(fpath))
        else:
            result["unknown_files"].append(str(fpath))

    selected = list(selected_by_key.values())
    selected.sort(key=lambda t: (int(t.get("disc") or 1), int(t.get("track") or 0), t.get("title", "")))
    result["useful_files"] = [t["path"] for t in selected]
    result["wanted_tracks"] = [
        {
            "disc": t["disc"],
            "track": t["track"],
            "title": t["title"],
            "mb_trackid": t["mb_trackid"],
        }
        for t in selected
    ]
    result["ok"] = True
    return result


def _folder_import_track_count(source_folder: str, existing_album_id: int = 0) -> int:
    """Best known track count for a source folder before selecting an MB release."""
    if existing_album_id:
        try:
            items = composite_workflows.find_all_items_by_album_id(int(existing_album_id))
            if items:
                return len(items)
        except BeetsUnavailableError:
            raise
        except Exception:
            pass
    try:
        source = Path(source_folder)
        if not (_path_is_under(source, MUSIC_ROOT) or _path_is_under(source, DOWNLOADS_ROOT)):
            return 0
        if source.is_dir():
            return sum(
                1 for p in source.rglob("*")
                if p.is_file() and p.suffix.lower() in AUDIO_EXT
            )
    except Exception:
        pass
    return 0


_RG_ALTERNATIVE_RELEASE_CAP = 25


def _resolve_album_release_for_import(mb_input: str, artist: str, album: str,
                                      year: str, track_count: int, log: list,
                                      source_folder: str = "",
                                      existing_album_id: int = 0,
                                      allow_provided_release_override: bool = False,
                                      allow_oversized_partial: bool = True,
                                      wanted_tracks: Optional[List[Dict[str, Any]]] = None) -> str:
    """Resolve or discover a concrete MB release UUID suitable for beet import.

    `wanted_tracks` marks a missing-track fill of `existing_album_id`: the
    folder preflight may then accept per-track AcoustID recording proof."""
    mb_input = (mb_input or "").strip()
    source_track_count = (
        _folder_import_track_count(source_folder, existing_album_id)
        if source_folder else 0
    )
    rank_track_count = track_count or source_track_count

    def _oversized_release_subset_complete(pre: Dict[str, Any]) -> bool:
        return _preflight_oversized_subset_complete(pre)

    def _same_group_source_sized_release(pre: Dict[str, Any], label: str) -> str:
        if not _oversized_release_subset_complete(pre):
            return ""
        rgid = _s(pre.get("release_group", "") or "").strip().lower()
        if not rgid:
            return ""
        audio_count = int(pre.get("audio_count") or 0)
        log.append(
            f"  {label} matches {pre.get('matches', 0)}/{audio_count} source track(s) "
            f"but the MB release has {pre.get('expected', 0)} tracks; "
            f"checking release group for a {audio_count}-track release…"
        )
        replacement = _resolve_release_group_to_release(
            rgid, log, year=year, track_count=audio_count or rank_track_count)
        if not replacement:
            return ""
        replacement_pre = _folder_release_preflight(
            source_folder,
            replacement,
            existing_album_id=existing_album_id,
            log=None,
            wanted_tracks=wanted_tracks,
        )
        if replacement_pre.get("ok"):
            log.append(
                f"  {label} switched to same-release-group track-count match: "
                f"{replacement} ({replacement_pre.get('matches', 0)}/"
                f"{replacement_pre.get('expected', 0)} track(s))"
            )
            return replacement
        log.append(
            "  Same-release-group candidate rejected by "
            f"{_preflight_rejection_reason(replacement_pre)}"
        )
        return ""

    def _source_accepts_release(rel_id: str, label: str) -> str:
        if not source_folder:
            return rel_id
        pre = _folder_release_preflight(
            source_folder,
            rel_id,
            existing_album_id=existing_album_id,
            log=None,
            wanted_tracks=wanted_tracks,
        )
        replacement = _same_group_source_sized_release(pre, label)
        if replacement:
            return replacement
        if _oversized_release_subset_complete(pre):
            audio_count = int(pre.get("audio_count") or 0)
            if not allow_oversized_partial:
                log.append(
                    f"  {label} rejected by strict edition guard: "
                    f"{pre.get('matches', 0)}/{audio_count} source track(s) match "
                    f"the {pre.get('expected', 0)}-track MusicBrainz release. "
                    "Queueing Review instead of auto-repairing an oversized edition."
                )
                return ""
            log.append(
                f"  {label} accepted as a clean partial match: "
                f"{pre.get('matches', 0)}/{audio_count} source track(s) match "
                f"the {pre.get('expected', 0)}-track MusicBrainz release. "
                "Remaining tracks will stay missing/downloadable."
            )
            return rel_id
        if pre.get("ok"):
            log.append(
                f"  {label} passed folder tracklist check: "
                f"{pre.get('matches', 0)}/{pre.get('expected', 0)} track(s)"
            )
            return rel_id
        log.append(
            f"  {label} rejected by {_preflight_rejection_reason(pre)}"
            + (f" ({pre.get('release_title')})" if pre.get("release_title") else "")
        )
        for line in (pre.get("examples") or [])[:3]:
            log.append(line)
        return ""

    def _accept_from_release_group(rgid: str, first: str, *, first_checked: bool = False) -> str:
        """Explicit release group (#260): return only a release of ``rgid``.

        Tries the ranked release, then every other release in the group.
        Never falls back to a free search, which could pick another group."""
        if not first_checked:
            accepted = _source_accepts_release(first, "Resolved release-group candidate")
            if accepted:
                return accepted
        others = [
            c for c in _mb_release_group_candidates(rgid, log)
            if c.get("mb_albumid") and c["mb_albumid"] != first
        ]
        if rank_track_count:
            others.sort(key=lambda c: (0, abs(int(c["track_count"]) - rank_track_count)) if c.get("track_count") else (1, 0))
        # #264: one tracklist fetch per release, so the loop is capped. The
        # resolver has no cancel_event; the cap bounds the work instead.
        if len(others) > _RG_ALTERNATIVE_RELEASE_CAP:
            log.append(f"  Release group {rgid} has {len(others)} other releases; checking the "
                       f"{_RG_ALTERNATIVE_RELEASE_CAP} closest by track count.")
            others = others[:_RG_ALTERNATIVE_RELEASE_CAP]
        for cand in others:
            accepted = _source_accepts_release(
                cand["mb_albumid"], "Release-group alternative release")
            if accepted:
                return accepted
        if allow_provided_release_override:
            log.append(
                "  Manual MusicBrainz release-group override requested; using "
                "the resolved release despite the folder tracklist mismatch."
            )
            return first
        log.append(
            f"  REFUSED: no release in the requested release-group {rgid} passed the "
            "folder preflight; not searching other release groups. Manual Review is required."
        )
        return ""

    if mb_input:
        input_uuid_match = re.search(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            mb_input,
            re.I,
        )
        if input_uuid_match and "release-group" in mb_input.casefold():
            rg_resolved = _resolve_release_group_to_release(
                input_uuid_match.group(0).lower(),
                log,
                year=year,
                track_count=rank_track_count,
            )
            if rg_resolved:
                return _accept_from_release_group(
                    input_uuid_match.group(0).lower(), rg_resolved)
            # Fail closed: an explicit release group never falls back to a
            # free search that could return another group (#260).
            log.append(
                f"  WARN: release-group {input_uuid_match.group(0).lower()} "
                "did not resolve to a release with tracks"
            )
            return ""

        resolved = _resolve_mb_release_id(mb_input, log) or ""
        if input_uuid_match and resolved != input_uuid_match.group(0).lower():
            # The resolver turned a bare Release Group UUID into the group's
            # first Official release (#590, for Match). Import must not treat
            # that as a provided release: the elif branch below searches the
            # whole group for a release that fits the folder.
            resolved = input_uuid_match.group(0).lower()
        if resolved and _mb_release_has_tracks(resolved):
            accepted = _source_accepts_release(resolved, "Provided MusicBrainz release")
            if accepted:
                return accepted
            if allow_provided_release_override:
                log.append(
                    "  Manual MusicBrainz release override requested; using the "
                    "provided release ID despite the folder tracklist mismatch."
                )
                return resolved
            # A replacement stays inside the provided Release's own Release
            # Group; a cross-group replacement is never automatic (review).
            provided_rg = _s(_fetch_mb_release_tracklist(resolved, log).get("release_group")).strip().lower()
            if not provided_rg:
                log.append("  REFUSED: the provided release's release group is unknown; "
                           "Manual Review is required.")
                return ""
            log.append(f"  Looking for a replacement inside release group {provided_rg}…")
            return _accept_from_release_group(provided_rg, resolved, first_checked=True)
        elif resolved and _MB_UUID_RE.match(resolved):
            rg_resolved = _resolve_release_group_to_release(
                resolved, log, year=year, track_count=rank_track_count)
            if rg_resolved:
                return _accept_from_release_group(resolved, rg_resolved)
            log.append(f"  WARN: {resolved} did not resolve to a release with tracks")
        # The free search below may pick any Release Group: it runs only when
        # no MusicBrainz ID was provided.
        log.append("  REFUSED: the provided MusicBrainz ID could not be resolved inside its own "
                   "release group; Manual Review is required.")
        return ""

    if not source_folder:
        # #261 F-6: a text search alone never sets identity. Without a folder
        # there is no tracklist or fingerprint evidence to check a candidate
        # against, so the top search hit would be a guess.
        log.append("  REFUSED: no source folder to verify a MusicBrainz search result against; "
                   "a text match alone never sets album identity. Manual Review is required.")
        return ""

    log.append("  Searching MusicBrainz for a release ID…")
    album_only_pool_loaded = False
    cands = _mb_release_search(album, artist, limit=6, year=year,
                               track_count=rank_track_count, log=log)
    if not cands and artist:
        log.append(
            "  No artist-scoped MusicBrainz candidates found; "
            "trying album title without artist…"
        )
        cands = _mb_release_search(album, "", limit=12, year=year,
                                   track_count=rank_track_count, log=log)
        album_only_pool_loaded = True

    if source_folder:
        scored_cands: List[tuple] = []
        rejected: List[str] = []
        seen_mbids: set = set()

        def _score_candidate_pool(candidates: List[Dict[str, Any]]) -> None:
            for cand in candidates:
                cand_mbid = (cand.get("mb_albumid") or "").strip().lower()
                if not cand_mbid or cand_mbid in seen_mbids:
                    continue
                seen_mbids.add(cand_mbid)
                pre = _folder_release_preflight(
                    source_folder,
                    cand_mbid,
                    existing_album_id=existing_album_id,
                    log=None,
                    wanted_tracks=wanted_tracks,
                )
                matches = int(pre.get("matches") or 0)
                expected = int(pre.get("expected") or cand.get("tracks") or 0)
                replacement = _same_group_source_sized_release(
                    pre,
                    f"MusicBrainz candidate {cand.get('artist','?')} – {cand.get('album','?')}",
                )
                if replacement:
                    replacement_cand = dict(cand)
                    replacement_cand["mb_albumid"] = replacement
                    if source_track_count:
                        replacement_cand["tracks"] = source_track_count
                    scored_cands.append((
                        matches,
                        -abs((replacement_cand.get("tracks") or expected) - rank_track_count)
                        if rank_track_count else 0,
                        replacement_cand,
                    ))
                    continue
                if _oversized_release_subset_complete(pre):
                    if not allow_oversized_partial:
                        rejected.append(
                            f"{cand.get('artist','?')} – {cand.get('album','?')} "
                            f"{cand.get('year','')} [{cand_mbid}] "
                            f"(oversized partial: {matches}/{int(pre.get('audio_count') or 0)} "
                            f"source track matches, release has {expected} tracks)"
                        )
                        continue
                    scored_cands.append((
                        matches,
                        -abs((cand.get("tracks") or expected) - rank_track_count)
                        if rank_track_count else 0,
                        cand,
                    ))
                    continue
                if pre.get("ok"):
                    scored_cands.append((
                        matches,
                        -abs((cand.get("tracks") or expected) - rank_track_count)
                        if rank_track_count else 0,
                        cand,
                    ))
                    continue
                rejected.append(
                    f"{cand.get('artist','?')} – {cand.get('album','?')} "
                    f"{cand.get('year','')} [{cand_mbid}] ({matches}/{expected} track matches)"
                )

        _score_candidate_pool(cands)
        if not scored_cands and artist and not album_only_pool_loaded:
            log.append(
                "  No artist-scoped MusicBrainz candidate matched the folder; "
                "trying album title without artist…"
            )
            _score_candidate_pool(
                _mb_release_search(album, "", limit=12, year=year,
                                   track_count=rank_track_count, log=log)
            )
        if not scored_cands:
            track_cands = _mb_release_search_by_folder_tracks(
                source_folder, existing_album_id=existing_album_id,
                artist=artist, log=log, limit=12)
            if track_cands:
                log.append(
                    f"  Found {len(track_cands)} MusicBrainz candidate(s) "
                    "from folder track titles."
                )
                _score_candidate_pool(track_cands)

        if scored_cands:
            scored_cands.sort(key=lambda item: (item[0], item[1]), reverse=True)
            best = scored_cands[0][2]
            mbid = (best.get("mb_albumid") or "").strip().lower()
            log.append(
                f"  MusicBrainz release selected after tracklist check: "
                f"{best.get('artist','?')} – {best.get('album','?')} "
                f"{best.get('year','')} [{mbid}]"
            )
            return mbid

        for line in rejected[:3]:
            log.append(f"  MusicBrainz candidate rejected: {line}")
        log.append(
            "  No MusicBrainz search candidate matched the folder tracklist; "
            "manual Review is required."
        )
    return ""


def resolve_release_group_to_compatible_release(
        mb_input: str, artist: str, album: str, year: str, track_count: int, log: list,
        source_folder: str = "", existing_album_id: int = 0,
        allow_provided_release_override: bool = False, allow_oversized_partial: bool = True,
        wanted_tracks: Optional[List[Dict[str, Any]]] = None) -> str:
    """PR3/Lane C: the canonical shared resolver for a user-supplied MusicBrainz
    release OR release-group ID -> a concrete release UUID that is COMPATIBLE
    with the folder's actual files.

    This is the single, stable entrypoint PR5 (import execution hardening) and
    the manual-MBID path reuse instead of duplicating resolution. It delegates
    verbatim to ``_resolve_album_release_for_import`` and inherits its two
    non-negotiable guarantees:

    * a provided/explicit Release Group is only ever resolved to a release of
      THAT SAME Release Group (``_accept_from_release_group`` never falls back to
      a free search that could pick another group), so partial/superset overlap
      never silently reassigns identity; and
    * it fails closed (returns ``""`` -> caller queues Review) whenever no
      release of the requested group passes the folder preflight.

    Returns the chosen release UUID, or ``""`` when nothing compatible resolved.
    """
    return _resolve_album_release_for_import(
        mb_input, artist, album, year, track_count, log,
        source_folder=source_folder, existing_album_id=existing_album_id,
        allow_provided_release_override=allow_provided_release_override,
        allow_oversized_partial=allow_oversized_partial, wanted_tracks=wanted_tracks)


def _in_app_private_root(path: Path) -> bool:
    """Whether ``path`` is under ``<downloads>/_beets_missing_import`` or a
    playlist download root, as written or once resolved (#583: a root reached
    through a symlink). Location only, never ownership (#566): callers may use
    it to leave a folder OUT of a user scan, never to move or delete it."""
    roots = [r / "_beets_missing_import" for r in DOWNLOADS_ALLOWED_ROOTS]
    roots += list(PLAYLIST_DOWNLOAD_ALLOWED_ROOTS)
    pairs = [(os.path.abspath(path), os.path.abspath(r)) for r in roots]
    pairs += [(os.path.realpath(path), os.path.realpath(r)) for r in roots]
    return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for p, r in pairs)


def _app_managed_download_path(path: Path) -> bool:
    # Validated roots only: an unsafe DOWNLOADS_ROOT authorizes nothing (#251 F-1).
    # Being under _beets_missing_import or a playlist root proves nothing on its
    # own (#566): folders there need the same marker and link checks as any other.
    try:
        path_res = path.resolve(strict=False)
    except Exception:
        path_res = path
    root = next((r for r in (*DOWNLOADS_ALLOWED_ROOTS, *PLAYLIST_DOWNLOAD_ALLOWED_ROOTS)
                 if _path_is_under(path_res, r)), None)
    if root is None:
        return False
    # Ownership proof under a validated downloads (or playlist) root: a valid APP_DOWNLOAD_MARKER
    # (keyed HMAC of that folder's path, slskd.app_download_marker_valid) in the
    # folder or a folder above it, written when the app created it. A marker at
    # or above a downloads/torrent root never counts (#325 F1), nor one checked
    # with a key that downloads could have planted. Until
    # APP_DOWNLOAD_LEGACY_NAME_UNTIL, a folder made before the marker is proven
    # by its exact generated name, except under a torrent root other than this
    # downloads root. Nothing counts through a symlinked folder.
    root_res = root.resolve(strict=False)
    try:
        path_res.relative_to(root_res)
    except ValueError:
        return False
    torrent_roots = [r.resolve(strict=False) for r in TORRENT_SOURCE_ROOTS]
    guard_roots = torrent_roots + [r.resolve(strict=False) for r in DOWNLOADS_ALLOWED_ROOTS]
    # The app never made a legacy-named folder under its private roots (#566).
    legacy_ok = date.today() < APP_DOWNLOAD_LEGACY_NAME_UNTIL and not _in_app_private_root(path) and not any(
        t != root_res and _path_is_under(path_res, t) for t in torrent_roots)
    # Walk the path as given, every level below the root (written or real
    # spelling): one reaching it through an outside symlink, or with "..",
    # which resolves elsewhere than it reads, proves nothing. Once each level
    # passes lstat it is its own real path, so folder_res needs no per-level
    # resolve (8000-torrent scans).
    if ".." in path.parts:
        return False
    lexical = os.path.abspath(path)
    written = os.path.abspath(root).rstrip(os.sep) + os.sep
    real = str(root_res).rstrip(os.sep) + os.sep
    if not lexical.startswith((written, real)):
        return False
    rel = Path(lexical[len(written if lexical.startswith(written) else real):]).parts
    folder = Path(lexical)
    folder_res = root_res.joinpath(*rel)
    proven = False
    for level in range(len(rel)):
        try:
            if stat.S_ISLNK(os.lstat(folder).st_mode):
                return False
        except OSError:
            pass  # not there (yet): its name may still prove it
        if not proven and level == 0 and legacy_ok:
            proven = bool(APP_DOWNLOAD_NAME_RE.search(folder.name.casefold()))
        if not proven and not any(g == folder_res or folder_res in g.parents for g in guard_roots):
            proven = app_download_marker_valid(folder) and not any(
                _path_is_under(app_download_key_path(), r)
                for r in guard_roots + list(PLAYLIST_DOWNLOAD_ALLOWED_ROOTS))
        folder, folder_res = folder.parent, folder_res.parent
    return proven


def _preserve_torrent_source_path(path_value: str | Path) -> bool:
    """True when Beets should not move/delete this source folder."""
    if TORRENT_SOURCE_MOVE_ALLOWED:
        return False
    path = Path(path_value)
    if _path_is_under(path, MUSIC_ROOT):
        return False
    if _app_managed_download_path(path):
        return False
    roots = TORRENT_SOURCE_ROOTS or DOWNLOADS_ALLOWED_ROOTS
    if not roots:
        # No safe download root (DOWNLOADS_ROOT unsafe): copy, never move (#251 N1).
        return True
    # #583: an unproven folder under a playlist root (even one outside the
    # downloads roots) is copied and kept, like any other unproven download.
    return any(_path_is_under(path, root) for root in (*roots, *PLAYLIST_DOWNLOAD_ALLOWED_ROOTS))


def _preserve_torrent_source_file(path_value: str | Path) -> bool:
    """True when one file sits in a preserved torrent source: its folder, or
    any folder between it and the torrent root, is preserved. Judges folders,
    as folder imports do: the app-managed markers are folder names, never file
    names (#321). Raises when the rule cannot be evaluated; callers fail closed."""
    roots = {r.resolve(strict=False) for r in (TORRENT_SOURCE_ROOTS or DOWNLOADS_ALLOWED_ROOTS)}
    folder = Path(path_value).parent
    return _preserve_torrent_source_path(folder) or any(
        _preserve_torrent_source_path(a) for a in folder.parents if a.resolve(strict=False) not in roots)


def _review_torrent_files_protected(path_value: str | Path) -> bool:
    """True when deleting or quarantining files at ``path_value`` could take
    a seeding torrent's files: a Review row at, inside or above it is
    qBittorrent-origin (always torrent data, whatever TORRENT_SOURCE_ROOTS or
    ALLOW_TORRENT_SOURCE_MOVE say) and not a copy the app made, or is a
    quality upgrade whose own folder is a preserved torrent source. Judges
    each row's own path, not ``path_value``, so a parent folder cannot carry
    a protected row out. Raises when the queue cannot be read; callers fail
    closed."""
    for row_path, evidence in _pending_review_torrent_rows(str(path_value)):
        row = Path(row_path)
        if evidence.get("source_mode") == "qbittorrent":
            if not _app_managed_download_path(row):
                return True
        elif _preserve_torrent_source_path(row):
            return True
    return False


_MUSIC_LIBRARY_ROOT = str(MUSIC_ROOT)


# Non-audio files a source folder may hold besides proven audio (I-4/B2).
# Anything else (an unlisted audio format, an archive, ...) keeps the folder.
_PROVEN_SOURCE_SIDECAR_EXTS = frozenset(_ART_EXTS) | {
    ".cue", ".log", ".txt", ".nfo", ".m3u", ".m3u8", ".sfv", ".md5", ".accurip", ".pdf"}


def _source_tree_snapshot(folder_path: str) -> Dict[str, tuple]:
    """lstat identity of every entry under a folder (symlinks not followed),
    so a delete can refuse a tree that changed after its proof (I-4/B3)."""
    root = str(folder_path)
    snap: Dict[str, tuple] = {}
    for dirpath, dirnames, filenames in os.walk(root, onerror=_raise):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            st = os.lstat(full)
            snap[os.path.relpath(full, root)] = (st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns, st.st_nlink)
    return snap


def _raise(ex: BaseException) -> None:
    raise ex


def _source_proven_in_library(folder_path: str, album_id: int, target_releasegroupid: str) -> Dict[str, Any]:
    """Proof that a source folder is wholly a copy of one library album (I-4).

    Proven only when the library album's mb_releasegroupid equals the target
    Release Group AND every regular file in the folder (recursively) is either
    a known non-audio sidecar or audio that is a byte match or an AcoustID
    same-recording match (same_recording_proof) for an item of that album
    that lives in the music library and outside this folder. Titles, tags and
    file names are never proof. Fails closed: any missing evidence, error,
    unrecognised file or unproven audio -> not proven.
    Returns {"proven", "reason", "files": [{"path", "proof", ...}]}."""
    ev: Dict[str, Any] = {"proven": False, "reason": "", "files": []}
    target = _s(target_releasegroupid).strip().lower()
    try:
        album = composite_workflows.get_album(int(album_id)) if album_id else None
        album_rg = _s((album or {}).get("mb_releasegroupid")).strip().lower()
        if not target or album_rg != target:
            ev["reason"] = "release_group_mismatch"
            return ev
        folder = Path(folder_path).resolve()
        lib_files = []
        for it in composite_workflows.find_all_items_by_album_id(int(album_id)):
            p = _album_item_abs_path(it.get("path"))
            # B1: an item can only prove a source file from inside the library;
            # an item that IS the source file (in-place import) proves nothing.
            if not p or not Path(p).is_file():
                continue
            real = Path(p).resolve()
            if _path_is_under(real, MUSIC_ROOT) and not _path_is_under(real, folder):
                lib_files.append((p, _s(it.get("mb_trackid")).strip().lower(),
                                  _album_cleanup_file_info(Path(p))))
        files = sorted((p for p in Path(folder_path).rglob("*") if p.is_file()), key=lambda p: str(p))
    except Exception as ex:
        ev["reason"] = f"evidence_unavailable: {type(ex).__name__}"
        return ev
    audio = [p for p in files if p.suffix.lower() in AUDIO_EXT]
    unrecognised = [p for p in files
                    if p.suffix.lower() not in AUDIO_EXT and p.suffix.lower() not in _PROVEN_SOURCE_SIDECAR_EXTS
                    and not (p.name == APP_DOWNLOAD_MARKER and app_download_marker_valid(p.parent))]
    if unrecognised:
        ev["reason"] = "unrecognised_file"
        ev["files"] = [{"path": str(p), "proof": ""} for p in unrecognised[:20]]
        return ev
    if not audio or not lib_files:
        ev["reason"] = "no_audio" if not audio else "no_library_files"
        return ev
    for src in audio:
        src_info = _album_cleanup_file_info(src)
        entry: Dict[str, Any] = {"path": str(src), "proof": ""}
        match = next((p for p, _, info in lib_files if _album_cleanup_verified_same_file(src_info, info)), "")
        if match:
            entry.update(proof="byte", library_path=match)
        else:
            for lib_path, rid, _ in lib_files:
                proof = same_recording_proof(str(src), lib_path, rid)
                if proof.get("proven"):
                    entry.update(proof="fingerprint", library_path=lib_path,
                                 recording_id=proof.get("recording_id", ""))
                    break
                entry["last_status"] = proof.get("reason", "")
        ev["files"].append(entry)
        if not entry["proof"]:
            # Stop at the first unproven file: one is enough to keep the folder.
            ev["reason"] = "unproven_file"
            return ev
    ev["proven"] = True
    return ev


def _delete_source_if_proven_in_library(src_path: str, album_id: int, target_releasegroupid: str,
                                        log: list) -> Dict[str, Any]:
    """Delete a downloads source folder only when _source_proven_in_library
    proves every file is accounted for in the target library album, and the
    folder has not changed since. Otherwise the folder is kept. Returns the
    evidence plus "deleted": bool."""
    try:
        snapshot = _source_tree_snapshot(src_path)
    except OSError as ex:
        ev = {"proven": False, "reason": f"evidence_unavailable: {type(ex).__name__}", "files": []}
    else:
        # #586: a hardlinked name may be a seeding download's; never delete it.
        if any(stat.S_ISREG(st[0]) and st[4] > 1 for st in snapshot.values()):
            log.append(f"  [cleanup] Source kept (hardlinked file): {Path(src_path).name}")
            return {"proven": False, "reason": "hardlinked_file", "files": [], "deleted": False}
        ev = _source_proven_in_library(src_path, album_id, target_releasegroupid)
    ev["deleted"] = False
    if not ev["proven"]:
        log.append(f"  [cleanup] Source kept (no fingerprint/byte proof it is in the library: "
                   f"{ev['reason']}): {Path(src_path).name}")
        return ev
    ev["deleted"] = _delete_source_folder_already_in_library(src_path, log, expected_snapshot=snapshot)
    return ev


def _delete_source_folder_already_in_library(src_path: str, log: list, *,
                                             expected_snapshot: Dict[str, tuple]) -> bool:
    """Delete one proven-duplicate source folder. Callers must hold proof
    (_delete_source_if_proven_in_library) and the tree snapshot taken before
    it; the folder is kept if anything in it changed since.

    Safe only when the source is under a downloads/temp root — never touches
    the music library itself.

    Returns True if anything was deleted.
    """
    src = Path(src_path)
    # Refuse to touch anything inside the music library
    try:
        resolved = str(src.resolve())
    except Exception:
        resolved = str(src)
    if _path_is_under(Path(resolved), MUSIC_ROOT):
        return False
    if _preserve_torrent_source_path(src):
        log.append(
            "  [cleanup] Preserved torrent source already in library "
            f"(qBittorrent-safe): {src}"
        )
        return False
    is_safe = any(_path_is_under(Path(resolved), Path(r)) for r in _DOWNLOADS_ROOTS)
    if not is_safe:
        log.append(f"  [cleanup] Skipped (path not under downloads root): {src}")
        return False

    # Only a leaf album folder (audio directly inside) is deleted, never a
    # parent that may hold other albums. Resolve once against the staging
    # roots (never the library, a staging root itself, protected data, or a
    # symlink), then re-check with lstat right before deleting (S1/F3).
    # Failures are reported, never swallowed.
    if not src.is_dir():
        return False
    try:
        if not any(f.is_file() and f.suffix.lower() in AUDIO_EXT for f in src.iterdir()):
            return False
        target = composite_workflows._validated_staging_target(src, "delete")
        # B3: the proof covered the tree as it was; anything added, removed or
        # rewritten since was never proven.
        # ponytail: a tiny window remains between this check and the rmtree.
        if _source_tree_snapshot(str(target)) != expected_snapshot:
            log.append(f"  [cleanup] Source kept (changed since proof): {src.name}")
            return False
        if _path_is_under(target, MUSIC_ROOT):
            raise ValueError(f"Refusing to delete inside the music library: {src.name}")
        composite_workflows._remove_resolved(target)
    except (OSError, ValueError) as ex:
        log.append(f"  [cleanup] Not deleted {src.name}: {ex}")
        return False
    log.append(f"  [cleanup] Deleted source (already in library, proven): {src.name}")
    return True


def _strip_year_from_album_name(aid: int, log: list) -> str:
    """If the album name ends with a year suffix like ' (2022)' or ' [2022]',
    strip it so the beets path template doesn't produce double-year folder names
    (e.g. 'Multiverse (2022) (2022)' → 'Multiverse (2022)').

    Returns the (possibly cleaned) album name.
    Updates metadata via the engine-owned album_metadata_repair_v1 transaction family."""
    try:
        album_dict = composite_workflows.get_album(aid)
        if not album_dict:
            return ""
        raw_name = str(album_dict.get("album") or "")
        clean_name = _YEAR_SFXRE.sub("", raw_name).strip()
        if clean_name and clean_name != raw_name:
            update_res = composite_workflows.update_album_metadata(aid, {"album": clean_name})
            _require_attach_stage_success(update_res, "album year-strip metadata update")
            log.append(f"  ↳ Cleaned album name: {raw_name!r} → {clean_name!r}")
        elif not clean_name and raw_name:
            log.append(f"  ↳ Album name is a bare year ({raw_name!r}) — keeping as-is")
        return clean_name or raw_name
    except Exception as ex:
        log.append(f"  WARN: album name cleanup failed: {ex}")
        return ""


# ── AI matching: folder evidence builder and candidate scorer ──────────────────
_AI_EVIDENCE_ROOT_DIRS = frozenset({
    "music", "torrents", "downloads", "data", "media", "audio",
    "import", "failed_imports", "failed-imports", "failed imports",
    "flac", "mp3", "lossless", "incoming", "unsorted", "new",
})


def _tag_consensus(values: List[str], sampled: int) -> str:
    """The tag majority (#894 N5): the value (case-insensitive) more than half
    of the tagged files carry, in its most common spelling; else "". A row's
    own metadata prefers it to a folder-name guess. ``sampled`` is kept for
    callers; files without the tag do not vote."""
    from collections import Counter
    if not values:
        return ""
    key, n = Counter(v.casefold() for v in values).most_common(1)[0]
    if n * 2 <= len(values):
        return ""
    return Counter(v for v in values if v.casefold() == key).most_common(1)[0][0]


def _build_folder_evidence(folder_path: str) -> Dict[str, Any]:
    """Extract matching evidence from a downloads folder without network calls.

    Returns: folder_path, audio_files (list[str]), folder_track_count,
    nested_audio_count, guessed_artist, guessed_album, guessed_year,
    track_titles (list[str]), track_lines (list[str]), filenames (list[str]).
    """
    folder, err = _resolve_import_review_source_path(folder_path, allow_music=True, expected_type="dir")
    if err or not folder:
        return {
            "folder_path": _s(folder_path),
            "audio_files": [],
            "folder_track_count": 0,
            "nested_audio_count": 0,
            "guessed_artist": "",
            "guessed_album": "",
            "guessed_year": "",
            "track_titles": [],
            "track_lines": [],
            "filenames": [],
        }

    direct_audio = sorted(
        p for p in folder.iterdir()
        if not p.is_symlink() and p.is_file() and p.suffix.lower() in AUDIO_EXT
    ) if folder.is_dir() else []
    all_audio = sorted(
        p for p in folder.rglob("*")
        if not p.is_symlink() and p.is_file() and p.suffix.lower() in AUDIO_EXT
    ) if folder.is_dir() else []
    audio_files = direct_audio or all_audio
    nested_audio_count = max(0, len(all_audio) - len(direct_audio))

    track_titles: List[str] = []
    track_lines: List[str] = []
    tag_artists: List[str] = []
    tag_albums: List[str] = []
    tag_years: List[str] = []
    def _strip_stamps(s: str) -> str:
        return re.sub(r"\{[^{}]*\}", "", s).strip(" -_.")

    for f in audio_files[:20]:
        try:
            tags = _read_file_media_tags(f)
            t = tags.get("track", "") or ""
            title = _strip_stamps((tags.get("title", "") or "").strip())
            if title:
                track_titles.append(title)
                track_lines.append(
                    f"  {t}. {title} — {tags.get('artist', '') or ''} [{tags.get('album', '') or ''}] ({tags.get('year', '') or ''})"
                )
            else:
                _stem = _strip_stamps(f.stem)
                track_titles.append(_stem)
                track_lines.append(f"  {_stem}")
            # Collect tag-derived metadata for artist/album/year guessing
            _ta = str(tags.get("albumartist") or tags.get("artist") or "").strip()
            _tb = str(tags.get("album") or "").strip()
            _ty = str(tags.get("year") or "").strip()[:4]
            if _ta:
                tag_artists.append(_ta)
            if _tb:
                tag_albums.append(_tb)
            if _ty and len(_ty) == 4 and _ty.isdigit():
                tag_years.append(_ty)
        except Exception:
            _stem = _strip_stamps(f.stem)
            track_titles.append(_stem)
            track_lines.append(f"  {_stem}")

    disc_context = bool(_AI_EVIDENCE_DISC_FOLDER_RE.match(folder.name))
    context_folder = folder.parent if disc_context and folder.parent != folder else folder

    guessed_album = context_folder.name
    # PD-08: a leading-underscore parent ("_beets_missing_import", "_incoming")
    # is a staging container, never an artist; it read as "beets missing import".
    _raw_artist_folder = (
        context_folder.parent.name
        if context_folder.parent.name.lower() not in _AI_EVIDENCE_ROOT_DIRS
        and not context_folder.parent.name.startswith("_") else ""
    )
    guessed_artist = _raw_artist_folder
    # Extract MB artist UUID stamped in parent folder name, e.g. "Artist (uuid)"
    _artist_mbid_m = re.search(
        r"\(([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\)",
        _raw_artist_folder, re.I,
    )
    guessed_artist_mbid = _artist_mbid_m.group(1).lower() if _artist_mbid_m else ""
    guessed_year = ""

    sceneish = (
        "_" in context_folder.name
        or bool(re.search(r"\b(?:READNFO|NFOFIX|PROPER|REPACK|RERIP|WEB|FLAC|MP3|\d{1,2}BIT|\d{1,2}CD)\b", context_folder.name, re.I))
    )
    if not guessed_artist or sceneish:
        scene_artist, scene_album, scene_year = _ai_evidence_scene_guess(context_folder.name)
        if scene_artist:
            guessed_artist = scene_artist
        if scene_album:
            guessed_album = scene_album
        if scene_year:
            guessed_year = scene_year

    guessed_artist = _ai_evidence_clean_artist_guess(guessed_artist)
    guessed_album = _ai_evidence_clean_segment(guessed_album)
    guessed_album, album_year = _ai_evidence_extract_year(guessed_album)
    if album_year and not guessed_year:
        guessed_year = album_year

    # Supplement folder-name guesses with audio tag data when tags are consistent.
    # If ≥50% of sampled files agree on a value, it's more reliable than folder names.
    def _tag_majority(values: List[str]) -> str:
        if not values:
            return ""
        counts: Dict[str, int] = {}
        for v in values:
            counts[v] = counts.get(v, 0) + 1
        best, best_n = max(counts.items(), key=lambda kv: kv[1])
        return best if best_n >= max(1, len(values) // 2) else ""

    _n = len(audio_files[:20])
    if _n:
        _tag_artist = _tag_majority(tag_artists)
        _tag_album  = _tag_majority(tag_albums)
        _tag_year   = _tag_majority(tag_years)
        # Prefer tag artist when folder guess is empty or a generic root dir name
        if _tag_artist and (
            not guessed_artist
            or guessed_artist.lower() in _AI_EVIDENCE_ROOT_DIRS
            or _ai_evidence_weak_artist_guess(guessed_artist)
        ):
            guessed_artist = _tag_artist
        # Prefer tag album when folder name is generic, scene-noisy, or a hash/ID.
        if _tag_album and (
            not guessed_album
            or _ai_evidence_weak_album_guess(guessed_album, disc_context=disc_context)
            or (not " " in guessed_album and re.match(r"^[a-z0-9_\-\.]+$", guessed_album))
        ):
            guessed_album = _tag_album
        # Prefer tag year when folder name didn't yield one
        if _tag_year and not guessed_year:
            guessed_year = _tag_year

    return {
        "folder_path":        str(folder_path),
        "audio_files":        [str(p) for p in audio_files],
        "folder_track_count": len(audio_files),
        "nested_audio_count": nested_audio_count,
        "total_audio_count": len(all_audio),
        # The files' own album artist / album when every readable tag agrees
        # and at least half the sampled files carry one; "" otherwise. Review
        # rows show these before any folder-name guess (#894 review).
        "tag_artist": _tag_consensus(tag_artists, len(audio_files[:20])),
        "tag_album": _tag_consensus(tag_albums, len(audio_files[:20])),
        "guessed_artist":     guessed_artist,
        "guessed_artist_mbid": guessed_artist_mbid,
        "guessed_album":      guessed_album,
        "guessed_year":       guessed_year,
        "track_titles":       track_titles,
        "track_lines":        track_lines,
        "filenames":          [f.name for f in audio_files[:30]],
    }


def _stamp_album_release_id(album_id: int, mb_albumid: str,
                            log: Optional[List[str]] = None) -> int:
    """Persist the selected MB release ID on the album and all its item rows."""
    try:
        aid = int(album_id or 0)
    except Exception:
        aid = 0
    mbid = _s(mb_albumid).strip().lower()
    if aid <= 0 or not _MB_UUID_RE.match(mbid):
        return 0
    try:
        res = composite_workflows.update_album_metadata(aid, {"mb_albumid": mbid})
        changed = int(res.get("items_changed") or 0)
        if log is not None and changed:
            log.append(f"  Stamped mb_albumid on {changed} item row(s).")
        return changed
    except Exception as ex:
        if log is not None:
            log.append(f"  WARN stamping mb_albumid: {ex}")
        return 0


def _run_item_metadata_restore(item_id: int, fields: Dict[str, Any], log: List[str], cancel_event=None) -> bool:
    restore_fields = {str(k): v for k, v in (fields or {}).items()}
    if not restore_fields:
        log.append("  [rollback] No metadata fields to restore.")
        return True
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise AttachRecordingCancelled("rollback cancelled")
        result = composite_workflows.update_item_metadata(item_id, restore_fields, force_write_tags=False,
                                                         within_transaction=True)
        _require_attach_stage_success(result, "rollback metadata restore")
        _invalidate_lib_cache()
        log.append(f"  [rollback] Restored metadata for item {item_id}.")
        return True
    except AttachRecordingCancelled:
        log.append(f"  [rollback] Metadata restore cancelled for item {item_id}.")
        return False
    except Exception as ex:
        log.append(f"  [rollback] Metadata restore failed for item {item_id}: {_redact_security_text(str(ex))[:200]}")
        return False


# ── attach-recording: per-item reservation + strict stage outcomes ────────────
#
# Concurrency: keyed by Beets item id, process-local, and deliberately
# narrow to this one feature -- two concurrent attach-recording requests for
# the SAME item can never race each other into conflicting mutations, while
# unrelated items proceed fully in parallel. Do NOT reuse _IMPORT_JOB_LOCK
# (global/cross-feature) or add any global attachment lock.
_ATTACH_RECORDING_RESERVATIONS_LOCK = threading.Lock()


_ATTACH_RECORDING_RESERVED_ITEMS: set = set()


def _reserve_attach_recording_item(item_id: int) -> bool:
    with _ATTACH_RECORDING_RESERVATIONS_LOCK:
        if item_id in _ATTACH_RECORDING_RESERVED_ITEMS:
            return False
        _ATTACH_RECORDING_RESERVED_ITEMS.add(item_id)
        return True


def _release_attach_recording_item(item_id: int) -> None:
    with _ATTACH_RECORDING_RESERVATIONS_LOCK:
        _ATTACH_RECORDING_RESERVED_ITEMS.discard(item_id)


def _run_item_recording_id_restore(item_id: int, fields: Dict[str, Any], log: List[str], cancel_event=None) -> bool:
    """Undo executor for attach-recording through controlled engine IPC."""
    restore_fields = {
        "mb_trackid": _s((fields or {}).get("mb_trackid", "")).strip().lower(),
        "mb_albumid": _s((fields or {}).get("mb_albumid", "")).strip().lower(),
        "mb_releasegroupid": _s((fields or {}).get("mb_releasegroupid", "")).strip().lower(),
    }
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise AttachRecordingCancelled("rollback cancelled")
        item = lib.get_item(item_id)
        if item is None:
            raise RuntimeError(f"Item {item_id} no longer exists in the library; nothing was restored.")
        album_id = int(getattr(item, "album_id", 0) or 0)
        # A singleton's attach wrote tags without moving the file, and its
        # path was not recorded, so the undo must not move it either. Album
        # tracks keep the tag rewrite + relocation they always had.
        if album_id > 0:
            result = composite_workflows.update_item_metadata(item_id, restore_fields, force_write_tags=True,
                                                             within_transaction=True)
        else:
            result = composite_workflows.update_item_metadata(item_id, restore_fields, write_tags=True,
                                                             within_transaction=True)
        _require_attach_stage_success(result, "rollback recording identity restore")
        if album_id > 0:
            relocate_result = composite_workflows.relocate_album(album_id)
            _require_attach_stage_success(relocate_result, "rollback recording relocation")
        _invalidate_lib_cache()
        log.append(f"  [rollback] Restored recording identity for item {item_id}.")
        return True
    except AttachRecordingCancelled:
        log.append(f"  [rollback] Recording ID restore cancelled for item {item_id}.")
        return False
    except Exception as ex:
        log.append(f"  [rollback] Recording ID restore failed for item {item_id}: {_redact_security_text(str(ex))[:200]}")
        return False


def _reconstruct_track_recording_candidates(item, iid: int, *, listenbrainz: bool = True):
    """Rebuild the current-tag snapshot and enriched MB/AcoustID recording
    candidates for a singleton item -- the same trusted candidate-generation
    pipeline /api/items/<iid>/ai-suggest uses (AcoustID lookup + MusicBrainz
    text search + matching-contract enrichment). attach-recording calls this
    fresh at request time instead of trusting anything the browser sends, so
    the set of Recording IDs it will accept always reflects current backend
    evidence, not a snapshot the client could have held onto or edited."""
    item_path = _item_ai_abs_path(item)
    filename = Path(item_path or _s(item.path)).name
    raw_year = str(item.year or "")
    clean_year = re.match(r'^((?:19|20)\d{2})', raw_year)
    clean_year = clean_year.group(1) if clean_year else raw_year

    current = {
        "title":       item.title       or "",
        "artist":      item.artist      or "",
        "album":       item.album       or "",
        "albumartist": item.albumartist or "",
        "year":        clean_year,
        "genre":       _s(getattr(item, "genre", "")) or "",
        "track":       item.track       or "",
        "label":       _s(getattr(item, "label", "")) or "",
        "mb_trackid":  _s(getattr(item, "mb_trackid", "")) or "",
        "mb_albumid":  _s(getattr(item, "mb_albumid", "")) or "",
        "mb_releasegroupid": _s(getattr(item, "mb_releasegroupid", "")) or "",
        "filename": filename,
        "source_path": item_path,
        "duration_seconds": float(getattr(item, "length", 0) or 0),
        "duration": _format_duration(float(getattr(item, "length", 0) or 0)),
    }

    stem = Path(filename).stem
    stem_clean = re.sub(r'^\d+\s*[-_.]\s*', '', stem).strip()
    search_title  = current["title"] or stem_clean
    search_artist = current["artist"] or current["albumartist"] or ""
    if " - " in search_title:
        parts = search_title.split(" - ", 1)
        candidate_artist, candidate_title = parts[0].strip(), parts[1].strip()
        _junk_patterns = re.compile(
            r'radio|station|channel|network|records|music|media|official|vevo|'
            r'entertainment|group|label|^various',
            re.I)
        if (not search_artist or _junk_patterns.search(search_artist)
                or len(search_artist) > 30):
            search_title  = candidate_title
            search_artist = candidate_artist

    _mb_t, _mb_a = _clean_for_mb(search_title, search_artist)

    # #297 N4: None when AcoustID was not asked or did not answer, so the
    # evaluator sees UNAVAILABLE, never NO_RESULT. Exceptions propagate (the
    # attach route reports matching_evidence_unavailable).
    acoustid_hits = None
    if item_path:
        lookup = _acoustid_lookup_cached_outcome(item_path)
        if lookup.answered:
            acoustid_hits = list(lookup.data or [])
    acoustid_cands = acoustid_hits or []
    mb_text_cands = _mb_recording_search(_mb_t, _mb_a, limit=6)
    if not mb_text_cands and _mb_a:
        mb_text_cands = _mb_recording_search(_mb_t, "", limit=6)
    # No fingerprint answer: add the verified, review-only ListenBrainz mapping.
    # Callers that can only act on fingerprint proof pass listenbrainz=False.
    if listenbrainz and not acoustid_cands:
        mb_text_cands = list(mb_text_cands or []) + listenbrainz_recording_candidates(
            _mb_t, _mb_a, current.get("duration_seconds"))["candidates"]

    mb_candidates = recording_review.merge_recording_candidates(
        acoustid_cands, mb_text_cands, item_path=item_path,
        score_fn=lambda c: _score_track_ai_candidate(current, _mb_t, _mb_a, filename, c),
    )
    recording_review.enrich_and_index(
        mb_candidates,
        lambda c, hits: _enrich_track_ai_candidate(current, c, item_id=iid, acoustid_hits=hits),
        recording_review.acoustid_hits_for(item_path, acoustid_cands) if acoustid_hits is not None else None,
    )
    return current, mb_candidates, item_path, filename


def _artist_library_mbid(artist_name: str) -> str:
    """Prefer the MusicBrainz artist ID already stamped in the Beets library."""
    target = _artist_name_key(artist_name)
    if not target:
        return ""
    counts: Counter = Counter()
    try:
        for ba in lib.albums([]):
            names = [
                _s(getattr(ba, "albumartist", "") or ""),
                _s(getattr(ba, "albumartist_credit", "") or ""),
            ]
            names += _split_beets_multi(_s(getattr(ba, "albumartists", "") or ""))
            names += _split_beets_multi(_s(getattr(ba, "albumartists_credit", "") or ""))
            if target not in {_artist_name_key(n) for n in names if n}:
                continue
            ids = (_split_mbid_values(_s(getattr(ba, "mb_albumartistids", "") or ""))
                   or _split_mbid_values(_s(getattr(ba, "mb_albumartistid", "") or "")))
            counts.update(ids)
    except Exception:
        pass
    return counts.most_common(1)[0][0] if counts else ""


def _db_item_file_exists(raw_path: str) -> bool:
    """DEPRECATED (ARCH-007): Media filesystem checks must not run in Web Manager container."""
    return False


def _fetch_discography(artist_name: str) -> Dict[str, Any]:
    """Fetch + compare discography synchronously (runs in a thread). Returns result dict."""


    # --- Step 1: artist search ---
    mbid = _artist_library_mbid(artist_name)
    mb_artist = artist_name
    if mbid:
        req = _ur.Request(f"https://musicbrainz.org/ws/2/artist/{mbid}?fmt=json",
                          headers={"User-Agent": "BeetsWebControl/1.0"})
        try:
            with provider_boundary.opened("musicbrainz", req, timeout=20) as r:
                adata = json.loads(r.read())
            mb_artist = adata.get("name") or artist_name
        except Exception:
            mbid = ""
    if not mbid:
        q = _up.urlencode({"query": f'artist:"{artist_name}"', "limit": 8, "fmt": "json"})
        req = _ur.Request(f"https://musicbrainz.org/ws/2/artist?{q}",
                          headers={"User-Agent": "BeetsWebControl/1.0"})
        with provider_boundary.opened("musicbrainz", req, timeout=20) as r:
            adata = json.loads(r.read())

        artists = adata.get("artists", [])
        if not artists:
            raise ValueError(f"'{artist_name}' not found on MusicBrainz")

        def _artist_score(a):
            nm = _artist_name_key(a.get("name", ""))
            sn = _artist_name_key((a.get("sort-name") or "").split(",", 1)[0])
            want = _artist_name_key(artist_name)
            if nm == want or sn == want:
                return 100
            if want and (want in nm or nm in want):
                return 75
            return int(a.get("score") or 0)

        artist_hit = max(artists, key=_artist_score)
        mbid      = artist_hit["id"]
        mb_artist = artist_hit.get("name") or artist_name

    # --- Step 2: release-groups (page through, respecting 1 req/s) ---
    rgs: list = []
    offset = 0
    while True:
        time.sleep(1.1)
        p = _up.urlencode({"artist": mbid, "limit": 100, "offset": offset, "fmt": "json"})
        req = _ur.Request(f"https://musicbrainz.org/ws/2/release-group?{p}",
                          headers={"User-Agent": "BeetsWebControl/1.0"})
        try:
            with provider_boundary.opened("musicbrainz", req, timeout=20) as r:
                rdata = json.loads(r.read())
        except Exception:
            break
        batch = rdata.get("release-groups", [])
        rgs.extend(batch)
        if len(batch) < 100:
            break
        offset += 100

    # --- Step 3: compare against disk ---
    # (MUSIC_ROOT is a module-level constant)
    album_index = _artist_album_index(artist_name, mbid)

    have, missing = [], []
    for rg in rgs:
        title     = rg.get("title", "")
        year      = (rg.get("first-release-date") or "")[:4]
        rg_type   = rg.get("primary-type", "Album")
        sec_types = rg.get("secondary-types", [])
        rg_mbid   = rg.get("id", "")
        on_disk, match_reason = _album_title_match(title, album_index, rgid=rg_mbid)
        rec = {"album": title, "year": year, "type": rg_type,
               "subtypes": sec_types, "mbid": rg_mbid,
               "mb_url": f"https://musicbrainz.org/release-group/{rg_mbid}",
               "on_disk": on_disk, "match_reason": match_reason}
        (have if on_disk else missing).append(rec)

    have.sort(   key=lambda r: r["year"] or "9999")
    missing.sort(key=lambda r: r["year"] or "9999")
    return {"ok": True, "mb_artist": mb_artist, "mbid": mbid,
            "have": have, "missing": missing, "total": len(rgs)}


def _artist_names_for_album(album: Dict[str, Any], fallback_artist: str,
                            known_artists: Optional[set] = None) -> List[str]:
    names = _split_beets_multi(album.get("albumartists", ""))
    if len(names) >= 2:
        return names
    names = _split_beets_multi(album.get("albumartists_credit", ""))
    if len(names) >= 2:
        return names
    credit = (
        album.get("albumartist_credit")
        or album.get("albumartist")
        or fallback_artist
    )
    return _split_collab_credit(credit, known_artists)


def _recompute_artist_totals(artist: Dict[str, Any]) -> None:
    # A folder-fragment card's tracks are already rows of its folder's card.
    albums = [a for a in artist.get("albums", []) if not a.get("folder_fragment_of")]
    real_albums = [a for a in albums if not a.get("virtual_appearance")]
    artist["total"] = sum(int(a.get("track_count") or len(a.get("tracks", []))) for a in albums)
    artist["imported"] = sum(
        int(a.get("track_count") or len(a.get("tracks", [])))
        - int(a.get("not_imported") or 0)
        - int(a.get("missing") or 0)
        - int(a.get("path_unavailable") or 0)
        for a in real_albums
    )
    artist["not_imported"] = sum(int(a.get("not_imported") or 0) for a in real_albums)
    artist["missing"] = sum(int(a.get("missing") or 0) for a in real_albums)
    artist["path_unavailable"] = sum(int(a.get("path_unavailable") or 0) for a in real_albums)


def _artist_display_key(name: Any) -> str:
    """Grouping key for Library artist entries: UUID stamp stripped, Unicode
    NFKC + dash/quote normalized, casefolded, whitespace collapsed."""
    bare = _artist_folder_name_without_mbid(_s(name))
    return _artist_alias_key(unicodedata.normalize("NFKC", bare))


def _merge_singles_buckets(albums: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One singles bucket per artist (one real, one virtual appearance), rows
    deduplicated, and no album completeness on it: a singleton's tracktotal is
    its source album's, never the bucket's (owner rule)."""
    rest, groups = [], {}
    for album in albums:
        if album.get("singles_bucket"):
            groups.setdefault(bool(album.get("virtual_appearance")), []).append(album)
        else:
            rest.append(album)
    for buckets in groups.values():
        rows, seen = [], set()
        for t in (t for album in buckets for t in album.get("tracks") or []):
            key = (t.get("id"), t.get("path")) if not t.get("id") else t.get("id")
            if key not in seen:
                seen.add(key)
                rows.append(t)
        missing = sum(1 for t in rows if t.get("missing"))
        bucket = {**buckets[0], "tracks": rows, "track_count": len(rows), "expected_track_count": 0,
                  "missing": missing,
                  "not_imported": sum(1 for t in rows if is_not_imported(t)),
                  "path_unavailable": sum(1 for t in rows if t.get("status") == "path_unavailable")}
        bucket.update(_fast_album_mb_health_fields(rows, 0, missing))
        rest.append(bucket)
    return rest


def _merge_same_name_artists(result: List[Dict[str, Any]]) -> None:
    """Collapse artist entries that display as the same name into one.

    Entries come from distinct artist folders (full builder) or distinct raw
    albumartist strings (fast builder), so "Foo", "foo", "Foo " and a stamped
    "Foo (<mbid>)" folder each became a separate Library artist. Display only:
    nothing on disk or in Beets changes. A group whose albums carry more than
    one distinct mb_albumartistid is left as-is, so artists with different
    MBIDs are never merged.
    """
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for artist in result:
        groups[_artist_display_key(artist.get("name"))].append(artist)
    merged: List[Dict[str, Any]] = []
    for entries in groups.values():
        mbids = {
            _s(album.get("mb_albumartistid")).strip().lower()
            for entry in entries for album in entry.get("albums", [])
        } - {""}
        # A folder stamp is an MBID too; the display key strips it, so count it here.
        for entry in entries:
            for text in (_s(entry.get("path")).replace("\\", "/").rsplit("/", 1)[-1], _s(entry.get("name"))):
                stamp = _STAMP_UUID_IN_NAME_RE.search(text)
                if stamp:
                    mbids.add(stamp.group(0).strip(" {}()").lower())
        if len(entries) < 2 or len(mbids) > 1:
            merged.extend(entries)
            continue
        # Keep the spelling (and folder path) that carries the most tracks.
        primary = dict(max(entries, key=lambda e: (
            sum(int(a.get("track_count") or 0) for a in e.get("albums", [])),
            bool(e.get("path")),
        )))
        primary["albums"] = [album for entry in entries for album in entry.get("albums", [])]
        primary["albums"] = _merge_singles_buckets(primary["albums"])
        # Keep an empty stamped/duplicate folder's health signal after the merge.
        primary["empty_artist_folder"] = any(
            e.get("empty_artist_folder") or not e.get("albums") for e in entries)
        _recompute_artist_totals(primary)
        merged.append(primary)
    result[:] = merged


def _collab_album_key(album: Dict[str, Any]) -> tuple:
    return (album.get("album_id") or 0, album.get("aldir") or "", "" if album.get("album_id") else album.get("album"))


def _apply_collaboration_album_views(result: List[Dict[str, Any]]) -> None:
    """Show multi-artist albums under each credited artist without copying files.

    The first credited artist becomes the primary display location, mirroring
    Lidarr's practical behavior. Other credited artists get virtual appearances.
    """
    by_name: Dict[str, Dict[str, Any]] = {_artist_display_key(a["name"]): a for a in result}
    known = {a["name"] for a in result}
    pending_adds: List[tuple] = []

    for artist in list(result):
        kept = []
        for album in artist.get("albums", []):
            names = _artist_names_for_album(album, artist["name"], known)
            if len(names) < 2:
                kept.append(album)
                continue

            primary = names[0]
            album["credited_artists"] = names
            album["primary_artist"] = primary
            album["collaboration"] = True

            source_name = artist["name"]
            source_is_credit_bucket = source_name.casefold() not in {n.casefold() for n in names}
            if source_is_credit_bucket:
                base = dict(album)
                base["virtual_appearance"] = False
                base["source_artist_bucket"] = source_name
                pending_adds.append((primary, base))
                for other in names[1:]:
                    clone = dict(album)
                    clone["virtual_appearance"] = True
                    clone["source_artist_bucket"] = source_name
                    pending_adds.append((other, clone))
                continue

            if source_name.casefold() == primary.casefold():
                kept.append(album)
                for other in names[1:]:
                    clone = dict(album)
                    clone["virtual_appearance"] = True
                    clone["source_artist_bucket"] = source_name
                    pending_adds.append((other, clone))
            else:
                album["virtual_appearance"] = True
                kept.append(album)
                base = dict(album)
                base["virtual_appearance"] = False
                base["source_artist_bucket"] = source_name
                pending_adds.append((primary, base))
        artist["albums"] = kept

    for target_name, album in pending_adds:
        target = by_name.get(_artist_display_key(target_name))
        if not target:
            target = {
                "name": target_name,
                "albums": [],
                "total": 0,
                "imported": 0,
                "not_imported": 0,
                "missing": 0,
                "virtual_artist": True,
            }
            by_name[_artist_display_key(target_name)] = target
            result.append(target)
        # One album can have a card per folder (e.g. "Soul Rebels (1970)" and
        # "Soul Rebels (2004)"): key on album AND folder, or the second card --
        # and its tracks -- vanished from the Library.
        album_key = _collab_album_key(album)
        # Singles buckets never collide: the target's own bucket absorbs this one below.
        if not album.get("singles_bucket") and any(
                _collab_album_key(a) == album_key for a in target.get("albums", [])):
            continue
        target["albums"].append(album)

    result[:] = [a for a in result if a.get("albums")]
    for artist in result:
        artist["albums"] = _merge_singles_buckets(artist["albums"])
        artist["albums"].sort(key=lambda a: (
            a.get("virtual_appearance", False),
            a.get("year") or 0,
            _s(a.get("album", "")).casefold(),
        ))
        _recompute_artist_totals(artist)


# ── Library cache ─────────────────────────────────────────────────────────────
# Display name of the per-artist card that holds singletons and loose files. It is
# not an album: the card carries "singles_bucket": True so the UI can say so.
SINGLES_BUCKET_LABEL = "Singles & loose tracks"
_SINGLES_ENTRY = object()  # _build_library_payload's walk entry for that bucket

# The Library snapshot (backend/library_snapshot.py; ARCH-031). Page loads
# serve it and never walk the disk; jobs below keep it current.
_SNAPSHOT_DEDUPE_KEY = "library-snapshot"   # full and targeted updates share it: one walk at a time
_SNAPSHOT_JOB_TYPE = "library-snapshot"
_SNAPSHOT_TICK_SECONDS = 10.0
_SNAPSHOT_STARTUP_DELAY = 5.0
_SNAPSHOT_MAX_SLOT_AHEAD = 25 * 3600.0 + 60  # the next daily slot is never further (a 25 h DST day)
# A due full walk waits while one of these runs (bounded by LIBRARY_SNAPSHOT_DEFER_MAX_HOURS).
_SNAPSHOT_CONFLICT_TYPES = frozenset({"maintenance-runner", "acquisition-queue-build"})
# Mutated in place, never rebound. ``listings`` is the folder-listing memo the
# builder reuses, ``item_paths`` the Beets item paths the snapshot was built
# from and ``top_mtimes`` the top-level folder dates it saw.
_snapshot_store: Dict[str, Any] = {"listings": {}, "item_paths": {}, "top_mtimes": {}, "full_built_at": 0.0}
_snapshot_runtime: Dict[str, Any] = {"loaded": False, "persist": False, "state": {}, "last_targeted_at": 0.0,
                                     "targeted_failures": 0}
_snapshot_walk_lock = threading.Lock()     # every walk, job or inline
_snapshot_state_lock = threading.RLock()


def _library_no_mb_album_matches_folder(album_id: int, folder_path: str) -> bool:
    """True when a missing-MBID album row maps wholly to the requested folder."""
    try:
        aid = int(album_id or 0)
    except Exception:
        return False
    raw_folder = _s(folder_path).strip()
    if aid <= 0 or not raw_folder:
        return False

    folder = Path(raw_folder).resolve(strict=False)
    if not _path_is_under(folder, MUSIC_ROOT):
        return False

    try:
        album_row = composite_workflows.get_album(aid)
        if not album_row or _s(album_row.get("mb_albumid")).strip():
            return False
        rows = composite_workflows.find_all_items_by_album_id(aid)
    except BeetsUnavailableError:
        raise
    except Exception:
        return False

    if not rows:
        return False

    item_paths = set()
    for row in rows:
        raw_path = _s(row["path"])
        if not raw_path:
            return False
        abs_path = Path(raw_path)
        if not abs_path.is_absolute():
            abs_path = MUSIC_ROOT / raw_path
        abs_path = abs_path.resolve(strict=False)
        if not _path_is_under(abs_path, folder):
            return False
        item_paths.add(abs_path)

    # N2: "every item is under the folder" also holds for the artist folder
    # (or any ancestor), which would sweep sibling albums into the delete.
    # The folder must be the album's own folder: the deepest folder holding
    # all its items, one disc level stripped ...
    try:
        own = Path(os.path.commonpath([str(p.parent) for p in item_paths]))
    except ValueError:
        return False
    if re.match(r'^(?:disc|cd|disk)\s*\d+$', own.name, re.I):
        own = own.parent
    if own != folder:
        return False
    # ... and every audio file in it must be one of this album's items.
    # Walk `own` (derived from the album's Beets item paths, equal to
    # `folder` here), not the request-supplied path (CodeQL #1418).
    try:
        for p in own.rglob("*"):
            if p.suffix.lower() in AUDIO_EXT and p.is_file() and p.resolve(strict=False) not in item_paths:
                return False
    except OSError:
        return False
    return True


def _delete_review_source_folder(src_path: str, log: list,
                                 confirmed_wrong_library_folder: bool = False,
                                 album_id: int = 0) -> Dict[str, Any]:
    """Delete a pending-review source folder via engine-owned transaction."""
    plan_req = {
        "path": src_path,
        "action": "delete_folder",
        "allow_delete": True,
        "album_id": album_id,
        "confirmed_wrong_library_folder": confirmed_wrong_library_folder,
    }
    plan_res = composite_workflows.plan_import_review_cleanup(plan_req)
    if not plan_res.get("ok"):
        raise ValueError(plan_res.get("error", "Failed to create folder deletion plan."))

    op_id = plan_res.get("operation_id")
    if plan_res.get("library_paths_quarantined"):
        log.append("  Folder is inside the music library: its files are quarantined, not deleted.")
    apply_res = composite_workflows.apply_import_review_cleanup(
        op_id, approved_by="operator request (review source folder delete)")
    for l in apply_res.get("log", []):
        log.append(f"  {l}")
    if not apply_res.get("ok"):
        raise ValueError(
            f"{apply_res.get('error', 'Failed to apply folder deletion plan.')} "
            f"(status {apply_res.get('status')}, operation {op_id})")

    try:
        _remove_pending_review_for_path(src_path, log)
    except Exception as ex:
        log.append(f"  Pending Review cleanup warning: {ex}")

    deleted_files = apply_res.get("deleted", [])
    moved_files = apply_res.get("moved", [])
    return {
        "operation_id": op_id,
        "deleted": deleted_files,
        "quarantined": moved_files,
        "files_removed": len(deleted_files) + len(moved_files),
        "status": apply_res.get("status") or "Completed",
    }


def _representative_tracktotal(values: List[int]) -> int:
    counts = Counter(v for v in values if v > 0 and v < 300)
    if not counts:
        return 0
    top_count = max(counts.values())
    return max(value for value, count in counts.items() if count == top_count)


def _expected_track_count_from_library_rows(tracks: List[Dict[str, Any]]) -> int:
    """Best-effort expected album track count from Beets per-disc track totals."""
    per_disc: Dict[int, List[int]] = {}
    for track in tracks:
        try:
            track_total = int(track.get("tracktotal") or 0)
            disc = int(track.get("disc") or 1)
        except Exception:
            continue
        if track_total > 0 and track_total < 300:
            per_disc.setdefault(disc, []).append(track_total)
    return sum(_representative_tracktotal(values) for values in per_disc.values()) if per_disc else 0


def _library_album_is_disk_only(album: Dict[str, Any]) -> bool:
    try:
        album_id = int(album.get("album_id") or 0)
    except Exception:
        album_id = 0
    not_imported = int(album.get("not_imported") or 0)
    if album.get("singles_bucket"):  # disk-only only when it holds no Beets singleton
        return not_imported > 0 and not_imported >= int(album.get("track_count") or 0)
    return album_id <= 0 and not_imported > 0


def _library_recompute_artist_counts(artist: Dict[str, Any]) -> Dict[str, Any]:
    next_artist = dict(artist)
    albums = list(next_artist.get("albums") or [])
    counted = [album for album in albums if not album.get("folder_fragment_of")]  # see _recompute_artist_totals
    total = sum(int(album.get("track_count") or len(album.get("tracks") or [])) for album in counted)
    missing = sum(int(album.get("missing") or 0) for album in counted)
    not_imported = sum(int(album.get("not_imported") or 0) for album in counted)
    path_unavailable = sum(int(album.get("path_unavailable") or 0) for album in counted)
    next_artist["total"] = total
    next_artist["missing"] = missing
    next_artist["not_imported"] = not_imported
    next_artist["path_unavailable"] = path_unavailable
    next_artist["imported"] = max(0, total - missing - not_imported - path_unavailable)
    next_artist["empty_artist_folder"] = not albums
    return next_artist


def _library_payload_for_response(payload: Dict[str, Any], include_tracks: bool = False,
                                  include_disk_only: bool = False) -> Dict[str, Any]:
    """Return the library payload in summary form unless full track rows were requested."""
    if include_tracks:
        out = dict(payload)
        if not include_disk_only:
            artists = []
            for artist in out.get("artists") or []:
                next_artist = dict(artist)
                next_artist["albums"] = [
                    album for album in next_artist.get("albums") or []
                    if not _library_album_is_disk_only(album)
                ]
                if next_artist["albums"]:
                    artists.append(_library_recompute_artist_counts(next_artist))
            out["artists"] = artists
            out["stats"] = _library_stats_for_artists(artists)
        out["tracks_included"] = True
        return out

    slim = dict(payload)
    slim_artists: List[Dict[str, Any]] = []
    for artist in payload.get("artists") or []:
        next_artist = dict(artist)
        next_albums = []
        for album in artist.get("albums") or []:
            next_album = dict(album)
            try:
                album_id = int(next_album.get("album_id") or 0)
            except Exception:
                album_id = 0
            if album_id > 0 and "tracks" in next_album:
                next_album.pop("tracks", None)
                next_album["tracks_deferred"] = True
            if not include_disk_only and _library_album_is_disk_only(next_album):
                continue
            next_albums.append(next_album)
        if not next_albums:
            continue
        next_artist["albums"] = next_albums
        slim_artists.append(_library_recompute_artist_counts(next_artist))
    slim["artists"] = slim_artists
    slim["stats"] = _library_stats_for_artists(slim_artists)
    slim["tracks_included"] = False
    return slim


def _library_stats_for_artists(artists: List[Dict[str, Any]]) -> Dict[str, int]:
    """Summary counts for the artists/albums tree produced by
    _build_library_payload(). Each entry in an artist's "albums" list is a
    disk-folder-derived CARD, not necessarily a real Beets album:

    - A card with album_id > 0 is a real Beets album. The same album_id can
      legitimately appear on more than one card (its tracks split across
      more than one disk folder, e.g. a reissue alongside the original) --
      count it once, not once per card.
    - A card with album_id == 0 and not_imported == 0 has no Beets album
      row, but every track on it IS imported -- a genuine singleton (or a
      synthetic SINGLES_BUCKET_LABEL bucket of singletons). This is not a fake
      extra album; its tracks count toward the track total, not the album
      total.
    - A card with album_id == 0 and not_imported > 0 is genuinely disk-only
      (no Beets album row, at least one file never imported). Reported
      separately, never folded into "albums" or "tracks".

    Prior behavior counted every non-virtual card as "1 album" and summed
    every card's track_count into "tracks" -- so singleton pseudo-albums
    inflated the album count (roughly 1 per singleton), the same album
    split across multiple disk folders was counted multiple times, and
    disk-only content leaked into "tracks" whenever it reached this
    function unfiltered. Fixed by keying album identity on album_id and
    routing singleton/disk-only cards to their own counts instead.
    """
    album_ids_seen: set = set()
    tracks_total = 0
    singleton_tracks = 0
    disk_only_albums = 0
    disk_only_tracks = 0
    path_unavailable_tracks = 0

    for artist in artists:
        for album in artist.get("albums", []):
            if album.get("virtual_appearance"):
                continue
            try:
                album_id = int(album.get("album_id") or 0)
            except Exception:
                album_id = 0
            track_count = int(album.get("track_count") or len(album.get("tracks") or []))
            not_imported = int(album.get("not_imported") or 0)
            if not album.get("folder_fragment_of"):
                path_unavailable_tracks += int(album.get("path_unavailable") or 0)

            if album_id > 0:
                album_ids_seen.add(album_id)
                if album.get("folder_fragment_of"):
                    continue  # its tracks are already counted as rows of its folder's card
                # track_count is the card's total file count -- imported +
                # not-yet-imported extras + missing-on-disk (see
                # _build_library_payload: "track_count": len(tracks), where
                # `tracks` includes not-imported files sitting alongside a
                # real album). Only the imported+missing portion represents
                # actual Beets item rows; extra not-imported files on disk
                # must not inflate the track total for a real album.
                tracks_total += track_count - not_imported
            elif album.get("singles_bucket"):
                # Never an album: Beets singletons count as tracks, loose files as disk-only tracks.
                singleton_tracks += track_count - not_imported
                tracks_total += track_count - not_imported
                disk_only_tracks += not_imported
            elif not_imported > 0:
                disk_only_albums += 1
                disk_only_tracks += track_count
            else:
                singleton_tracks += track_count
                tracks_total += track_count

    return {
        "artists": len(artists),
        "albums": len(album_ids_seen),
        "tracks": tracks_total,
        "singleton_tracks": singleton_tracks,
        "disk_only_albums": disk_only_albums,
        "disk_only_tracks": disk_only_tracks,
        "path_unavailable_tracks": path_unavailable_tracks,
    }


# The Beets fields _library_track_dict reads: the paged /api/library read fetches
# only these (C2). Add a field here when _library_track_dict starts using it.
_LIBRARY_TRACK_FIELDS = ("id", "album_id", "path", "title", "track", "disc", "tracktotal", "disctotal",
                         "mb_trackid", "length")


def _library_track_dict(item, resolver: Optional[PathRootResolver] = None) -> Dict[str, Any]:
    """One Beets item as a Library track row. Pass one ``resolver`` for a
    whole album or page so a stored path outside MUSIC_ROOT is probed once
    per folder (C7)."""
    get_val = (lambda k, d=None: item.get(k, d)) if isinstance(item, dict) else (lambda k, d=None: getattr(item, k, d))
    raw_path = _s(get_val("path", "") or "")
    abs_path = to_absolute(raw_path, str(MUSIC_ROOT)) if raw_path else raw_path
    exists = bool(abs_path and any(os.path.exists(alt) for alt in spellings(abs_path)))
    found = "" if exists or not abs_path else (resolver or PathRootResolver(str(MUSIC_ROOT))).locate(abs_path)
    length = get_val("length", None)
    try:
        length_value = float(length or 0) or None
    except Exception:
        length_value = None
    row = {
        "id": int(get_val("id", 0) or 0),
        "album_id": int(get_val("album_id", 0) or 0),
        "path": abs_path or raw_path,
        "title": _s(get_val("title", "") or (Path(raw_path).stem if raw_path else "")),
        "track": int(get_val("track", 0) or 0),
        "disc": int(get_val("disc", 0) or 1),
        "tracktotal": int(get_val("tracktotal", 0) or 0),
        "disctotal": int(get_val("disctotal", 0) or 0),
        "ok": exists,
        "missing": not exists and not found,
        "imported": True,
        "disk_only": False,
        "status": "imported" if exists else ("path_unavailable" if found else "missing_file"),
        "mb_trackid": _s(get_val("mb_trackid", "") or ""),
        "length": length_value,
        **({"found_path": found, "unavailable_reason": "outside_music_root"} if found else {}),
        **({} if exists or found else {"unavailable_reason": "file_missing"}),
    }
    return row


# ── Library snapshot: updates, schedule, status ──────────────────────────────

def _snapshot_root() -> str:
    return str(MUSIC_ROOT).replace("\\", "/").rstrip("/") or "/"


def _snapshot_state() -> Dict[str, Any]:
    return _snapshot_runtime["state"]


def _snapshot_save_state() -> None:
    if _snapshot_runtime["persist"]:
        with _snapshot_state_lock:
            library_snapshot.save_state(dict(_snapshot_state()))


def _ensure_snapshot_loaded() -> None:
    """Load the saved snapshot and schedule state once per process. Writes
    nothing (the tick saves the state). A walk the last process died in is
    recorded as failed, and its retry is put behind the backoff."""
    if _snapshot_runtime["loaded"]:
        return
    with _snapshot_state_lock:
        if _snapshot_runtime["loaded"]:
            return
        now = time.time()
        state = library_snapshot.load_state() if _snapshot_runtime["persist"] else {}
        if state.get("full_running_since"):
            attempts = int(state.get("attempts") or 0) + 1
            delay = library_snapshot.retry_delay(attempts)
            state.update(attempts=attempts, last_error="interrupted by a restart", full_running_since=None,
                         retry_at=(now + delay) if delay is not None else None)
            last = dict(state.get("last_run") or {})
            if last.get("status") == "running":
                last.update(status="interrupted", finished_at=now, error="interrupted by a restart")
                state["last_run"] = last
        if not state.get("next_full_at") or float(state["next_full_at"]) <= now \
                or float(state["next_full_at"]) > now + _SNAPSHOT_MAX_SLOT_AHEAD:
            # A run missed while Web Manager was stopped waits for the next slot:
            # a start never walks the whole library while a snapshot exists.
            state["next_full_at"] = library_snapshot.next_daily(now, *library_snapshot.full_time())
        _snapshot_runtime["state"] = state
        record = library_snapshot.load_snapshot() if _snapshot_runtime["persist"] else None
        if record is not None and library_cache.snapshot()[0] is None:
            try:
                restored = dict(
                    listings=library_snapshot.decode_listings(record.get("listings")),
                    item_paths={str(k): _s(v) for k, v in (record.get("item_paths") or {}).items()},
                    top_mtimes={str(k): int(v) for k, v in (record.get("top_mtimes") or {}).items()},
                    full_built_at=float(record.get("full_built_at") or 0.0))
                built_at = float(record.get("built_at") or now)
            except (AttributeError, TypeError, ValueError) as exc:  # damaged fields: rebuild, never fail page loads
                _app_logger.warning("Library snapshot file damaged (%s); it will be rebuilt", type(exc).__name__)
                record = None
            if record is not None:
                library_cache.store(record["payload"], ts=built_at)
                _snapshot_store.update(**restored)
        _snapshot_runtime["loaded"] = True


def _library_snapshot_running() -> Optional[Any]:
    try:
        return jobs.find_duplicate({"dedupe_key": _SNAPSHOT_DEDUPE_KEY})
    except Exception:  # a status hint only
        return None


def _snapshot_conflicting_job() -> Optional[Any]:
    """A running import, Clean All or Find Music build (a full walk waits for it)."""
    for job in jobs.all():
        if job.status != "running":
            continue
        meta = getattr(job, "metadata", {}) or {}
        jtype = _s(meta.get("type"))
        if jtype in _SNAPSHOT_CONFLICT_TYPES or "import" in jtype or _s(meta.get("category")) == "import":
            return job
    return None


def _drop_listings_under(listings: Dict[str, Any], root: str, tops: Iterable[str]) -> None:
    prefixes = [f"{root}/{t}" for t in tops if t]
    if not prefixes:
        return
    for key in list(listings):
        norm = key.replace("\\", "/")  # the builder keys by str(Path): backslashes on Windows
        if any(norm == pre or norm.startswith(pre + "/") for pre in prefixes):
            del listings[key]


def _run_library_snapshot_update(scope: str, trigger: str, log: List[str]) -> Dict[str, Any]:
    """Build the snapshot (scope "full": every folder; "targeted": only the
    top-level folders that changed) and store it. The caller holds
    _snapshot_walk_lock. Changes recorded after this starts stay pending, so
    exactly one follow-up update applies them."""
    _ensure_snapshot_loaded()
    root = _snapshot_root()
    started, t0 = time.time(), time.monotonic()
    state = _snapshot_state()
    with _snapshot_state_lock:
        state["last_run"] = {"scope": scope, "trigger": trigger, "status": "running", "started_at": started}
        if scope == "full":
            state["full_running_since"] = started
    _snapshot_save_state()
    _pending, named = library_cache.take_pending()
    dirty: set = set()
    try:
        items = list(lib.items([], fields=_LIBRARY_ITEM_FIELDS))
        new_paths = {str(int(getattr(i, "id", 0) or 0)): _s(i.path) for i in items}
        old_paths = _snapshot_store["item_paths"]
        added = set(new_paths) - set(old_paths)
        removed = set(old_paths) - set(new_paths)
        moved = {k for k in set(new_paths) & set(old_paths) if new_paths[k] != old_paths[k]}
        mtimes = library_snapshot.top_level_mtimes(root) or {}
        folders_changed = library_snapshot.changed_top_folders(_snapshot_store["top_mtimes"], mtimes)
        if scope == "full":
            listings: Dict[str, Any] = {}
        else:
            listings = dict(_snapshot_store["listings"])
            for p in named:
                dirty.add(library_snapshot.top_folder(p, root))
            for k in added | moved:
                dirty.add(library_snapshot.top_folder(new_paths[k], root))
            for k in removed | moved:
                dirty.add(library_snapshot.top_folder(old_paths[k], root))
            dirty |= folders_changed
            dirty.discard(None)
            dirty.discard("")
            _drop_listings_under(listings, root, dirty)
            listings.pop(root, None)
            listings.pop(str(MUSIC_ROOT), None)
        io: Dict[str, int] = {}
        payload = _build_library_payload(listings=listings, items=items, io=io)
    except Exception as exc:
        library_cache.requeue(named)  # nothing applied: the next update retries them
        finished = time.time()
        with _snapshot_state_lock:
            state["last_run"] = {**state["last_run"], "status": "failed", "finished_at": finished,
                                 "duration_seconds": round(finished - started, 2), "error": type(exc).__name__}
            if scope == "full":
                attempts = int(state.get("attempts") or 0) + 1
                delay = library_snapshot.retry_delay(attempts)
                if delay is None and library_cache.snapshot()[0] is None:
                    delay = library_snapshot.retry_delay(library_snapshot.RETRY_MAX_ATTEMPTS)
                state.update(attempts=attempts, last_error=type(exc).__name__, full_running_since=None,
                             retry_at=(finished + delay) if delay is not None else None, deferred_since=None,
                             deferred_reason="",
                             next_full_at=max(float(state.get("next_full_at") or 0),
                                              library_snapshot.next_daily(finished, *library_snapshot.full_time())))
            else:
                _snapshot_runtime["targeted_failures"] += 1
                _snapshot_runtime["last_targeted_at"] = finished
        _snapshot_save_state()
        raise
    library_cache.store(payload)
    built_at = library_cache.ts
    _snapshot_store.update(listings=listings, item_paths=new_paths, top_mtimes=mtimes)
    if scope == "full":
        _snapshot_store["full_built_at"] = built_at
    size = 0
    if _snapshot_runtime["persist"]:
        try:
            size = library_snapshot.save_snapshot({
                "built_at": built_at, "full_built_at": _snapshot_store["full_built_at"], "payload": payload,
                "listings": library_snapshot.encode_listings(listings), "item_paths": new_paths,
                "top_mtimes": mtimes})
        except (OSError, TypeError, ValueError) as exc:
            _app_logger.warning("Library snapshot not saved: %s", type(exc).__name__)
    stats = _library_stats_for_artists(payload.get("artists") or [])
    finished = time.time()
    run = {
        "scope": scope, "trigger": trigger, "status": "success", "started_at": started, "finished_at": finished,
        "duration_seconds": round(time.monotonic() - t0, 2),
        "folders_examined": int(io.get("folders_listed", 0)), "entries_read": int(io.get("entries_read", 0)),
        "top_folders_rescanned": len(mtimes) if scope == "full" else len(dirty),
        "discrepancies": {
            "missing_files": sum(int(a.get("missing") or 0) for a in payload.get("artists") or []),
            "disk_only_albums": stats["disk_only_albums"],
            "path_unavailable": stats["path_unavailable_tracks"]},
        "changes": {"items_added": len(added), "items_removed": len(removed), "items_moved": len(moved),
                    "folders_changed": len(folders_changed), "paths_reported": len(named)},
        "snapshot_bytes": size or library_snapshot.snapshot_file_size(),
    }
    with _snapshot_state_lock:
        state["last_run"] = run
        state["last_success_at"] = finished
        if scope == "full":
            state.update(last_full_success_at=finished, attempts=0, retry_at=None, last_error="",
                         full_running_since=None, deferred_since=None, deferred_reason="",
                         next_full_at=max(float(state.get("next_full_at") or 0),
                                          library_snapshot.next_daily(finished, *library_snapshot.full_time())))
            if float(state.get("manual_requested_at") or 0) <= started:
                state["manual_requested_at"] = None
        else:
            _snapshot_runtime["last_targeted_at"] = finished
            _snapshot_runtime["targeted_failures"] = 0
    _snapshot_save_state()
    log.append(
        f"{'Full rescan' if scope == 'full' else 'Update'} ({trigger}): {run['folders_examined']} folder(s) read, "
        f"{run['top_folders_rescanned']} top-level folder(s) rescanned, {len(added)} item(s) added, "
        f"{len(removed)} removed, {len(moved)} moved; {run['discrepancies']['missing_files']} missing file(s), "
        f"{stats['disk_only_albums']} disk-only album(s); {run['duration_seconds']} s.")
    return {k: v for k, v in run.items() if k != "status"}


def _library_snapshot_job(scope: str, trigger: str):
    def body(log, cancel_event=None):
        with _snapshot_walk_lock:
            return _run_library_snapshot_update(scope, trigger, log)
    return body


def _start_library_snapshot_job(scope: str, trigger: str) -> Optional[Any]:
    """Start a full or targeted update as a job_engine job; None when one is
    already running (the shared dedupe key) or admission is draining."""
    try:
        return jobs.start_python(
            _library_snapshot_job(scope, trigger),
            label="Library disk reconciliation (full)" if scope == "full" else "Library disk reconciliation (changed folders)",
            metadata={"type": _SNAPSHOT_JOB_TYPE, "category": "library", "mutating": False,
                      "dedupe_key": _SNAPSHOT_DEDUPE_KEY, "scope": scope, "trigger": trigger})
    except DuplicateJobError:
        return None
    except Exception as exc:  # AdmissionDrainingError and friends: the next tick tries again
        _app_logger.info("Library snapshot update not started: %s", type(exc).__name__)
        return None


def _maybe_start_full(now: float) -> Optional[str]:
    """Start the full walk that is due (manual, retry or scheduled), unless an
    import, Clean All or Find Music build runs and the deferral bound has not
    passed. Returns what happened, or None when no full walk is due."""
    state = _snapshot_state()
    if float(state.get("next_full_at") or 0) > now + _SNAPSHOT_MAX_SLOT_AHEAD:  # the clock was set back
        with _snapshot_state_lock:
            state["next_full_at"] = library_snapshot.next_daily(now, *library_snapshot.full_time())
    if state.get("manual_requested_at"):
        trigger = "manual"
    elif state.get("retry_at") and now >= float(state["retry_at"]):
        trigger = "retry"
    elif library_snapshot.auto_enabled() and now >= float(state.get("next_full_at") or 0):
        trigger = "scheduled"
    else:
        return None
    conflict = _snapshot_conflicting_job()
    with _snapshot_state_lock:
        since = state.get("deferred_since")
        if conflict is not None and (not since or now - float(since) < library_snapshot.defer_max_seconds()):
            if not since:
                state["deferred_since"] = now
            state["deferred_reason"] = _s(conflict.label or (conflict.metadata or {}).get("type"))
            changed = True
        else:
            changed = False
    if changed:
        _snapshot_save_state()
        return "deferred"
    if _start_library_snapshot_job("full", trigger) is None:
        return "busy"
    if trigger == "scheduled":
        with _snapshot_state_lock:
            state["next_full_at"] = library_snapshot.next_daily(now, *library_snapshot.full_time())
        _snapshot_save_state()
    return "started"


def _library_snapshot_tick(now: Optional[float] = None) -> str:
    """One scheduler tick (jobs.every). Cheap when nothing is due: it reads no
    folder. Returns what it did (for tests and the log)."""
    _ensure_snapshot_loaded()
    now = time.time() if now is None else now
    state = _snapshot_state()
    root = _snapshot_root()
    have_snapshot = library_cache.snapshot()[0] is not None
    saved = False
    if have_snapshot and library_snapshot.auto_enabled():
        interval = library_snapshot.mtime_check_seconds()
        check = state.get("last_folder_check") or {}
        if interval > 0 and now - float(check.get("at") or 0) >= interval:
            current = library_snapshot.top_level_mtimes(root)
            changed = sorted(library_snapshot.changed_top_folders(_snapshot_store["top_mtimes"], current)) \
                if current is not None else []
            state["last_folder_check"] = {"at": now, "changed": len(changed), "ok": current is not None}
            if changed:
                library_cache.mark_changed(f"{root}/{name}" for name in changed)
            saved = True
        poll = library_snapshot.lidarr_poll_seconds()
        lid = state.get("lidarr") or {}
        if poll > 0 and library_snapshot.lidarr_configured() and now >= float(lid.get("next_poll_at") or 0):
            touched = library_snapshot.poll_lidarr(state, _snapshot_store["top_mtimes"].keys(), now=now)
            if touched:
                library_cache.mark_changed(f"{root}/{name}" for name in touched)
            saved = True
    if saved:
        _snapshot_save_state()
    if _library_snapshot_running() is not None:
        return "running"
    if not have_snapshot:
        retry_at = state.get("retry_at")
        if retry_at and now < float(retry_at):
            return "waiting-retry"
        return "started-initial" if _start_library_snapshot_job("full", "initial") is not None else "busy"
    full = _maybe_start_full(now)
    if full in ("started", "busy"):
        return f"full-{full}"
    if library_cache.has_pending() and now - float(_snapshot_runtime["last_targeted_at"]) \
            >= library_snapshot.targeted_gap(_snapshot_runtime["targeted_failures"]):
        return "started-targeted" if _start_library_snapshot_job("targeted", "change") is not None else "busy"
    return full or "idle"


def start_library_snapshot_schedule():
    """Server entrypoint: persist the snapshot and keep it current on the job
    store's scheduler. A second call is a no-op."""
    if not _snapshot_runtime["persist"]:
        _snapshot_runtime.update(persist=True, loaded=False)  # (re)load the saved snapshot and state
    try:
        return jobs.every(_SNAPSHOT_JOB_TYPE, _SNAPSHOT_TICK_SECONDS, _library_snapshot_tick,
                          initial_delay=_SNAPSHOT_STARTUP_DELAY)
    except ValueError:
        return None


def request_library_full_rescan() -> Dict[str, Any]:
    """POST /api/library/snapshot/rescan: ask for a full walk now. It runs at
    once, or after the running update, or (deferred, bounded) after a running
    import, Clean All or Find Music build."""
    _ensure_snapshot_loaded()
    running = _library_snapshot_running()
    if running is not None and _s((running.metadata or {}).get("scope")) == "full":
        return {"ok": True, "status": "already_running", "job_id": running.job_id}
    with _snapshot_state_lock:
        _snapshot_state()["manual_requested_at"] = time.time()
    _snapshot_save_state()
    if running is not None:
        return {"ok": True, "status": "queued"}
    outcome = _maybe_start_full(time.time())
    job = _library_snapshot_running()
    return {"ok": True, "status": outcome or "queued", **({"job_id": job.job_id} if job is not None else {})}


def library_snapshot_status() -> Dict[str, Any]:
    """GET /api/library/snapshot/status (System > Maintenance)."""
    _ensure_snapshot_loaded()
    state = dict(_snapshot_state())
    payload, built_at = library_cache.snapshot()
    running = _library_snapshot_running()
    lid = dict(state.get("lidarr") or {})
    return {
        "ok": True,
        "status": _snapshot_status_word(payload is not None, running),
        "snapshot": {"exists": payload is not None, "built_at": built_at or None,
                     "full_built_at": _snapshot_store["full_built_at"] or None,
                     "size_bytes": library_snapshot.snapshot_file_size(),
                     "top_level_folders": len(_snapshot_store["top_mtimes"])},
        "settings": library_snapshot.settings(),
        "running": ({"job_id": running.job_id, "scope": (running.metadata or {}).get("scope"),
                     "trigger": (running.metadata or {}).get("trigger"),
                     "started_at": getattr(running, "started_at", None)} if running is not None else None),
        "pending_changes": library_cache.has_pending(),
        "next_full_at": state.get("next_full_at") if library_snapshot.auto_enabled() else None,
        "manual_requested_at": state.get("manual_requested_at"),
        "deferred": ({"since": state.get("deferred_since"), "reason": state.get("deferred_reason") or "",
                      "until": float(state["deferred_since"]) + library_snapshot.defer_max_seconds()}
                     if state.get("deferred_since") else None),
        "retry": ({"at": state.get("retry_at"), "attempts": int(state.get("attempts") or 0),
                   "error": state.get("last_error") or ""} if state.get("retry_at") or state.get("attempts") else None),
        "last_success_at": state.get("last_success_at"),
        "last_full_success_at": state.get("last_full_success_at"),
        "last_run": state.get("last_run"),
        "last_folder_check": state.get("last_folder_check"),
        "lidarr": {"enabled": library_snapshot.lidarr_configured() and library_snapshot.lidarr_poll_seconds() > 0,
                   "last_poll_at": lid.get("last_poll_at"), "last_success_at": lid.get("last_success_at"),
                   "next_poll_at": lid.get("next_poll_at"), "last_error": lid.get("last_error") or ""},
    }


def _snapshot_status_word(have_snapshot: bool, running: Optional[Any]) -> str:
    if not have_snapshot:
        return "initializing"
    if running is not None or library_cache.has_pending():
        return "updating"
    return "ready"


def _snapshot_brief() -> Dict[str, Any]:
    """What a Library response says about the snapshot it served."""
    payload, built_at = library_cache.snapshot()
    return {"status": _snapshot_status_word(payload is not None, _library_snapshot_running()),
            "built_at": built_at or None}


def _build_library_payload_fast() -> dict:
    """Engine-only Library tree built with no walk of the music tree.

    (It never scans or walks the music tree directories. It still reads the
    small local artist-image cache via _attach_artist_image_cache_urls; that
    touches only the cache dir, never the music tree.)

    Served only while no Library snapshot exists (the first start), so the page
    loads immediately instead of waiting for the walk in _build_library_payload().
    Disk-derived facts -- files missing on disk (shown red) and disk-only/not-imported
    files -- are not known here; the snapshot job (_run_library_snapshot_update)
    builds them and stores the full payload in library_cache, which later loads
    serve. Until then every imported item is reported optimistically as present
    (ok/imported) and every album as fully imported (missing=0, not_imported=0).
    Request-free: safe to call with no Flask request context.
    """
    _MROOT = str(MUSIC_ROOT)
    _TYPE_ORDER = {"album": 0, "ep": 1, "mixtape": 2, "single": 3,
                   "broadcast": 4, "other": 5, "": 6}

    # Album metadata by Beets DB id (the same fields the full builder reads).
    # Note: "year" is NOT in the album field allowlist (beetsplug/webmanager
    # read_ops READ_FIELDS["album"]); requesting it returns HTTP 400 and the
    # adapter only falls back on 404, so album year is derived from the item
    # rows below (which do carry "year"), as the full builder also works.
    album_meta: Dict[int, dict] = {}
    try:
        for ba in lib.albums([], fields=_LIBRARY_ALBUM_FIELDS):
            try:
                album_meta[int(ba.id)] = {
                    "id":                 int(ba.id),
                    "album":              _s(getattr(ba, "album", "") or ""),
                    "albumartist":        _s(getattr(ba, "albumartist", "") or getattr(ba, "artist", "") or ""),
                    "albumartist_credit": _s(getattr(ba, "albumartist_credit", "") or ""),
                    "albumartists":       _s(getattr(ba, "albumartists", "") or ""),
                    "albumartists_credit": _s(getattr(ba, "albumartists_credit", "") or ""),
                    "mb_albumartistid":   _s(getattr(ba, "mb_albumartistid", "") or ""),
                    "mb_albumartistids":  "; ".join(_mbid_values(getattr(ba, "mb_albumartistids", ""))),
                    "mb_albumid":         _s(getattr(ba, "mb_albumid", "") or ""),
                    "mb_releasegroupid":  _s(getattr(ba, "mb_releasegroupid", "") or ""),
                    "albumtype":          _s(getattr(ba, "albumtype", "") or "").lower(),
                    "albumtypes":         _s(getattr(ba, "albumtypes", "") or "").lower(),
                    "artpath":            _s(getattr(ba, "artpath", "") or ""),
                }
            except Exception:
                pass
    except Exception:
        pass

    def _track(item) -> dict:
        p = _s(item.path)
        abs_p = (_MROOT + "/" + p) if (p and not p.startswith("/")) else p
        return {
            "id":         int(getattr(item, "id", 0) or 0),
            "album_id":   int(getattr(item, "album_id", 0) or 0),
            "path":       abs_p or p,
            "title":      _s(getattr(item, "title", "") or (Path(p).stem if p else "")),
            "track":      int(getattr(item, "track", 0) or 0),
            "disc":       int(getattr(item, "disc", 0) or 1) or 1,
            "tracktotal":  int(getattr(item, "tracktotal", 0) or 0),
            "disctotal":  int(getattr(item, "disctotal", 0) or 0),
            "ok":         True,
            "missing":    False,
            "imported":   True,
            "disk_only":  False,
            "status":     "imported",
            "mb_trackid": _s(getattr(item, "mb_trackid", "") or ""),
        }

    # Group items by album id; album_id 0 are singletons bucketed per artist.
    tracks_by_album: Dict[int, list] = defaultdict(list)
    years_by_album: Dict[int, Counter] = defaultdict(Counter)
    singletons_by_artist: Dict[str, list] = defaultdict(list)
    for item in lib.items([], fields=_LIBRARY_ITEM_FIELDS):
        aid = int(getattr(item, "album_id", 0) or 0)
        if aid > 0:
            tracks_by_album[aid].append(_track(item))
            y = int(getattr(item, "year", 0) or 0)
            if y:
                years_by_album[aid][y] += 1
        else:
            artist = _s(getattr(item, "albumartist", "") or getattr(item, "artist", "") or "Unknown Artist")
            singletons_by_artist[artist].append(_track(item))

    def _card(album_name, year, tracks, meta) -> dict:
        tracks = sorted(tracks, key=lambda t: t["track"] or 999)
        expected = _expected_track_count_from_library_rows(tracks)
        card = {
            "album":              album_name,
            "year":               year,
            "tracks":             tracks,
            "track_count":        len(tracks),
            "expected_track_count": expected,
            "not_imported":       0,
            "not_imported_is_extra": False,
            "pending_review":     False,
            "missing":            0,
            "album_id":           int(meta.get("id") or 0),
            "albumartist":        meta.get("albumartist", ""),
            "albumartist_credit": meta.get("albumartist_credit", ""),
            "albumartists":       meta.get("albumartists", ""),
            "albumartists_credit": meta.get("albumartists_credit", ""),
            "mb_albumartistid":   meta.get("mb_albumartistid", ""),
            "mb_albumartistids":  meta.get("mb_albumartistids", ""),
            "artpath":            meta.get("artpath", ""),
            "disk_art":           "",
            "aldir":              "",
            "mb_albumid":         meta.get("mb_albumid", ""),
            "mb_releasegroupid":  meta.get("mb_releasegroupid", ""),
            "albumtype":          meta.get("albumtype", ""),
            "albumtypes":         meta.get("albumtypes", ""),
        }
        card.update(_fast_album_mb_health_fields(tracks, expected, 0))
        return card

    albums_by_artist: Dict[str, list] = defaultdict(list)
    for aid, meta in album_meta.items():
        tracks = tracks_by_album.get(aid)
        if not tracks:
            continue  # album row with no items in this engine snapshot
        # Album year from the item rows (the album field allowlist has no
        # "year"): the most common non-zero item year, else 0.
        yc = years_by_album.get(aid)
        year = yc.most_common(1)[0][0] if yc else 0
        display = _artist_folder_name_without_mbid(meta.get("albumartist") or "Unknown Artist")
        albums_by_artist[display].append(_card(meta.get("album", ""), year, tracks, meta))

    for artist, tracks in singletons_by_artist.items():
        display = _artist_folder_name_without_mbid(artist)
        albums_by_artist[display].append(
            {**_card(SINGLES_BUCKET_LABEL, 0, tracks, {"albumartist": artist}), "singles_bucket": True})

    result = []
    for display_name, albums in albums_by_artist.items():
        albums.sort(key=lambda a: (
            _TYPE_ORDER.get(a.get("albumtype", ""), 6),
            a["year"] or 0,
            a["album"].lower(),
        ))
        total = sum(int(a.get("track_count") or 0) for a in albums)
        result.append({
            "name":                display_name,
            "albums":              albums,
            "total":               total,
            "imported":            total,
            "not_imported":        0,
            "missing":             0,
            "empty_artist_folder": not albums,
            "path":                "",
        })

    _merge_same_name_artists(result)
    _apply_collaboration_album_views(result)
    _attach_artist_image_cache_urls(result)
    result.sort(key=lambda a: a["name"].lower())

    total_artists = len(result)
    total_albums  = sum(1 for a in result for al in a.get("albums", [])
                        if not al.get("virtual_appearance"))
    total_tracks  = sum(int(al.get("track_count") or len(al.get("tracks", [])))
                        for a in result for al in a.get("albums", [])
                        if not al.get("virtual_appearance"))
    return {
        "ok":          True,
        "artists":     result,
        "stats":       {"artists": total_artists, "albums": total_albums, "tracks": total_tracks},
        # Stable while the cache is cold: generation only advances on store()/
        # invalidate(), so repeated cold fast-tree responses carry the SAME
        # version (the frontend keeps its poll budget) and it changes once the
        # reconcile stores real data. Do not use library_cache.ts here -- it is
        # 0.0 while cold, which fell through to a fresh time.time() every call.
        "library_version": library_cache.generation,
        "reconciled":  False,   # disk state (missing/disk-only) not merged yet
        "reconciling": True,    # a background reconciliation is being scheduled
    }


def _with_engine_totals(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Overwrite the payload's album/track totals with the engine's own counts
    (the numbers GET /api/stats reports).

    The tree cannot supply them: each disk-folder card carries ONE album_id, so
    a second Beets album whose files share that folder (an import fragment of
    the same release) shows up only as "other_album" tracks on the first card
    and is never counted, and imported tracks inside a mostly not-imported
    folder land on a disk-only card that is excluded from "tracks". Artists
    likewise: the tree lists every artist folder, disk-only ones included, so
    the count comes from the engine's artist list, as /api/stats does. On an
    engine failure the tree-derived counts are kept rather than failing the
    page load."""
    try:
        engine = beets_adapter.get_stats()
        albums, tracks = int(engine["albums"]), int(engine["items"])
        artists = len(beets_adapter.get_artists())
    except Exception as exc:
        _app_logger.warning("Library totals: engine stats unavailable (%s); using tree counts", type(exc).__name__)
        # The include_tracks+include_disk_only payload still carries the builder's
        # raw per-card totals (disk-only cards included); recount from the tree.
        out = dict(payload)
        out["stats"] = {**(payload.get("stats") or {}), **_library_stats_for_artists(payload.get("artists") or [])}
        return out
    out = dict(payload)
    out["stats"] = {**(payload.get("stats") or {}), "artists": artists, "albums": albums, "tracks": tracks}
    return out


def get_library_payload(*, force: bool = False, include_tracks: bool = False,
                        include_disk_only: bool = False, block: bool = True) -> Dict[str, Any]:
    """See _get_library_payload; the header totals come from the engine (_with_engine_totals)."""
    return _with_engine_totals(_get_library_payload(
        force=force, include_tracks=include_tracks, include_disk_only=include_disk_only, block=block))


def _get_library_payload(*, force: bool = False, include_tracks: bool = False,
                         include_disk_only: bool = False, block: bool = True) -> Dict[str, Any]:
    """Library page payload (ARCH-001, ARCH-031). Request-free service behind GET /api/library.

    Serves the saved Library snapshot whatever its age; nothing here walks the
    music folder or starts a full walk. The snapshot job keeps it current
    (targeted updates for changes, one full walk a day; see
    _library_snapshot_tick). ``force`` (``?refresh=1``) only asks for a
    targeted update of what changed.

    With no snapshot yet (the first start), ``block=False`` (the page load)
    serves an engine-only fast tree with ``reconciled: False`` while the
    scheduler builds the snapshot in the background. ``block=True`` (in-process
    callers that need the disk state, e.g. the Find Music build, already in a
    job) waits for that build, or builds it, under the one walk lock."""
    _ensure_snapshot_loaded()
    cached_payload, _cached_ts = library_cache.snapshot()
    if cached_payload is None and block:
        cached_payload = _build_snapshot_inline("find-music")
    if cached_payload is not None:
        if force:
            library_cache.mark_changed()
        out = _library_payload_for_response(cached_payload, include_tracks, include_disk_only)
        out["reconciled"] = True
        # True while an update runs or is queued, so a polling page picks up its result.
        out["reconciling"] = bool(library_cache.has_pending() or _library_snapshot_running() is not None)
        out["snapshot"] = _snapshot_brief()
        return out
    # No snapshot: the engine-only tree. If the engine is offline the fast build
    # raises (-> 503).
    fast = library_cache.fast_tree(_build_library_payload_fast)
    out = _library_payload_for_response(fast, include_tracks, include_disk_only)
    out["snapshot"] = _snapshot_brief()
    return out


def _build_snapshot_inline(trigger: str) -> Optional[dict]:
    """The snapshot, building it in the calling thread when none exists. Waits
    for a walk already running (the walk lock), so there is never a second."""
    with _snapshot_walk_lock:
        payload = library_cache.snapshot()[0]
        if payload is None:
            _run_library_snapshot_update("full", trigger, [])
            payload = library_cache.snapshot()[0]
        return payload


# ARCH-031: the only Beets fields _build_library_payload reads. Fetching just
# these (plugin 1.18.0 fields read) skips stock web's full serialisation and
# its per-item file stat. Add a field here when the builder starts using it.
_LIBRARY_ITEM_FIELDS = ("id", "path", "album_id", "title", "track", "disc", "tracktotal", "disctotal", "mb_trackid",
                        "albumartist", "artist", "album", "year")
_LIBRARY_ALBUM_FIELDS = ("id", "album", "albumartist", "artist", "albumartist_credit", "albumartists",
                         "albumartists_credit", "mb_albumartistid", "mb_albumartistids", "mb_albumid",
                         "mb_releasegroupid", "albumtype", "albumtypes", "artpath")


def _folder_fragment_cards(card: Dict[str, Any], albums_by_id: Dict[int, dict]) -> List[Dict[str, Any]]:
    """One extra card per other Beets album whose tracks sit in ``card``'s folder.

    A folder card carries a single album_id; tracks of another Beets album in
    the same folder (an import fragment of the same release) are marked
    "other_album" on it, and that album had no card of its own, so it could
    not be seen, opened or played. Its card lists copies of its own tracks.
    The folder card keeps its rows unchanged (its health and the Find Music
    list read them), and ``folder_fragment_of`` names it so Find Music keeps
    ignoring the fragment as it did before. Display only: nothing merges.
    """
    by_album: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for t in card.get("tracks") or []:
        if t.get("status") == "other_album" and t.get("other_album_id"):
            by_album[int(t["other_album_id"])].append(t)
    out = []
    for fid, rows in by_album.items():
        meta = albums_by_id.get(fid)
        if not meta:
            continue
        tracks = []
        for t in rows:
            row = {k: v for k, v in t.items() if k != "other_album_id"}
            row["status"] = "missing_file" if row.get("missing") else "imported"
            tracks.append(row)
        missing = sum(1 for t in tracks if t.get("missing"))
        expected = _expected_track_count_from_library_rows(tracks)
        frag = {**card,
                "album": _s(meta.get("album") or card.get("album") or ""),
                "tracks": tracks, "track_count": len(tracks), "expected_track_count": expected,
                "not_imported": 0, "not_imported_is_extra": False, "missing": missing,
                "folder_fragment_of": int(card.get("album_id") or 0)}
        for key in ("id", "albumartist", "albumartist_credit", "albumartists", "albumartists_credit",
                    "mb_albumartistid", "mb_albumartistids", "mb_albumid", "mb_releasegroupid",
                    "albumtype", "albumtypes"):
            frag["album_id" if key == "id" else key] = meta.get(key, "")
        frag["artpath"] = meta.get("artpath") or card.get("disk_art") or ""
        frag.update(_fast_album_mb_health_fields(tracks, expected, missing))
        out.append(frag)
    return out


def _build_library_payload(listings: Optional[Dict[str, Any]] = None, items: Optional[list] = None,
                           io: Optional[Dict[str, int]] = None) -> dict:
    """Walk MUSIC_ROOT on disk + inject library items whose files are
    missing (shown in red). Pure builder -- no caching or request handling;
    the library snapshot job (_run_library_snapshot_update) calls it.
    Do not change this traversal logic without running the parity suite
    (tests/test_arch012_missing_album_library_parity.py).

    ``listings`` is the folder-listing memo (folder -> (sub-folder names,
    file names) or None). A folder already in it is not read again, so the
    snapshot's targeted update passes the stored memo minus the folders that
    changed and only those are listed. ``items`` are the Beets item rows when
    the caller has already read them. ``io`` counts what was read from disk
    (``folders_listed``, ``entries_read``).
    """
    # Build lookup: file path → beets item (for import-status annotation)
    # Beets stores paths relative to the music root (e.g. "Artist/Album/song.flac").
    # We register BOTH the relative form AND the absolute form so the disk-walk lookup works.
    _MROOT = str(MUSIC_ROOT)
    _TYPE_ORDER = {"album": 0, "ep": 1, "mixtape": 2, "single": 3,
                   "broadcast": 4, "other": 5, "": 6}
    path_to_id:   Dict[str, int] = {}
    path_to_item: Dict[str, Any] = {}
    all_lib_items = list(items) if items is not None else list(lib.items([], fields=_LIBRARY_ITEM_FIELDS))

    # ARCH-031: one scandir per folder, shared by the item existence check and
    # the walk below. DirEntry types come with the directory read, so neither
    # stats every file (a stat per item and per walked entry made a cold build
    # cost one syscall per file, plus six cover-art probes per album).
    if listings is None:
        listings = {}
    counters = io if io is not None else {}
    counters.setdefault("folders_listed", 0)
    counters.setdefault("entries_read", 0)

    def _listing(folder: str) -> Optional[Tuple[List[str], set]]:
        """(sub-folder names, file names) of ``folder``, or None if unreadable."""
        if folder not in listings:
            counters["folders_listed"] += 1
            try:
                dirs: List[str] = []
                files: set = set()
                with os.scandir(folder) as entries:
                    for entry in entries:
                        counters["entries_read"] += 1
                        if entry.is_dir():
                            dirs.append(entry.name)
                        elif entry.is_file():
                            files.add(entry.name)
                listings[folder] = (dirs, files)
            except OSError:
                listings[folder] = None
        return listings[folder]

    def _listed_file(path: str) -> bool:
        parent, _sep, name = path.rpartition("/")
        found = _listing(parent) if parent else None
        return found is not None and name in found[1]

    # C7: a Beets DB made on another machine stores that machine's paths
    # (/home/x/Music/...) while the files are mounted at MUSIC_ROOT. Such an
    # item is matched to its file under MUSIC_ROOT, so the folder shows ONE
    # row per track ("path_unavailable"), not a not-imported file plus a
    # missing item. Read-only: the stored Beets path is never changed.
    path_resolver = PathRootResolver(_MROOT, dir_exists=lambda d: _listing(d) is not None,
                                     file_exists=_listed_file)
    relocated: Dict[int, Tuple[str, bool]] = {}   # item id -> (path under MUSIC_ROOT, stored path readable)
    for item in all_lib_items:
        p = _s(item.path)
        # Resolve relative beets path → absolute (a Windows-written path is foreign; C7)
        abs_p = to_absolute(p, _MROOT)
        path_to_id[path_key(abs_p)]   = item.id
        path_to_item[path_key(abs_p)] = item
        if abs_p != p:          # also register the raw form for safety
            path_to_id[path_key(p)]   = item.id
            path_to_item[path_key(p)] = item
    native_keys = set(path_to_id)
    # Deepest paths first: album folders teach a foreign root before an
    # artist's loose tracks, which map only under a learned root.
    for item in sorted(all_lib_items, key=lambda i: -_s(i.path).replace("\\", "/").count("/")):
        abs_p = to_absolute(_s(item.path), _MROOT)
        found = path_resolver.locate(abs_p)
        # A file another item already points at stays that item's; this row
        # is a stale duplicate and keeps showing as missing (QA stale_dup).
        if found and path_key(found) not in native_keys:
            relocated[item.id] = (found, os.path.exists(abs_p))
            path_to_id.setdefault(path_key(found), item.id)
            path_to_item.setdefault(path_key(found), item)

    # Build beets album lookup: (albumartist.lower(), album.lower()) → album metadata
    beets_album_lk: Dict[tuple, dict] = {}
    beets_album_lk_by_id: Dict[int, dict] = {}   # fallback: album DB id → metadata
    try:
        for ba in lib.albums([], fields=_LIBRARY_ALBUM_FIELDS):
            try:
                a_name = _s(getattr(ba, "albumartist", "") or getattr(ba, "artist", "") or "")
                a_alb  = _s(getattr(ba, "album", "") or "")
                key    = (a_name.lower(), a_alb.lower())
                entry  = {
                    "id":                ba.id,
                    "album":             a_alb,
                    "artpath":           _s(getattr(ba, "artpath", "") or ""),
                    "albumartist":       a_name,
                    "albumartist_credit": _s(getattr(ba, "albumartist_credit", "") or ""),
                    "albumartists":      _s(getattr(ba, "albumartists", "") or ""),
                    "albumartists_credit": _s(getattr(ba, "albumartists_credit", "") or ""),
                    "mb_albumartistid":  _s(getattr(ba, "mb_albumartistid", "") or ""),
                    "mb_albumartistids": "; ".join(_mbid_values(getattr(ba, "mb_albumartistids", ""))),
                    "mb_albumid":        _s(getattr(ba, "mb_albumid", "") or ""),
                    "mb_releasegroupid": _s(getattr(ba, "mb_releasegroupid", "") or ""),
                    "albumtype":         _s(getattr(ba, "albumtype",  "") or "").lower(),
                    "albumtypes":        _s(getattr(ba, "albumtypes", "") or "").lower(),
                }
                beets_album_lk[key] = entry
                beets_album_lk_by_id[ba.id] = entry
                # Also index by UUID-stripped artist name so disk-walk lookups
                # using artist_lc_bare can match even when the beets albumartist
                # field still contains a UUID stamp.
                bare_key = (_artist_folder_name_without_mbid(a_name).lower(), a_alb.lower())
                if bare_key != key:
                    beets_album_lk.setdefault(bare_key, entry)
            except Exception:
                pass
    except Exception:
        pass

    def _is_audio_name(name: str) -> bool:
        return os.path.splitext(name)[1].lower() in AUDIO_EXT

    # Collect library items whose file is MISSING from disk
    # Group them by (artist, album) so we can inject them into the right tree bucket
    missing_by_bucket: Dict[tuple, list] = defaultdict(list)
    for item in all_lib_items:
        if item.id in relocated:
            continue  # its file is under MUSIC_ROOT; the walk shows it there (C7)
        p = _s(item.path)
        # Resolve relative beets path to absolute for the exists() check
        abs_p = to_absolute(p, _MROOT)
        parent, _sep, base_name = abs_p.rpartition("/")
        parent_listing = _listing(parent) if parent else None
        if parent_listing is not None and base_name in parent_listing[1]:
            continue  # on disk
        if any(_listed_file(alt) for alt in spellings(path_key(abs_p))[1:] + [path_key(abs_p)]):
            continue  # on disk under another Unicode spelling (NFC/NFD; C7)
        # os.path.exists, not Path.exists(): an unreadable folder (PermissionError)
        # makes the item count as missing instead of failing the whole build (QA #398 N3).
        if not os.path.exists(abs_p):
            artist = item.albumartist or item.artist or "Unknown Artist"
            if int(getattr(item, "album_id", 0) or 0):
                album = item.album or "Unknown Album"
                year  = item.year  or 0
            else:  # a singleton: its artist's singles bucket, never an album card
                album, year = SINGLES_BUCKET_LABEL, 0
            missing_by_bucket[(artist, album, year)].append({
                "id":         item.id,
                "album_id":   int(getattr(item, "album_id", 0) or 0),
                "path":       p,
                "title":      item.title or Path(p).stem,
                "track":      item.track or 0,
                "disc":       item.disc or 1,
                "tracktotal":  int(getattr(item, "tracktotal", 0) or 0),
                "disctotal":  int(getattr(item, "disctotal", 0) or 0),
                "ok":         False,   # imported but file gone
                "missing":    True,    # file doesn't exist on disk
                "imported":   True,
                "disk_only":  False,
                "status":     "missing_file",
                "mb_trackid": _s(getattr(item, "mb_trackid", "")),
            })

    # ARCH-031: missing buckets indexed by lower-cased artist, so each album
    # folder and each artist looks only at its own buckets instead of all of
    # them (quadratic in folders x missing albums). Insertion order is kept.
    missing_keys_by_artist: Dict[str, Dict[tuple, None]] = defaultdict(dict)
    for _key in missing_by_bucket:
        missing_keys_by_artist[_key[0].lower()][_key] = None

    def _pop_missing(key: tuple) -> list:
        missing_keys_by_artist.get(key[0].lower(), {}).pop(key, None)
        return missing_by_bucket.pop(key, [])

    # Build set of folder paths already queued for manual review (load once).
    try:
        _review_paths: set = {
            _s((item or {}).get("path", "")).strip().rstrip("/\\")
            # Read only: pruning resolved rows writes the Review Queue file, and
            # this builder runs in the read-only snapshot job. The queue's own
            # reads still prune (pending_review_store).
            for item in (_load_pending_reviews(prune_resolved=False) or [])
        } - {""}
    except Exception:
        _review_paths = set()

    # --- Walk filesystem ---
    result = []
    seen_buckets: set = set()   # (artist_name, album_name) pairs we've added from disk
    seen_disk_album_ids: set = set()

    root_listing = _listing(str(MUSIC_ROOT)) if MUSIC_ROOT.exists() else None
    artist_dirs = sorted(
        [MUSIC_ROOT / name for name in root_listing[0]],
        key=lambda d: d.name.lower()
    ) if root_listing else []

    for adir in artist_dirs:
        artist_name = adir.name
        artist_name_lc_bare = _artist_folder_name_without_mbid(artist_name).lower()
        albums: list = []
        total = imported_count = 0

        artist_listing = _listing(str(adir))
        if artist_listing is None:
            continue
        album_dirs = sorted(
            [adir / name for name in artist_listing[0]],
            key=lambda d: d.name.lower()
        )
        loose_files = sorted(
            [adir / name for name in artist_listing[1] if _is_audio_name(name)],
            key=lambda f: f.name.lower()
        )

        # Beets singletons (album_id 0) go to ONE per-artist singles bucket
        # whatever folder they sit in (a path template can give each its own
        # folder); they are never an album card (owner rule, community mission).
        # A folder card keeps its other rows; a folder holding only singletons
        # has no card. Loose files go last, then the bucket itself.
        artist_singles: list = []
        entries = list(album_dirs) + ([None] if loose_files else []) + [_SINGLES_ENTRY]

        for entry in entries:
            singles_entry = entry is _SINGLES_ENTRY
            aldir = None if singles_entry else entry
            if singles_entry:
                album_name, year, files = SINGLES_BUCKET_LABEL, 0, []
            elif aldir is None:
                album_name, year, files = SINGLES_BUCKET_LABEL, 0, loose_files
            else:
                album_name = aldir.name
                year = 0
                m2 = re.search(r'\((\d{4})\)\s*$', album_name)
                if m2:
                    year = int(m2.group(1))
                album_listing = _listing(str(aldir))
                files = sorted(
                    [aldir / name for name in album_listing[1] if _is_audio_name(name)],
                    key=lambda f: f.name.lower()
                ) if album_listing else []
                # Multi-disc albums: Lidarr may store files in CD 01/, CD 02/,
                # Disc 1/, Disc 2/ etc. sub-folders. Recurse one level if no
                # audio files were found directly in the album folder.
                if album_listing and not files:
                    for sub_name in sorted(album_listing[0], key=str.lower):
                        sub = aldir / sub_name
                        sub_listing = _listing(str(sub))
                        if sub_listing is None:  # unreadable: the folder shows no files, as before
                            files = []
                            break
                        files += sorted(
                            [sub / name for name in sub_listing[1] if _is_audio_name(name)],
                            key=lambda f: f.name.lower()
                        )

            _disc_sub_re = re.compile(
                r'^(?:cd|disc|disk)\s*0*(\d+)$', re.IGNORECASE)

            tracks: list = []
            for f in files:
                fpath = str(f)
                item  = path_to_item.get(path_key(fpath))
                iid   = path_to_id.get(path_key(fpath))
                # Detect disc number: prefer beets DB value, fall back to
                # parsing the parent subfolder name (CD 01, Disc 2, etc.)
                disc_num = (item.disc if item and getattr(item, "disc", 0) else 0)
                if not disc_num:
                    parent_name = f.parent.name if aldir and f.parent != aldir else ""
                    dm = _disc_sub_re.match(parent_name)
                    if dm:
                        disc_num = int(dm.group(1))
                tracks.append({
                    "id":         iid or 0,
                    "album_id":   int(getattr(item, "album_id", 0) or 0) if item else 0,
                    "path":       fpath,
                    "title":      (item.title if item and item.title else f.stem),
                    "track":      (item.track if item else 0) or 0,
                    "disc":       disc_num or 1,
                    "tracktotal":  int(getattr(item, "tracktotal", 0) or 0) if item else 0,
                    "disctotal":  int(getattr(item, "disctotal", 0) or 0) if item else 0,
                    "ok":         iid is not None,
                    "missing":    False,
                    "imported":   iid is not None,
                    "disk_only":  iid is None,
                    "status":     "imported" if iid is not None else "not_imported",
                    "mb_trackid": (_s(getattr(item, "mb_trackid", "")) if item else ""),
                })
                moved = relocated.get(iid) if iid else None
                if moved and not moved[1]:
                    # Beets stores another path that does not exist here: the
                    # file is present, but Beets cannot open it (C7).
                    tracks[-1].update({
                        "path": _s(item.path), "found_path": fpath, "ok": False,
                        "status": "path_unavailable", "unavailable_reason": "outside_music_root",
                    })
                elif iid:
                    imported_count += 1

            # Normalize disk folder name for matching against beets DB.
            # Strip UUID stamp FIRST so the year suffix lands at the end and can be stripped next.
            # e.g. "VULTURES 2 (2024){mbid}" → strip UUID → "VULTURES 2 (2024)" → strip year → "VULTURES 2"
            album_name_bare = re.sub(
                r'\s*\{[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\}\s*$',
                '', album_name, flags=re.IGNORECASE
            ).strip()
            album_name_bare = re.sub(r'\s*[\(\[]\d{4,8}[\)\]]\s*$', '', album_name_bare).strip()
            album_name_bare = _restore_time_colon_title(album_name_bare)
            album_name_bare_lc = album_name_bare.lower()

            # Consume ALL beets missing-track buckets that belong to this disk folder.
            # Beets may store the same album multiple times with different release dates
            # (e.g. year=20220729, year=20220802, year=20221020 for "Multiverse").
            # Without consuming all of them here, the leftovers appear as phantom cards.
            bucket_key = (artist_name, album_name, year)
            missing_here = _pop_missing(bucket_key)

            # Collect every remaining key that matches artist + album (exact or year-stripped)
            artist_lc_bare = re.sub(
                r'\s*\([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\)\s*$',
                '', artist_name, flags=re.IGNORECASE
            ).strip().lower()
            album_lc  = album_name.lower()
            extra_keys = [
                k for k in list(missing_keys_by_artist.get(artist_lc_bare, ()))
                if (k[1].lower() == album_lc
                     or _restore_time_colon_title(
                         re.sub(r'\s*[\(\[]\d{4,8}[\)\]]\s*$', '', k[1]).strip()
                     ).lower() == album_name_bare_lc)
            ]
            for k in extra_keys:
                missing_here += _pop_missing(k)

            # Deduplicate by Beets item id. Not by (title, track): two items for the
            # same track (a re-import) are two library rows, and hiding one left
            # it unreachable from the Library page.
            seen_mt: set = set()
            deduped: list = []
            for t in missing_here:
                if t.get("id") not in seen_mt:
                    seen_mt.add(t.get("id"))
                    deduped.append(t)
            missing_here = deduped

            tracks.extend(missing_here)
            seen_buckets.add(bucket_key)

            if singles_entry:
                tracks.extend(artist_singles)
            else:
                artist_singles.extend(t for t in tracks if t.get("id") and not t.get("album_id"))
                tracks = [t for t in tracks if not (t.get("id") and not t.get("album_id"))]
                if aldir is None and not any(t.get("album_id") for t in tracks):
                    # Loose files no Beets album owns join the singles bucket (#1000).
                    artist_singles.extend(tracks)
                    continue

            if not tracks:
                continue

            imported_album_ids = [
                int(t.get("album_id") or 0)
                for t in tracks
                if int(t.get("album_id") or 0) > 0
            ]
            dominant_album_id = (
                Counter(imported_album_ids).most_common(1)[0][0]
                if imported_album_ids else 0
            )
            seen_disk_album_ids.update(aid for aid in imported_album_ids if aid)
            ba_info = (
                beets_album_lk_by_id.get(dominant_album_id)
                or beets_album_lk.get((artist_lc_bare, album_name.lower()))
                or beets_album_lk.get((artist_lc_bare, album_name_bare_lc))
                or {}
            )
            # Fallback: album record has empty name/artist — look up by item's album_id
            if not ba_info:
                for _t in tracks:
                    _item = path_to_item.get(path_key(_t.get("path", "")))
                    if _item:
                        _aid = getattr(_item, "album_id", 0)
                        if _aid and _aid in beets_album_lk_by_id:
                            ba_info = beets_album_lk_by_id[_aid]
                            break
            album_db_id = int(ba_info.get("id") or 0)
            if album_db_id:
                for _t in tracks:
                    try:
                        track_album_id = int(_t.get("album_id") or 0)
                    except Exception:
                        track_album_id = 0
                    if track_album_id and track_album_id != album_db_id:
                        _t["status"] = "other_album"
                        _t["other_album_id"] = track_album_id
                        _t["imported"] = True
                        _t["disk_only"] = False
            not_imported = sum(1 for t in tracks if is_not_imported(t))
            missing_cnt  = sum(1 for t in tracks if t.get("missing"))
            imported_cnt = sum(1 for t in tracks if t.get("ok") and not t.get("missing"))
            path_unavailable_cnt = sum(1 for t in tracks if t.get("status") == "path_unavailable")
            expected_track_count = _expected_track_count_from_library_rows(tracks)
            # True when the album is complete in Beets relative to expected count
            # but has extra audio on disk.  These extras need Album Track Cleanup,
            # not re-import, so Import All should skip them.
            not_imported_is_extra = bool(
                album_db_id and ba_info.get("mb_albumid")
                and not_imported > 0 and missing_cnt == 0
                and expected_track_count > 0 and imported_cnt >= expected_track_count
            )
            total += len(tracks)
            # Detect cover art on disk even for albums not in beets DB
            disk_art = ""
            if aldir:
                art_dirs, art_files = _listing(str(aldir)) or ((), set())
                folded: Optional[Dict[str, str]] = None
                for aname in ("albumart.jpg", "albumart.png", "folder.jpg",
                              "cover.jpg", "front.jpg", "cover.png"):
                    if aname in art_files or aname in art_dirs:  # as Path.exists() did
                        disk_art = str(aldir / aname)
                        break
                    # QA #398 N1: on a case-insensitive filesystem (SMB, NTFS)
                    # Path.exists() also found Cover.JPG; a stat confirms the
                    # filesystem folds case, and the on-disk name is returned.
                    if folded is None:
                        folded = {n.casefold(): n for n in (*art_dirs, *art_files)}
                    real = folded.get(aname)
                    if real and (aldir / aname).exists():
                        disk_art = str(aldir / real)
                        break
            mb_health = _fast_album_mb_health_fields(
                tracks, expected_track_count, missing_cnt)
            # Loose files in the artist folder are the singles bucket only when no
            # Beets album owns them; a path template can put a real album there.
            singles_bucket = singles_entry
            if aldir is None and not singles_entry:
                # Its own name; empty shows as "Untitled album", never the bucket label.
                album_name = album_name_bare = _restore_time_colon_title(ba_info.get("album") or "")
            albums.append({
                "album":             album_name_bare if album_name_bare else album_name,
                "year":              year,
                "tracks":            sorted(tracks, key=lambda t: t["track"] or 999),
                "track_count":        len(tracks),
                "expected_track_count": expected_track_count,
                "not_imported":      not_imported,
                "not_imported_is_extra": not_imported_is_extra,
                "path_unavailable":  path_unavailable_cnt,
                "pending_review":    bool(
                    aldir and str(aldir).rstrip("/\\") in _review_paths
                ),
                "missing":           missing_cnt,
                "album_id":          ba_info.get("id", 0),
                "albumartist":       ba_info.get("albumartist", artist_name),
                "albumartist_credit": ba_info.get("albumartist_credit", ""),
                "albumartists":      ba_info.get("albumartists", ""),
                "albumartists_credit": ba_info.get("albumartists_credit", ""),
                "mb_albumartistid":  ba_info.get("mb_albumartistid", ""),
                "mb_albumartistids": ba_info.get("mb_albumartistids", ""),
                "artpath":           ba_info.get("artpath", "") or disk_art,
                "disk_art":          disk_art,
                "aldir":             str(aldir) if aldir else "",
                "mb_albumid":        ba_info.get("mb_albumid", ""),
                "mb_releasegroupid": ba_info.get("mb_releasegroupid", ""),
                "albumtype":         ba_info.get("albumtype", ""),
                "albumtypes":        ba_info.get("albumtypes", ""),
                **mb_health,
                **({"singles_bucket": True} if singles_bucket else {}),
            })
            if album_db_id:
                albums.extend(_folder_fragment_cards(albums[-1], beets_album_lk_by_id))

        # Inject missing-only albums (library items with no matching disk folder).
        # Group multiple beets entries for the SAME album (different release dates) into ONE card.
        missing_album_groups: Dict[str, dict] = {}  # group_key → merged card data
        for (mart, malb, myr) in list(missing_keys_by_artist.get(artist_name_lc_bare, ())):
            mitems = _pop_missing((mart, malb, myr))
            m_album_ids = [
                int(t.get("album_id") or 0)
                for t in mitems
                if int(t.get("album_id") or 0) > 0
            ]
            m_dom_aid = (
                Counter(m_album_ids).most_common(1)[0][0]
                if m_album_ids else 0
            )

            malb_bare = re.sub(r'\s*[\(\[]\d{4,8}[\)\]]\s*$', '', malb).strip()
            malb_bare = _restore_time_colon_title(malb_bare)
            malb_key  = malb_bare.lower()
            ba_info2  = (
                beets_album_lk_by_id.get(m_dom_aid)
                or beets_album_lk.get((mart.lower(), malb.lower()))
                or beets_album_lk.get((_artist_folder_name_without_mbid(mart).lower(), malb_key))
                or {}
            )
            ba_info2_id = int(ba_info2.get("id") or m_dom_aid or 0)
            if ba_info2_id and ba_info2_id in seen_disk_album_ids:
                continue

            group_key = f"id:{ba_info2_id}" if ba_info2_id > 0 else f"name:{malb_key}"
            if group_key not in missing_album_groups:
                missing_album_groups[group_key] = {
                    "album":             malb_bare or malb,
                    "year":              myr,
                    "tracks":            [],
                    "track_count":        0,
                    "album_id":          ba_info2_id,
                    "albumartist":        ba_info2.get("albumartist", mart),
                    "albumartist_credit": ba_info2.get("albumartist_credit", ""),
                    "albumartists":       ba_info2.get("albumartists", ""),
                    "albumartists_credit": ba_info2.get("albumartists_credit", ""),
                    "mb_albumartistid":   ba_info2.get("mb_albumartistid", ""),
                    "mb_albumartistids":  ba_info2.get("mb_albumartistids", ""),
                    "artpath":           ba_info2.get("artpath", ""),
                    "mb_albumid":        ba_info2.get("mb_albumid", ""),
                    "mb_releasegroupid": ba_info2.get("mb_releasegroupid", ""),
                    "albumtype":         ba_info2.get("albumtype", ""),
                    "albumtypes":        ba_info2.get("albumtypes", ""),
                    "pending_review":    False,
                    "aldir":             "",
                    "disk_art":          "",
                }
            # Merge tracks, dedup by Beets item id (see the disk-folder merge above)
            existing_keys = {t.get("id") for t in missing_album_groups[group_key]["tracks"]}
            for t in mitems:
                tk = t.get("id")
                if tk not in existing_keys:
                    existing_keys.add(tk)
                    missing_album_groups[group_key]["tracks"].append(t)
            # Keep best year (prefer 4-digit year)
            if myr and str(myr)[:4].isdigit():
                cur_yr = missing_album_groups[group_key]["year"]
                if not cur_yr or len(str(cur_yr)) > 4:
                    missing_album_groups[group_key]["year"] = int(str(myr)[:4])
        for grp in missing_album_groups.values():
            grp["not_imported"] = 0
            grp["missing"]      = len(grp["tracks"])
            grp["track_count"]  = len(grp["tracks"])
            grp["expected_track_count"] = _expected_track_count_from_library_rows(grp["tracks"])
            grp["tracks"]       = sorted(grp["tracks"], key=lambda t: t["track"] or 999)
            grp.update(_fast_album_mb_health_fields(
                grp["tracks"], grp["expected_track_count"], grp["missing"]))
            albums.append(grp)
            total += grp["missing"]

        _TYPE_ORDER = {"album": 0, "ep": 1, "mixtape": 2, "single": 3,
                       "broadcast": 4, "other": 5, "": 6}
        albums.sort(key=lambda a: (
            _TYPE_ORDER.get(a.get("albumtype", ""), 6),
            a["year"] or 0,
            a["album"].lower()
        ))

        missing_total = sum(a["missing"] for a in albums if not a.get("folder_fragment_of"))
        path_unavailable_total = sum(int(a.get("path_unavailable") or 0) for a in albums
                                     if not a.get("folder_fragment_of"))
        artist_name_display = _artist_folder_name_without_mbid(artist_name)
        result.append({
            "name":                artist_name_display,
            "albums":              albums,
            "total":               total,
            "imported":            imported_count,
            "not_imported":        total - imported_count - missing_total - path_unavailable_total,
            "path_unavailable":    path_unavailable_total,
            "missing":             missing_total,
            "empty_artist_folder": not albums,
            "path":                str(adir),
        })

    # Any remaining missing items belong to artists not on disk at all
    artist_extras: Dict[str, dict] = {}
    for (mart, malb, myr), mitems in list(missing_by_bucket.items()):
        m_album_ids = [
            int(t.get("album_id") or 0)
            for t in mitems
            if int(t.get("album_id") or 0) > 0
        ]
        m_dom_aid = (
            Counter(m_album_ids).most_common(1)[0][0]
            if m_album_ids else 0
        )

        malb_bare = re.sub(r'\s*[\(\[]\d{4,8}[\)\]]\s*$', '', malb).strip()
        malb_bare = _restore_time_colon_title(malb_bare)
        malb_key  = malb_bare.lower()

        _ext_ba = (
            beets_album_lk_by_id.get(m_dom_aid)
            or beets_album_lk.get((mart.lower(), malb.lower()))
            or beets_album_lk.get((_artist_folder_name_without_mbid(mart).lower(), malb_key))
            or {}
        )
        ext_aid = int(_ext_ba.get("id") or m_dom_aid or 0)
        artist_display_name = _ext_ba.get("albumartist") or mart
        artist_key = artist_display_name.lower()

        if artist_key not in artist_extras:
            artist_extras[artist_key] = {
                "name": artist_display_name,
                "albums_by_key": {},
                "path": "",
            }

        album_key = f"id:{ext_aid}" if ext_aid > 0 else f"name:{malb_key}"
        if album_key not in artist_extras[artist_key]["albums_by_key"]:
            artist_extras[artist_key]["albums_by_key"][album_key] = {
                "album":               _restore_time_colon_title(malb_bare or malb),
                "year":                myr,
                "tracks":              [],
                "track_count":          0,
                "expected_track_count": 0,
                "albumartist":          artist_display_name,
                "not_imported":         0,
                "missing":              0,
                "pending_review":       False,
                "aldir":                "",
                "disk_art":             "",
                "album_id":             ext_aid,
                "artpath":              _ext_ba.get("artpath", ""),
                "mb_albumid":           _ext_ba.get("mb_albumid", ""),
                "mb_releasegroupid":    _ext_ba.get("mb_releasegroupid", ""),
                "albumtype":            _ext_ba.get("albumtype", ""),
                "albumtypes":           _ext_ba.get("albumtypes", ""),
                "albumartist_credit":   _ext_ba.get("albumartist_credit", ""),
                "albumartists":         _ext_ba.get("albumartists", ""),
                "albumartists_credit":  _ext_ba.get("albumartists_credit", ""),
                "mb_albumartistid":     _ext_ba.get("mb_albumartistid", ""),
                "mb_albumartistids":    _ext_ba.get("mb_albumartistids", ""),
                "not_imported_is_extra": False,
                **({"singles_bucket": True} if malb == SINGLES_BUCKET_LABEL and not ext_aid else {}),
            }

        album_entry = artist_extras[artist_key]["albums_by_key"][album_key]
        # Dedup by Beets item id, as for disk folders: two items for one track are two rows.
        existing_keys = {t.get("id") for t in album_entry["tracks"]}
        for t in mitems:
            tk = t.get("id")
            if tk not in existing_keys:
                existing_keys.add(tk)
                album_entry["tracks"].append(t)

        if myr and str(myr)[:4].isdigit():
            cur_yr = album_entry["year"]
            if not cur_yr or len(str(cur_yr)) > 4:
                album_entry["year"] = int(str(myr)[:4])

    final_extras = []
    for art_data in artist_extras.values():
        album_list = []
        art_total = 0
        for grp in art_data["albums_by_key"].values():
            grp["not_imported"] = 0
            grp["missing"] = len(grp["tracks"])
            grp["track_count"] = len(grp["tracks"])
            grp["expected_track_count"] = _expected_track_count_from_library_rows(grp["tracks"])
            grp["tracks"] = sorted(grp["tracks"], key=lambda t: t["track"] or 999)
            grp.update(_fast_album_mb_health_fields(
                grp["tracks"], grp["expected_track_count"], grp["missing"]))
            album_list.append(grp)
            art_total += grp["missing"]

        album_list.sort(key=lambda a: (
            _TYPE_ORDER.get(a.get("albumtype", ""), 6),
            a["year"] or 0,
            a["album"].lower()
        ))
        final_extras.append({
            "name": art_data["name"],
            "albums": album_list,
            "total": art_total,
            "imported": 0,
            "not_imported": 0,
            "missing": art_total,
            "empty_artist_folder": not album_list,
            "path": "",
        })

    result.extend(sorted(final_extras, key=lambda a: a["name"].lower()))
    _merge_same_name_artists(result)
    _apply_collaboration_album_views(result)
    _attach_artist_image_cache_urls(result)
    result.sort(key=lambda a: a["name"].lower())

    total_artists = len(result)
    total_albums  = sum(1 for a in result for al in a.get("albums", [])
                        if not al.get("virtual_appearance"))
    total_tracks  = sum(int(al.get("track_count") or len(al.get("tracks", [])))
                        for a in result for al in a.get("albums", [])
                        if not al.get("virtual_appearance"))

    path_diagnostics = path_resolver.summary()
    if not path_diagnostics["ok"]:
        _app_logger.warning("Library paths: %s", path_diagnostics["message"])
    payload = {
        "ok":      True,
        "artists": result,
        "stats":   {"artists": total_artists, "albums": total_albums, "tracks": total_tracks},
        "path_diagnostics": path_diagnostics,
        "library_version": library_cache.ts or time.time(),
    }
    return payload


def _album_db_folder_from_item_paths(rows: List[sqlite3.Row]) -> Optional[Path]:
    disc_sub_re = re.compile(r'^(?:cd|disc|disk)\s*0*(\d+)$', re.IGNORECASE)
    for row in rows:
        raw_path = _s(row["path"] if "path" in row.keys() else "").strip()
        if not raw_path:
            continue
        fpath = Path(raw_path)
        if not fpath.is_absolute():
            fpath = MUSIC_ROOT / raw_path
        parent = fpath.parent
        if disc_sub_re.match(parent.name):
            parent = parent.parent
        if _path_is_under(parent, MUSIC_ROOT):
            return parent
    return None


def _target_preview_year(value: Any) -> str:
    match = re.search(r"\d{4}", _s(value))
    return match.group(0) if match else ""


# ── Library scan ──────────────────────────────────────────────────────────────

_SCAN_STATE_FILE     = Path(os.environ["BEETS_SCAN_STATE_FILE"]) if os.environ.get("BEETS_SCAN_STATE_FILE", "").strip() else (WEB_MANAGER_DATA_DIR / "last_scan.txt")


def _legacy_local_scan_enabled() -> bool:
    return os.environ.get("BEETS_ENABLE_LEGACY_LOCAL_SCAN", "0").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _get_last_scan() -> float:
    """Return Unix timestamp of the last successful scan, or 0."""
    try:
        return float(_SCAN_STATE_FILE.read_text().strip())
    except Exception:
        return 0.0


def _record_scan():
    try:
        _SCAN_STATE_FILE.write_text(str(time.time()))
    except Exception:
        pass
    # The snapshot applies what the scan found as a targeted update.
    _invalidate_lib_cache()


def _album_genre_value_by_id(album_id: int) -> str:
    """Return the dominant item-level genre for an album."""
    if not album_id:
        return ""
    try:
        alb = composite_workflows.get_album(int(album_id))
        if alb:
            g = _s(alb.get("genre") or alb.get("genres") or "").strip()
            if g:
                return g
        items = composite_workflows.find_all_items_by_album_id(int(album_id))
        counts: Counter = Counter()
        for it in items:
            ig = _s(it.get("genre") or it.get("genres") or "").strip()
            if ig:
                counts[ig] += 1
        if not counts:
            return ""
        return sorted(counts.keys(), key=lambda k: (-counts[k], k.lower()))[0]
    except Exception:
        return ""


def _album_genre_value(album) -> str:
    for attr in ("genre", "genres"):
        album_value = _s(getattr(album, attr, "") or "").strip()
        if album_value:
            return album_value
    return _album_genre_value_by_id(int(getattr(album, "id", 0) or 0))


def _apply_genre_to_album(album_id: int, genre: str, log: list, env: Optional[dict] = None,
                           cancel_event=None) -> bool:
    """Write an AI-chosen genre to every track via album_metadata_repair_v1
    family. Only AI fallbacks call this, so the transaction is marked AI (C1)."""
    try:
        res = composite_workflows.update_album_metadata(album_id, {"genre": genre}, metadata_source="AI")
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "genre update failed")
    except Exception as ex:
        raise RuntimeError(f"genre DB update failed: {ex}") from ex

    _invalidate_lib_cache()
    log.append(f"  ✓ Genre set: {genre}")
    return True


# Service behind POST /api/library/fix-genres (ARCH-001): request-free,
# returns (json_body, http_status); the route and in-process callers share it.
def start_library_fix_genres(payload_in: Dict[str, Any]) -> Tuple[Any, int]:
    """Background job: run beet lastgenre for albums missing genre, then optionally
    call OpenAI for those lastgenre still couldn't tag."""
    payload  = payload_in
    force    = bool(payload.get("force"))
    use_ai   = bool(payload.get("use_ai"))

    def _do(log, cancel_event=None):
        targets = list(lib.albums([]))
        if not force:
            targets = [a for a in targets if not _album_genre_value(a)]
        targets = sorted(
            targets,
            key=lambda a: ((_s(a.albumartist).lower()), (_s(a.album).lower()), int(a.id or 0)),
        )

        if force:
            log.append(f"[1/2] Running lastgenre force re-tag for {len(targets)} album(s)…")
        else:
            log.append(f"[1/2] Running lastgenre for {len(targets)} album(s) with no genre…")

        tagged_lastfm = failed_lastfm = 0
        for idx, album in enumerate(targets, 1):
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("cancelled")
            aid = int(album.id or 0)
            name = f"{album.albumartist or '?'} - {album.album or '?'}"
            log.append(f"  [{idx}/{len(targets)}] {name}")
            before = _album_genre_value(album)
            try:
                # Controlled engine op directly (wave 27): no fake beet-CLI
                # return-code shim; result errors and exceptions both surface
                # as RuntimeError for the per-album WARN below.
                result = composite_workflows.repair_album_genre(aid, force=force, timeout=180.0)
                if not result.get("ok"):
                    raise RuntimeError(
                        str(result.get("error") or result.get("stderr") or "lastgenre repair failed"))
            except Exception as ex:
                failed_lastfm += 1
                log.append(f"    WARN lastgenre failed for album_id:{aid}: {ex}")
                continue

            _invalidate_lib_cache()
            after = _album_genre_value_by_id(aid)
            if after and after != before:
                tagged_lastfm += 1
                log.append(f"    ✓ Genre: {after}")

        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")

        if not use_ai:
            still = sum(1 for a in lib.albums([]) if not _album_genre_value(a))
            log.append(
                f"Done. Last.fm tagged {tagged_lastfm} album(s), "
                f"{failed_lastfm} failed, {still} still missing genre."
            )
            return

        api_key = _ai_api_key()
        if not api_key:
            log.append("[2/2] OPENAI_API_KEY not set — skipping AI fallback")
            return

        missing = [a for a in lib.albums([]) if not _album_genre_value(a)]
        log.append(f"[2/2] AI genre fill-in for {len(missing)} album(s)…")
        tagged = failed = 0
        for album in missing:
            if cancel_event and cancel_event.is_set():
                break
            genre = _ai_suggest_genre(
                album.albumartist or "", album.album or "", album.year, api_key, log)
            if genre:
                try:
                    _apply_genre_to_album(album.id, genre, log, cancel_event=cancel_event)
                    tagged += 1
                except Exception as ex:
                    failed += 1
                    log.append(f"  WARN album_id:{album.id}: {ex}")

        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        if failed and not tagged:
            raise RuntimeError("AI genre writes failed")

        _invalidate_lib_cache()
        parts = [f"AI tagged {tagged} album(s)"]
        if failed:
            parts.append(f"{failed} failed/cancelled")
        log.append("Done. " + ", ".join(parts) + ".")

    if force:
        label = "Force genre re-tag"
    elif use_ai:
        label = "Fix missing genres: Last.fm + AI"
    else:
        label = "Fix missing genres: Last.fm"
    job = jobs.start_python(_do, label=label, metadata={"type": "fix-genres", "force": force, "use_ai": use_ai})
    return {"ok": True, "job_id": job.job_id}, 200


_ARTIST_ALIAS_REJECTED_FILE = Path("/config/artist_alias_rejected.json")


_artist_alias_rejected_lock = threading.Lock()


def _artist_alias_group_reject_key(mb_artistid: str, names: Iterable[Any]) -> str:
    clean_names: List[str] = []
    for value in names or []:
        if isinstance(value, dict):
            value = value.get("name", "")
        key = _artist_alias_key(_s(value))
        if key:
            clean_names.append(key)
    return f"{_s(mb_artistid).strip().lower()}::{'|'.join(sorted(set(clean_names)))}"


def _artist_alias_rejected_map() -> Dict[str, Dict[str, Any]]:
    try:
        with _artist_alias_rejected_lock:
            if not _ARTIST_ALIAS_REJECTED_FILE.exists():
                return {}
            data = json.loads(_ARTIST_ALIAS_REJECTED_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                rejected = data.get("rejected") if isinstance(data.get("rejected"), dict) else data
                return rejected if isinstance(rejected, dict) else {}
            if isinstance(data, list):
                return {str(key): {"rejected_at": 0} for key in data if str(key).strip()}
    except Exception:
        pass
    return {}


def _artist_id_alias_groups(include_rejected: bool = False) -> List[Dict[str, Any]]:
    try:
        res = composite_workflows.get_artist_alias_groups()
        alias_groups = res.get("alias_groups") or res.get("groups") or []
    except Exception:
        return []

    rejected = _artist_alias_rejected_map()
    out = []
    for rec in alias_groups:
        names = rec.get("names", [])
        if len(names) < 2:
            continue
        group = dict(rec)
        group["reject_key"] = _artist_alias_group_reject_key(group["mb_artistid"], group["names"])
        if not include_rejected and group["reject_key"] in rejected:
            continue
        out.append(group)
    return sorted(out, key=lambda g: g["canonical"].casefold())


def _resolve_artist_alias_mbid(source: str, canonical: str, mb_artistid: str,
                               log: Optional[list] = None) -> str:
    """Resolve the MB artist ID for a manual alias confirmation."""
    mb_artistid = (mb_artistid or "").strip().lower()
    if _MB_UUID_RE.match(mb_artistid):
        return mb_artistid

    names = [canonical, source]
    try:
        for name in names:
            if not name:
                continue
            albums = composite_workflows.find_all_albums_by_albumartist(name.strip())
            for alb in albums:
                ids = _split_beets_multi(alb.get("mb_albumartistids")) or _split_beets_multi(alb.get("mb_albumartistid"))
                for candidate in ids:
                    candidate = _s(candidate).strip().lower()
                    if _MB_UUID_RE.match(candidate):
                        if log is not None:
                            log.append(
                                f"Resolved MusicBrainz artist ID from existing "
                                f"artist {name!r}: {candidate}"
                            )
                        return candidate
    except Exception as ex:
        if log is not None:
            log.append(f"  WARN: existing artist ID lookup failed: {ex}")

    for name in names:
        hit = _mb_artist_search_one(name)
        candidate = _s(hit.get("id", "")).strip().lower()
        if _MB_UUID_RE.match(candidate):
            if log is not None:
                log.append(
                    f"Resolved MusicBrainz artist ID from MusicBrainz search "
                    f"for {name!r}: {candidate}"
                )
            return candidate
    return ""


def _run_normalize_artists_if_needed():
    """Normalize albumartist fields in the entire library:
    - Unicode punctuation → ASCII  (Wu‐Tang Clan → Wu-Tang Clan)
    - Strip feat./ft./featuring suffixes
    - Strip comma-listed collaborators when no '&' present
      (Wiz Khalifa, Juicy J → Wiz Khalifa)
    Runs silently as a background job when anything needs fixing.
    """
    try:
        # ARCH-007 (Wave 34): structured engine read, not raw _db() SQL --
        # this background function silently no-op'd via the outer
        # `except Exception: pass` on every run in the real two-service
        # topology before this fix (found tracing this function as the
        # "sibling" of library_normalize_artists(), per its own comment
        # above, while fixing that function's identical defect).
        aa_values = composite_workflows.list_distinct_albumartists()
        to_fix = [
            (aa, _normalize_albumartist(aa))
            for aa in aa_values
            if _normalize_albumartist(aa) != aa
        ]
        if not to_fix:
            return
        def _do(log, cancel_event=None):
            # Selection (which album rows currently hold the un-normalized
            # value) is a non-mutating structured read; the actual rename is
            # one album_metadata_repair_v1 call per affected album --
            # updates={"albumartist": new_aa} already propagates to every
            # item row of that album too (create_album_metadata_plan merges
            # album-level identity fields into each item's diff when the
            # item doesn't already set its own), so no separate
            # UPDATE items SET albumartist=... step is needed.
            affected_ids: List[int] = []
            for old_aa, new_aa in to_fix:
                try:
                    rows = composite_workflows.find_all_albums_by_albumartist(old_aa)
                except (BeetsUnavailableError, BeetsError) as ex:
                    log.append(f"  Engine unavailable looking up albums for {old_aa!r}: {ex}")
                    continue
                log.append(f"  Renamed: {old_aa!r} → {new_aa!r}")
                for row in rows:
                    aid = int(row["id"])
                    try:
                        res = composite_workflows.update_album_metadata(aid, {"albumartist": new_aa}, force_write_tags=True)
                    except (BeetsUnavailableError, BeetsError) as ex:
                        log.append(f"  Engine unavailable normalizing album_id {aid}: {ex}")
                        continue
                    if not res.get("ok"):
                        log.append(f"  Engine rejected normalize for album_id {aid}: {res.get('error') or 'unknown error'}")
                        continue
                    affected_ids.append(aid)
            for i, aid in enumerate(affected_ids, 1):
                log.append(f"[{i}/{len(affected_ids)}] Moving album_id={aid}…")
                try:
                    rel_res = composite_workflows.relocate_album(aid, mode="rename")
                    if rel_res.get("ok"):
                        log.append(f"  ✓ Relocated album {aid} to: {rel_res.get('dest_dir')}")
                except Exception as _ex:
                    log.append(f"  relocate warning: {_ex}")
            _invalidate_lib_cache()
            log.append(f"Auto-normalized {len(affected_ids)} album(s) across {len(to_fix)} artist name(s).")
        jobs.start_python(_do, label="Auto-normalize artist names")
    except Exception:
        pass


def _scan_scope_label(scan_path: Path) -> str:
    try:
        resolved = scan_path.resolve(strict=False)
        if _path_under(resolved, MUSIC_ROOT):
            return "Music Library"
        if _path_under(resolved, DOWNLOADS_ROOT):
            return "Downloads"
    except Exception:
        pass
    return "Custom path"


def _album_source_folder(aid: int) -> str:
    if not aid:
        return ""
    try:
        items = composite_workflows.find_all_items_by_album_id(int(aid))
    except Exception:
        return ""
    dirs = [os.path.dirname(_s(it.get("path"))) for it in items if _s(it.get("path"))]
    dirs = [d for d in dirs if d]
    if not dirs:
        return ""
    return Counter(dirs).most_common(1)[0][0]


# ── Same Release Group ID cluster resolution ───────────────────────────────
# "Review details" used to just redirect to the Library page with no way to
# actually resolve a cluster, so the warning was permanent. These endpoints
# give the card real actions: merge, keep-separate (persisted), assign a
# specific representative release, relink to a different release/group, or
# route a partial import into the existing MBID repair machinery.

def _rgid_group_albums(rgid: str) -> List[Any]:
    rgid = _s(rgid).strip().lower()
    if not rgid:
        return []
    try:
        res = composite_workflows.get_rgid_group_detail(rgid)
        if res.get("ok"):
            return res.get("albums") or []
    except Exception:
        pass
    return []


def _artist_folder_db_counts() -> Dict[str, Dict[str, int]]:
    try:
        return beets_adapter.get_artist_counts()
    except Exception:
        return {}


def _scan_artist_folder_groups(root: str, *, use_musicbrainz: bool = False,
                               only_keys: Optional[set] = None) -> List[Dict[str, Any]]:
    root_path = Path(root)
    db_counts = _artist_folder_db_counts()
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    wanted = set(only_keys or [])
    # ARCH-020: folder listing and audio-file counts are engine-side facts --
    # Web Manager has no local media mount in the supported two-service
    # deployment and must never walk MUSIC_ROOT itself.
    entries = sorted(
        composite_workflows.get_artist_folder_inventory(str(root_path)),
        key=lambda f: _s(f.get("name")).casefold(),
    )
    for entry in entries:
        name = _s(entry.get("name"))
        if not name or name.startswith("."):
            continue
        key = _artist_folder_key(name)
        if not key:
            continue
        if wanted and key not in wanted:
            continue
        dbc = db_counts.get(name, {})
        grouped[key].append({
            "name": name,
            "path": _s(entry.get("path")) or str(root_path / name),
            "audio_files": int(entry.get("audio_files") or 0),
            "subfolders": int(entry.get("subfolders") or 0),
            "db_albums": dbc.get("albums", 0),
            "db_tracks": dbc.get("tracks", 0),
        })

    out = []
    for key, entries in grouped.items():
        mb_canonical = _mb_canonical_for_artist_entries(entries, key) if use_musicbrainz else {}
        canonical_name_from_mb = _s(mb_canonical.get("name", "")).strip()
        needs_mb_rename = bool(
            canonical_name_from_mb
            and not any(e["name"] == canonical_name_from_mb for e in entries)
            and any(_artist_folder_key(e["name"]) == _artist_folder_key(canonical_name_from_mb) for e in entries)
        )
        if len(entries) < 2 and not needs_mb_rename:
            continue
        def _looks_bad_upper(name: str) -> bool:
            letters = re.sub(r"[^A-Za-z]+", "", name)
            return len(letters) > 4 and letters.isupper()

        has_preferred_case = any(not _looks_bad_upper(e["name"]) for e in entries)

        def _score(e):
            return (
                1 if has_preferred_case and _looks_bad_upper(e["name"]) else 0,
                -int(e["db_tracks"] or 0),
                -int(e["audio_files"] or 0),
                len(e["name"]),
                e["name"].casefold(),
            )

        canonical = sorted(entries, key=_score)[0]
        if canonical_name_from_mb:
            existing_mb = next((e for e in entries if e["name"] == canonical_name_from_mb), None)
            if existing_mb:
                canonical = existing_mb
            elif needs_mb_rename:
                canonical = {
                    "name": canonical_name_from_mb,
                    "path": str(root_path / canonical_name_from_mb),
                    "audio_files": 0,
                    "subfolders": 0,
                    "db_albums": 0,
                    "db_tracks": 0,
                    "musicbrainz_synthetic": True,
                }
        sources = [e for e in entries if e["path"] != canonical["path"]]
        out.append({
            "key": key,
            "canonical": canonical,
            "sources": sources,
            "variants": entries,
            "musicbrainz": {
                "id": mb_canonical.get("id", ""),
                "name": canonical_name_from_mb,
                "score": mb_canonical.get("best_score", 0),
                "matched_entries": mb_canonical.get("entries", []),
                "disambiguation": mb_canonical.get("disambiguation", ""),
            } if mb_canonical else {},
            "rename_to_musicbrainz": bool(canonical_name_from_mb),
            "source_audio_files": sum(int(e["audio_files"] or 0) for e in sources),
            "source_folders": len(sources),
        })
    return sorted(out, key=lambda g: g["canonical"]["name"].casefold())


def _try_resolve_leaked_path(current: Path) -> Optional[Path]:
    """Strip template-token-only directory components from a path that has leaked tokens.

    Handles the common '$disc_subfolder' case: removes any path component that is
    entirely an unresolved template token, returning the shortened path.
    Returns None if no stripping is possible or the result equals the input.
    """
    parts = current.parts
    if not parts:
        return None
    filename = parts[-1]
    dir_parts = list(parts[:-1])
    cleaned: list = []
    stripped_any = False
    for part in dir_parts:
        if not part:
            continue
        remainder = _UNRESOLVED_TEMPLATE_TOKEN_RE.sub("", part).strip()
        if remainder:
            cleaned.append(part)
        else:
            stripped_any = True
    if not stripped_any or not cleaned:
        return None
    try:
        candidate = Path(cleaned[0]).joinpath(*cleaned[1:]) / filename
    except Exception:
        return None
    if not candidate.is_absolute():
        return None
    return candidate if candidate != current else None


def _scan_leaked_db_paths(progress: Optional[Any] = None,
                          cancel_event: Optional[Any] = None,
                          scan_meta: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Scan the beets DB for item rows whose paths contain unresolved template tokens.

    Returns one dict per affected row with:
        item_id, album_id, db_path (as stored), abs_path (absolute),
        resolved_path (proposed fix), file_exists_at_db_path,
        file_exists_at_resolved, safe (bool), skip_reason (str).
    """
    results: List[Dict[str, Any]] = []
    try:
        rows = beets_adapter.list_item_paths(details=True)
    except Exception as ex:
        return [{"error": str(ex)}]

    _mroot = str(MUSIC_ROOT)
    total_rows = len(rows)
    if scan_meta is not None:
        scan_meta["total_db_rows_scanned"] = total_rows
    if progress:
        progress({
            "category": "Cleanup",
            "current_task": "Scanning DB rows for leaked path-template tokens",
            "scanned_count": 0,
            "total_count": total_rows,
            "affected_count": 0,
            "safe_count": 0,
            "needs_review_count": 0,
        })
    safe_count = 0
    needs_review_count = 0
    source_missing_count = 0
    target_exists_count = 0
    for idx, row in enumerate(rows, start=1):
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        raw = row["path"]
        if isinstance(raw, bytes):
            try:
                raw_str = raw.decode("utf-8")
            except Exception:
                raw_str = raw.decode("latin-1", errors="replace")
        else:
            raw_str = _s(raw)
        if not raw_str:
            if progress and (idx == 1 or idx % 500 == 0 or idx == total_rows):
                progress({
                    "category": "Cleanup",
                    "current_task": "Scanning DB rows for leaked path-template tokens",
                    "scanned_count": idx,
                    "total_count": total_rows,
                    "remaining_count": max(0, total_rows - idx),
                    "affected_count": len(results),
                    "safe_count": safe_count,
                    "needs_review_count": needs_review_count,
                    "source_missing_count": source_missing_count,
                    "target_exists_count": target_exists_count,
                })
            continue
        if not _UNRESOLVED_TEMPLATE_TOKEN_RE.search(raw_str):
            if progress and (idx == 1 or idx % 500 == 0 or idx == total_rows):
                progress({
                    "category": "Cleanup",
                    "current_task": "Scanning DB rows for leaked path-template tokens",
                    "current_item": f"item {int(row['id'] or 0)}",
                    "scanned_count": idx,
                    "total_count": total_rows,
                    "remaining_count": max(0, total_rows - idx),
                    "affected_count": len(results),
                    "safe_count": safe_count,
                    "needs_review_count": needs_review_count,
                    "source_missing_count": source_missing_count,
                    "target_exists_count": target_exists_count,
                })
            continue

        # Resolve to absolute path
        if raw_str.startswith("/"):
            abs_path = Path(raw_str)
        else:
            abs_path = MUSIC_ROOT / raw_str

        try:
            file_at_db = abs_path.exists() and abs_path.is_file()
        except Exception:
            file_at_db = False

        resolved: Optional[Path] = _try_resolve_leaked_path(abs_path)
        file_at_resolved = False
        safe = False
        skip_reason = ""

        if file_at_db:
            # File literally exists at path with template token in it (e.g. dir named "$disc_subfolder")
            skip_reason = "File exists at leaked path — manual review needed"
        elif resolved is None:
            skip_reason = "Cannot determine target (complex or nested tokens)"
        else:
            try:
                file_at_resolved = resolved.exists() and resolved.is_file()
            except Exception:
                file_at_resolved = False
            if file_at_resolved:
                safe = True
            else:
                skip_reason = "File not found at either path"

        if safe:
            safe_count += 1
        else:
            needs_review_count += 1
        if file_at_resolved:
            target_exists_count += 1
        if not file_at_db and not file_at_resolved:
            source_missing_count += 1

        rec = {
            "item_id": int(row["id"] or 0),
            "album_id": int(row["album_id"] or 0),
            "db_path": raw_str,
            "abs_path": str(abs_path),
            "resolved_path": str(resolved) if resolved else None,
            "file_exists_at_db_path": file_at_db,
            "file_exists_at_resolved": file_at_resolved,
            "safe": safe,
            "skip_reason": skip_reason,
        }
        results.append(rec)
        if progress:
            progress({
                "category": "Cleanup",
                "current_task": "Scanning DB rows for leaked path-template tokens",
                "current_item": f"item {rec['item_id']}",
                "current_path": raw_str,
                "scanned_count": idx,
                "total_count": total_rows,
                "remaining_count": max(0, total_rows - idx),
                "affected_count": len(results),
                "safe_count": safe_count,
                "needs_review_count": needs_review_count,
                "source_missing_count": source_missing_count,
                "target_exists_count": target_exists_count,
                "skipped_count": needs_review_count,
                "current_result": (
                    "Safe repair candidate found" if safe
                    else "Leaked DB path needs review"
                ),
            })
    if progress:
        progress({
            "category": "Cleanup",
            "current_task": "Leaked DB Paths scan complete",
            "current_item": None,
            "current_path": None,
            "scanned_count": total_rows,
            "total_count": total_rows,
            "remaining_count": 0,
            "affected_count": len(results),
            "safe_count": safe_count,
            "needs_review_count": needs_review_count,
            "source_missing_count": source_missing_count,
            "target_exists_count": target_exists_count,
            "skipped_count": needs_review_count,
            "current_result": (
                f"{len(results)} leaked row(s): "
                f"{safe_count} safe, {needs_review_count} need review"
            ),
            "final_summary": _leaked_db_paths_summary(results, total_scanned=total_rows),
        })
    return results


def _folder_placeholder_summary(rows: List[Dict[str, Any]],
                                *,
                                total_scanned: Optional[int] = None) -> Dict[str, Any]:
    safe = [r for r in rows if r.get("safe")]
    unsafe = [r for r in rows if not r.get("safe")]
    return {
        "total_folders_scanned": int(total_scanned if total_scanned is not None else len(rows)),
        "placeholder_folders_found": len(rows),
        "safe_to_fix": len(safe),
        "needs_review": len(unsafe),
        "target_exists": sum(1 for r in rows if r.get("target_exists")),
        "db_tracked": sum(1 for r in rows if int(r.get("db_item_count") or 0) > 0),
        "empty_folders": sum(1 for r in rows if r.get("is_empty")),
        "skipped_unsafe": len(unsafe),
    }


def _scan_folder_name_placeholders(progress: Optional[Any] = None,
                                   cancel_event: Optional[Any] = None,
                                   scan_meta: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Scan MUSIC_ROOT album-level folders for unresolved template placeholders in their names.

    Detects patterns like {Album MbId}, {Album Mbid}, $disc_subfolder in folder names.
    Returns one dict per found folder with enough info for a safe preview/review workflow.
    Does NOT modify anything.
    """
    root = Path(MUSIC_ROOT)
    if not root.exists():
        return []

    # Build folder -> DB info map from items table
    folder_db: Dict[str, Dict[str, Any]] = {}
    try:
        rows = beets_adapter.list_item_paths(details=True)
        for row in rows:
            p = _s(row.get("path"))
            d = os.path.dirname(p) if p else ""
            if not d:
                continue
            if d not in folder_db:
                folder_db[d] = {"album_ids": set(), "item_count": 0}
            if row.get("album_id"):
                folder_db[d]["album_ids"].add(int(row["album_id"]))
            folder_db[d]["item_count"] += 1
    except Exception:
        pass

    results: List[Dict[str, Any]] = []
    seen: set = set()

    try:
        artist_dirs = [
            artist_dir for artist_dir in sorted(root.iterdir())
            if artist_dir.is_dir() and not artist_dir.name.startswith(".")
        ]
    except PermissionError:
        artist_dirs = []

    album_dirs: List[Path] = []
    skipped_count = 0
    for artist_dir in artist_dirs:
        try:
            album_dirs.extend([
                album_dir for album_dir in sorted(artist_dir.iterdir())
                if album_dir.is_dir() and not album_dir.name.startswith(".")
            ])
        except PermissionError:
            skipped_count += 1
            continue

    total_album_dirs = len(album_dirs)
    if scan_meta is not None:
        scan_meta["total_folders_scanned"] = total_album_dirs
    if progress:
        progress({
            "category": "Cleanup",
            "current_task": "Scanning folder names for unresolved placeholders",
            "scan_path": str(root),
            "scanned_count": 0,
            "total_count": total_album_dirs,
            "placeholder_count": 0,
            "safe_count": 0,
            "needs_review_count": 0,
            "skipped_count": skipped_count,
        })

    safe_count = 0
    needs_review_count = 0
    target_exists_count = 0
    db_tracked_count = 0
    empty_folder_count = 0

    for idx, album_dir in enumerate(album_dirs, start=1):
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        name = album_dir.name
        folder_str = str(album_dir)

        if progress and (idx == 1 or idx % 50 == 0 or idx == total_album_dirs):
            progress({
                "category": "Cleanup",
                "current_task": "Scanning folder names for unresolved placeholders",
                "current_path": folder_str,
                "scanned_count": idx,
                "total_count": total_album_dirs,
                "remaining_count": max(0, total_album_dirs - idx),
                "placeholder_count": len(results),
                "safe_count": safe_count,
                "needs_review_count": needs_review_count,
                "target_exists_count": target_exists_count,
                "db_tracked_count": db_tracked_count,
                "empty_folder_count": empty_folder_count,
                "skipped_count": skipped_count,
            })

        # Check for any unresolved placeholder in folder name
        has_literal = bool(_LITERAL_PLACEHOLDER_RE.search(name))
        has_token = bool(_UNRESOLVED_TEMPLATE_TOKEN_RE.search(name))
        if not (has_literal or has_token):
            continue

        key = folder_str.lower()
        if key in seen:
            continue
        seen.add(key)

        if has_literal:
            placeholder_type = "literal_placeholder"
            placeholder_desc = "{Album MbId} or {Track ArtistMbId} text was never replaced"
        else:
            placeholder_type = "template_token"
            placeholder_desc = "$variable or %func{} was never expanded"

        # Propose clean name by stripping placeholders
        clean_name = _LITERAL_PLACEHOLDER_RE.sub("", name)
        clean_name = _UNRESOLVED_TEMPLATE_TOKEN_RE.sub("", clean_name)
        clean_name = re.sub(r"\s+", " ", clean_name).strip().strip(" -_")

        proposed_folder = str(album_dir.parent / clean_name) if clean_name and clean_name != name else None
        target_exists = bool(proposed_folder and Path(proposed_folder).exists())

        # Inspect contents
        try:
            contents = list(album_dir.iterdir())
            file_count = sum(1 for f in contents if f.is_file())
            audio_count = sum(1 for f in contents if f.is_file() and f.suffix.lower() in AUDIO_EXT)
            is_empty = len(contents) == 0
        except Exception:
            file_count = -1
            audio_count = -1
            is_empty = False

        db_info = folder_db.get(folder_str, {})
        db_album_ids = sorted(db_info.get("album_ids", set()))
        db_item_count = db_info.get("item_count", 0)

        # Safety classification
        skip_reason = ""
        safe = False

        if not clean_name:
            skip_reason = "Placeholder removal results in an empty folder name"
        elif target_exists:
            skip_reason = f"Target already exists: {proposed_folder}"
        elif db_item_count > 0:
            # DB-tracked files require beet move, not just a folder rename
            skip_reason = (
                f"{db_item_count} DB-tracked item(s) — rename requires beet move, "
                "not a simple folder rename. Run beet move after fixing DB paths."
            )
        elif audio_count > 0 and db_item_count == 0:
            # Untracked audio — folder rename is possible
            safe = True
        elif is_empty:
            safe = True
        else:
            # Only non-audio files, no DB items
            safe = True

        if safe:
            safe_count += 1
        else:
            needs_review_count += 1
        if target_exists:
            target_exists_count += 1
        if db_item_count > 0:
            db_tracked_count += 1
        if is_empty:
            empty_folder_count += 1

        results.append({
            "folder": folder_str,
            "artist": album_dir.parent.name,
            "name": name,
            "clean_name": clean_name or None,
            "proposed_folder": proposed_folder,
            "placeholder_type": placeholder_type,
            "placeholder_desc": placeholder_desc,
            "is_empty": is_empty,
            "file_count": file_count,
            "audio_count": audio_count,
            "db_album_ids": db_album_ids,
            "db_item_count": db_item_count,
            "target_exists": target_exists,
            "safe": safe,
            "skip_reason": skip_reason,
        })
        if progress:
            progress({
                "category": "Cleanup",
                "current_task": "Scanning folder names for unresolved placeholders",
                "current_path": folder_str,
                "scanned_count": idx,
                "total_count": total_album_dirs,
                "remaining_count": max(0, total_album_dirs - idx),
                "placeholder_count": len(results),
                "safe_count": safe_count,
                "needs_review_count": needs_review_count,
                "target_exists_count": target_exists_count,
                "db_tracked_count": db_tracked_count,
                "empty_folder_count": empty_folder_count,
                "skipped_count": skipped_count + needs_review_count,
                "current_result": (
                    "Safe placeholder folder candidate found" if safe
                    else "Placeholder folder needs review"
                ),
            })

    sorted_results = sorted(results, key=lambda r: (r["artist"].casefold(), r["name"].casefold()))
    if progress:
        progress({
            "category": "Cleanup",
            "current_task": "Folder Names scan complete",
            "current_item": None,
            "current_path": None,
            "scanned_count": total_album_dirs,
            "total_count": total_album_dirs,
            "remaining_count": 0,
            "placeholder_count": len(sorted_results),
            "safe_count": safe_count,
            "needs_review_count": needs_review_count,
            "target_exists_count": target_exists_count,
            "db_tracked_count": db_tracked_count,
            "empty_folder_count": empty_folder_count,
            "skipped_count": skipped_count + needs_review_count,
            "current_result": (
                f"{len(sorted_results)} placeholder folder(s): "
                f"{safe_count} safe, {needs_review_count} need review"
            ),
            "final_summary": _folder_placeholder_summary(sorted_results, total_scanned=total_album_dirs),
        })
    return sorted_results


def _placeholder_norm_path(p: Any) -> str:
    """Case/sep-normalized absolute path, for matching a scan ``folder`` value
    against item dirnames and against a resume checkpoint."""
    return os.path.normcase(os.path.abspath(os.path.normpath(str(p))))


def _placeholder_folder_db(adapter: Any = None) -> Dict[str, Dict[str, Any]]:
    """dirname -> {album_ids, item_count} from the Beets item table, keyed by
    normalized path. Mirrors the scan's DB map so apply routes DB-tracked
    folders (db_item_count>0) to a Beets relocation instead of a bare rename."""
    ad = adapter or beets_adapter
    folder_db: Dict[str, Dict[str, Any]] = {}
    try:
        for row in ad.list_item_paths(details=True):
            abs_p = composite_workflows._item_abs_path(row.get("path"))
            if not abs_p:
                continue
            # Key EXACTLY as the engine's DB-reference refusal keys item paths
            # (``_library_refs_under`` -> ``norm_library_path``): absolute, with
            # a symlinked MUSIC_ROOT rewritten onto its realpath. A relative or
            # realpath-desynced DB path that raw ``os.path.dirname`` missed is
            # now seen, so apply and engine agree on which folders are tracked
            # (C5/C6) and no tracked path is bare-renamed into PATH_IS_TRACKED.
            d = os.path.dirname(composite_workflows.norm_library_path(abs_p))
            if not d:
                continue
            key = d
            slot = folder_db.setdefault(key, {"album_ids": set(), "item_count": 0})
            if row.get("album_id"):
                slot["album_ids"].add(int(row["album_id"]))
            slot["item_count"] += 1
    except Exception:
        pass
    return folder_db


def _placeholder_folder_tracked(folder_db: Dict[str, Dict[str, Any]], folder: Any) -> Tuple[List[int], int]:
    """Descendant-aware (not immediate-dirname-only) tracked lookup for the
    apply/preview top gate, so a DB-tracked album whose tracks live under a
    DISC SUBFOLDER is HELD identically in preview and apply (C6) -- matching
    the engine's refusal, which is descendant-aware (``_library_refs_under``
    uses ``startswith``). Returns (album_ids, item_count) summed over the
    folder itself and every folder beneath it.

    ``folder`` is normalized through ``norm_library_path`` -- the SAME
    transform ``folder_db`` keys the item paths with and the engine refuses
    with -- so a symlinked/realpath-desynced MUSIC_ROOT is classified
    identically here and in the engine (C5), never bare-renamed.

    ponytail: O(candidates x dirnames) scan; the candidate list is the small
    placeholder subset and this is a cleanup path, not hot. Key by ancestor if
    it ever shows up hot."""
    key = composite_workflows.norm_library_path(folder)
    prefix = key.rstrip(os.sep) + os.sep
    album_ids: set = set()
    item_count = 0
    for dk, slot in folder_db.items():
        if dk == key or dk.startswith(prefix):
            album_ids |= set(slot.get("album_ids") or ())
            item_count += int(slot.get("item_count") or 0)
    return sorted(album_ids), item_count


def _ops_cover_source(operations: List[Dict[str, Any]], source: Any) -> bool:
    """True when ``operations`` already carries a write-ahead marker for this
    source folder (so resume need not re-recover it)."""
    key = _placeholder_norm_path(source)
    return any(op.get("source") and _placeholder_norm_path(op["source"]) == key
               for op in operations)


def _find_applied_folder_op(source: Any, store: Any = None) -> Optional[Dict[str, Any]]:
    """Find the folder_cleanup_v1 op that renamed ``source`` and left a
    rollback record, to recover an apply that crashed after the physical
    rename but before its op reached the job checkpoint (F2). Returns the most
    recent matching ``{operation_id, kind}`` or ``None`` when nothing applied."""
    # C8: scan rows and match the STRUCTURED source (moved_records below), NOT
    # query=str(source) -- the query does a substring match on JSON-serialized
    # fields, so a folder name with a double-quote or backslash never matches
    # its escaped form (silent recovery miss).
    # ponytail: newest 500 rows (st.list caps there); recovery is the resume
    # right after the crash, so the op we want is always recent. Paginate if a
    # deployment ever buries it under 500 newer transactions.
    st = store or composite_workflows.get_default_store()
    key = _placeholder_norm_path(source)
    try:
        rows, _total = st.list(limit=500)
    except Exception:
        return None
    for row in rows:  # newest first
        meta = row.get("metadata") or {}
        if meta.get("mutation_family") != "folder_cleanup_v1":
            continue
        if row.get("status") not in ("Completed", "Failed", "Partially Rolled Back", "Running"):
            continue
        recs = ((meta.get("engine_result") or {}).get("moved_records")
                or meta.get("moved_records") or [])
        if any(mr.get("source") and _placeholder_norm_path(mr["source"]) == key for mr in recs):
            return {"operation_id": row.get("id"), "kind": "folder"}
    return None


def _run_folder_rename_batch(
    folders: List[str],
    *,
    classify: Any,
    preview_task: str,
    apply_task: str,
    dry_run: bool,
    approved_by: str,
    cancel_event: Optional[Any],
    update_state: Optional[Any],
    resume_done: Optional[set],
    prior_operations: Optional[List[Dict[str, Any]]],
    batch_limit: int,
    adapter: Any,
    store: Any,
) -> Dict[str, Any]:
    """The one checkpointed rename loop behind the placeholder and MBID applies.

    ``classify(source)`` decides what a folder should become and returns its
    audit ``record`` plus an ``action``: ``skip`` (with ``reason``, ``note`` and
    optional ``extra``), ``already_correct``, ``relocate`` (with ``album_id``) or
    ``rename`` (with ``target``). This runner owns everything that keeps a batch
    safe and resumable: cancel, resume, the live source/target gates, the batch
    budget, preview, the write-ahead checkpoint, and the summary.

    An exception from ``classify`` (a provider failure) aborts the run.
    """
    resume_done_originals = list(resume_done or [])
    resume_keys = {_placeholder_norm_path(f) for f in resume_done_originals}

    # Carry a resumed run's earlier ops forward so one rollback-by-job undoes
    # the whole batch even if it was applied across several resumed jobs.
    operations: List[Dict[str, Any]] = list(prior_operations or [])
    applied: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    already_correct: List[Dict[str, Any]] = []
    done_folders: List[str] = list(resume_done_originals)
    processed = 0
    attempted = 0  # F3: only actionable rows (a mutation, or a dry-run would-change)
    #                count against batch_limit, never a skip -- else a leading
    #                persistent skip consumes the batch budget and resume stalls.
    total = len(folders)

    def _emit(current: Optional[str] = None, result: Optional[str] = None) -> None:
        if not update_state:
            return
        update_state({
            "category": "Cleanup",
            "current_task": preview_task if dry_run else apply_task,
            "current_path": current,
            "total_count": total,
            "scanned_count": processed,
            "remaining_count": max(0, total - processed),
            "changed_count": len(applied),
            "already_correct_count": len(already_correct),
            "skipped_count": len(skipped),
            "error_count": len(errors),
            "current_result": result,
            # Durable progress: resume reads this to skip finished folders, and
            # rollback reads ``operations`` to undo the batch.
            "checkpoint": {"done_folders": list(done_folders), "operations": list(operations)},
        })

    def _relocate_tracked(aid: int, record: Dict[str, Any]) -> None:
        """Write-ahead album relocation: the real op id is recorded BEFORE the
        move, so a crash is always reachable by rollback-by-job (kind album)."""
        plan = composite_workflows.plan_album_relocation(album_id=int(aid), mode="rename",
                                                         adapter=adapter, store=store)
        if not plan.get("ok"):
            errors.append({**record, "code": plan.get("code"), "error": plan.get("error")})
            _emit(record["folder"], f"error: {plan.get('code')}")
            return
        op_id = plan["operation_id"]
        operations.append({"operation_id": op_id, "kind": "album"})
        _emit(record["folder"], "relocating")
        from backend.resource_locks import approve_preview, cancel_unclaimed_on_error
        if approve_preview(store, op_id, approved_by) is None:
            errors.append({**record, "code": "not_preview", "operation_ids": [op_id]})
            _emit(record["folder"], "error: not_preview")
            return
        try:
            with cancel_unclaimed_on_error(store, op_id):
                res = composite_workflows.apply_album_relocation(op_id, adapter=adapter, store=store)
        except Exception as exc:
            errors.append({**record, "code": "apply_raised", "error": type(exc).__name__,
                           "operation_ids": [op_id]})
            _emit(record["folder"], f"error: {type(exc).__name__}")
            return
        if res.get("ok"):
            done_folders.append(record["folder"])
            applied.append({**record, "operation_ids": [op_id], "dest_dir": res.get("dest_dir")})
            _emit(record["folder"], "relocated")
        else:
            errors.append({**record, "code": res.get("code"), "error": res.get("error"),
                           "operation_ids": [op_id]})
            _emit(record["folder"], f"error: {res.get('code')}")

    for folder in folders:
        if cancel_event and cancel_event.is_set():
            break
        if _placeholder_norm_path(folder) in resume_keys:
            continue
        processed += 1
        source = Path(folder)
        decision = classify(source)
        record = decision["record"]
        action = decision["action"]

        if action == "skip":
            skipped.append({**record, "reason": decision["reason"], **decision.get("extra", {})})
            _emit(str(source), decision["note"])
            continue
        if action == "already_correct":
            already_correct.append({**record, "reason": "already_correct"})
            _emit(str(source), "already correct")
            continue

        # Hard gates (re-verified live) -- never touch a collision or a no-op.
        if action == "rename":
            target = decision["target"]
            if not source.exists():
                # Already renamed (resumed), or a prior run crashed after the
                # rename but before its op reached the checkpoint. Recover the op
                # (F2) so rollback-by-job can still undo it; don't silently drop it.
                # Preview never emits ops, so recovery is apply-only.
                if not dry_run and not _ops_cover_source(operations, source):
                    recovered = _find_applied_folder_op(source, store)
                    # C4: dedupe by operation_id. Carried prior_operations and
                    # F1-captured failure ops have no "source" key, so
                    # _ops_cover_source can't see them; without this, a resume
                    # re-recovers an op already present, which then rolls back
                    # twice and reports rollback_not_eligible on the second pass.
                    if recovered and not any(
                            o.get("operation_id") == recovered["operation_id"] for o in operations):
                        operations.append(recovered)
                skipped.append({**record, "reason": "source_missing"})
                done_folders.append(str(source))
                _emit(str(source), "skipped (source already gone)")
                continue
            if target.exists():
                skipped.append({**record, "reason": "target_exists"})
                _emit(str(source), "skipped (target exists -- needs review)")
                continue

        # F3: only an actionable row consumes the batch budget.
        if batch_limit and attempted >= batch_limit:
            processed -= 1  # not acted this run; resume retries it
            break
        attempted += 1

        if dry_run:
            would = "relocate" if action == "relocate" else "rename"
            applied.append({**record, "would": would})
            _emit(str(source), f"would {would}")
            continue

        if action == "relocate":
            _relocate_tracked(decision["album_id"], record)
            continue

        # F2 write-ahead: persist the intent to the checkpoint BEFORE the
        # rename, so a crash between the rename and recording the op still
        # leaves a breadcrumb that rollback-by-job resolves to the applied op.
        marker = {"pending": True, "kind": "folder", "source": str(source)}
        operations.append(marker)
        _emit(str(source), "renaming")
        try:
            res = composite_workflows.safe_rename_library_folder(
                str(source), str(target), approved_by, store=store)
        except Exception as exc:
            # Crash/transport mid-apply: leave the marker in ``operations`` so
            # rollback-by-job recovers the op from the store (F2); count it as
            # an error so the job is not reported successful (F4).
            errors.append({**record, "code": "apply_raised", "error": type(exc).__name__})
            _emit(str(source), f"error: {type(exc).__name__}")
            continue

        operations[:] = [o for o in operations if o is not marker]
        if res.get("ok"):
            new_ops = res.get("operations") or (
                [{"operation_id": res["operation_id"], "kind": "folder"}]
                if res.get("operation_id") else [])
            operations.extend(new_ops)
            done_folders.append(str(source))
            applied.append({**record, "operation_ids": [o["operation_id"] for o in new_ops]})
            _emit(str(source), "renamed")
        elif res.get("code") == "folder_cleanup_db_references" or res.get("step_error_code") == "PATH_IS_TRACKED":
            # Beets refused: the folder still holds tracked items -- caught by
            # the plan-time DB-reference check (``folder_cleanup_db_references``)
            # OR the plugin's apply-time guard (``PATH_IS_TRACKED``), which reads
            # the live Beets DB directly. Web Manager's own path view missed it
            # (a disk-only row that just gained items, or a path-representation
            # gap between the adapter and Beets), so it was routed here as a bare
            # rename. Both guards precede the on-disk rename, so NOTHING was
            # mutated: refund the budget (C5) and HOLD for a direct relocation,
            # never record a failed job on a folder that is actually tracked.
            attempted -= 1
            skipped.append({**record, "reason": "became_tracked_needs_relocation",
                            "error": res.get("error")})
            _emit(str(source), "skipped (DB-tracked -- needs relocation)")
        else:
            # F1: a failure after a rollback record was written leaves its op
            # in ``operations`` so rollback-by-job can reach the partial apply.
            new_ops = list(res.get("operations") or [])
            if not new_ops and res.get("operation_id"):
                new_ops = [{"operation_id": res["operation_id"], "kind": "folder"}]
            operations.extend(new_ops)
            errors.append({**record, "code": res.get("code"), "error": res.get("error"),
                           "operation_ids": [o["operation_id"] for o in new_ops]})
            _emit(str(source), f"error: {res.get('code')}")

    cancelled = bool(cancel_event and cancel_event.is_set())
    skipped_by_reason: Dict[str, int] = {}
    for s in skipped:
        skipped_by_reason[s["reason"]] = skipped_by_reason.get(s["reason"], 0) + 1
    summary = {
        "dry_run": dry_run,
        "total_selected": total,
        "processed": processed,
        "changed_count": len(applied) if not dry_run else 0,
        "would_change_count": len(applied) if dry_run else 0,
        "already_correct_count": len(already_correct),
        "skipped_count": len(skipped),
        "skipped_by_reason": skipped_by_reason,
        "error_count": len(errors),
        "remaining_count": max(0, total - processed),
        "cancelled": cancelled,
    }
    return {
        # F4: a run with any error is NOT a success -- job_engine.reports_failure
        # records it as a failed job. All recovery/audit records are preserved
        # (operations, applied, skipped, errors) so the operator can roll back.
        "ok": len(errors) == 0,
        "dry_run": dry_run,
        "operations": operations,
        "applied": applied,
        "skipped": skipped,
        "errors": errors,
        "already_correct": already_correct,
        "done_folders": done_folders,
        "final_summary": summary,
    }


def _apply_folder_name_placeholders(
    folders: Optional[List[str]] = None,
    *,
    dry_run: bool = True,
    approved_by: str = "operator (folder placeholder apply)",
    cancel_event: Optional[Any] = None,
    update_state: Optional[Any] = None,
    resume_done: Optional[set] = None,
    prior_operations: Optional[List[Dict[str, Any]]] = None,
    batch_limit: int = 0,
    adapter: Any = None,
    store: Any = None,
) -> Dict[str, Any]:
    """Rename placeholder album folders to their clean names through the
    canonical mutation engine. Preview (``dry_run``) never mutates.

    ``folders`` is an explicit list of absolute folder paths (from the scan's
    ``folder`` field). When omitted, every ``safe`` disk-only row of a fresh
    scan is used (the 52 ``target_exists`` review cases are never auto-fixed).

    This flow handles DISK-ONLY folders only: each row is RE-VERIFIED live at
    apply time (source present, target still absent, still disk-only) to avoid
    races with the background reconcile, then renamed through folder_cleanup_v1
    (plan -> approve -> apply), which confines to MUSIC_ROOT, rejects symlinks
    and an existing target, re-checks folder identity, and records the move for
    rollback.

    A DB-tracked folder (db_item_count>0) is NOT renamed here (F5): its clean
    destination is whatever Beets' path templates compute, which this flow
    cannot preview without applying and which could merge into an existing
    folder via Beets suffixing. Such a folder is held for review
    (``reason="tracked_needs_relocation"``); relocate the album(s) directly
    through the album-relocation flow instead. The same holds when a disk-only
    row gains Beets items mid-run (``folder_cleanup_db_references``).

    Returns ``operations`` (operation ids + kind) so a single rollback can
    restore every renamed folder from the transaction audit records. An op is
    written ahead to the checkpoint BEFORE its rename so a crash still leaves it
    reachable by rollback-by-job. ``ok`` is False when any row errored, so a
    partial/failed apply is never recorded as a successful job (F4).
    """
    from backend.cleanup_service import _canonical_folder_name

    if folders is None:
        scan_rows = _scan_folder_name_placeholders(cancel_event=cancel_event)
        folders = [r["folder"] for r in scan_rows
                   if r.get("safe") and int(r.get("db_item_count") or 0) == 0]

    folder_db = _placeholder_folder_db(adapter)

    def _classify(source: Path) -> Dict[str, Any]:
        proposed = _canonical_folder_name(source)
        # C6: descendant-aware, matching the engine's DB-reference refusal, so a
        # disc-subfolder album is held in preview and apply alike (preview==apply).
        album_ids, item_count = _placeholder_folder_tracked(folder_db, str(source))
        record = {
            "folder": str(source),
            "proposed_folder": str(proposed) if proposed else None,
            "db_item_count": item_count,
            "db_album_ids": album_ids,
            "mechanism": "folder_rename",
        }
        # F5: a DB-tracked folder is held for review, never bare-renamed. Its
        # clean destination is the Beets template, which this flow cannot
        # preview and which could merge into an existing folder.
        if item_count > 0:
            return {"record": record, "action": "skip", "reason": "tracked_needs_relocation",
                    "extra": {"error": "DB-tracked folder; relocate the album(s) directly."},
                    "note": "skipped (DB-tracked -- relocate the album directly)"}
        if proposed is None:
            return {"record": record, "action": "skip", "reason": "no_clean_name",
                    "note": "skipped (no clean name)"}
        return {"record": record, "action": "rename", "target": proposed}

    return _run_folder_rename_batch(
        folders, classify=_classify,
        preview_task="Previewing placeholder folder renames",
        apply_task="Renaming placeholder folders",
        dry_run=dry_run, approved_by=approved_by, cancel_event=cancel_event,
        update_state=update_state, resume_done=resume_done,
        prior_operations=prior_operations, batch_limit=batch_limit,
        adapter=adapter, store=store)


def _rollback_folder_placeholder_apply(
    operations: List[Dict[str, Any]],
    *,
    cancel_event: Optional[Any] = None,
    update_state: Optional[Any] = None,
    adapter: Any = None,
    store: Any = None,
) -> Dict[str, Any]:
    """Undo a placeholder-folder apply from its transaction audit records:
    folder renames through folder_cleanup_v1 rollback, DB-tracked relocations
    through album-relocation rollback. Each leaves Beets to move files back and
    refuses (changing nothing) if the folder changed since.

    A write-ahead marker (``pending`` entry with ``source`` and no
    ``operation_id``, left by an apply that crashed mid-rename) is resolved
    against the store to the op that actually applied (F2), so rollback-by-job
    reaches a partially-applied op even when its id never reached the
    checkpoint. A marker with nothing applied is a no-op."""
    rolled_back: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    # Undo in reverse so a folder renamed after another is restored first.
    for op in reversed(list(operations or [])):
        if cancel_event and cancel_event.is_set():
            break
        op_id = op.get("operation_id")
        kind = op.get("kind") or "folder"
        if not op_id and op.get("pending") and op.get("source"):
            recovered = _find_applied_folder_op(op["source"], store)
            if recovered is None:
                continue  # crashed before any rename; nothing to undo
            op_id, kind = recovered["operation_id"], recovered["kind"]
        if not op_id:
            continue
        try:
            if kind == "album":
                res = composite_workflows.rollback_album_relocation(op_id, adapter=adapter, store=store)
            else:
                res = composite_workflows.rollback_folder_cleanup(op_id, store=store)
        except Exception as exc:  # pragma: no cover - defensive
            errors.append({"operation_id": op_id, "kind": kind, "error": type(exc).__name__})
            continue
        if res.get("ok"):
            rolled_back.append({"operation_id": op_id, "kind": kind, "status": res.get("status")})
        elif res.get("code") == "rollback_not_eligible":
            # C7: the op provably wrote nothing (an unapplied status: a failed
            # safe_rename that returned an operation_id but mutated nothing --
            # not_approved/already_applied), or it is already Rolled Back. Either
            # way the folder is already in its original state, so this is a
            # rollback no-op, not a failure of rollback-by-job.
            rolled_back.append({"operation_id": op_id, "kind": kind,
                                "status": res.get("status"), "noop": True})
        else:
            errors.append({"operation_id": op_id, "kind": kind,
                           "code": res.get("code"), "error": res.get("error")})
        if update_state:
            update_state({
                "category": "Cleanup",
                "current_task": "Rolling back placeholder folder renames",
                "changed_count": len(rolled_back),
                "error_count": len(errors),
                "current_result": f"rolled back {len(rolled_back)} of {len(operations or [])}",
            })
    return {
        "ok": not errors,
        "rolled_back": rolled_back,
        "errors": errors,
        "final_summary": {
            "requested": len(operations or []),
            "rolled_back_count": len(rolled_back),
            "error_count": len(errors),
        },
    }


# -- folder MBID-name apply (Lidarr-resolved) ---------------------------------
# Name every album folder `Album (Year) {release-group-mbid}` using the Lidarr
# release-group resolver, through the SAME hardened machinery as the folder
# placeholder apply above (write-ahead checkpoint, batch_limit counts only
# mutations, resume dedup, descendant-aware tracked detection, rollback-by-job
# via _rollback_folder_placeholder_apply). The ONLY real change vs the
# placeholder apply is the target name: the MBID comes verbatim from the
# resolver (MBID substitution) instead of stripping the token.

_ARTIST_FOLDER_MBID_RE = re.compile(r"\(([0-9a-fA-F-]{36})\)")


def _artist_mbid_from_folder(name: Any) -> str:
    """The artist MBID from a `<Artist> (<artist-mbid>)` folder name, or "".
    Only a syntactically valid MBID is returned (never guessed)."""
    for m in _ARTIST_FOLDER_MBID_RE.finditer(_s(name)):
        if _MB_UUID_RE.match(m.group(1)):
            return m.group(1).strip().lower()
    return ""


def _iter_album_folders(cancel_event: Optional[Any] = None) -> List[Path]:
    """Every `<artist>/<album>` directory under MUSIC_ROOT (two levels down),
    the same walk the placeholder scan uses, dotfiles skipped."""
    root = Path(MUSIC_ROOT)
    out: List[Path] = []
    if not root.exists():
        return out
    try:
        artist_dirs = sorted(d for d in root.iterdir() if d.is_dir() and not d.name.startswith("."))
    except PermissionError:
        return out
    for artist_dir in artist_dirs:
        if cancel_event and cancel_event.is_set():
            break
        try:
            out.extend(sorted(d for d in artist_dir.iterdir()
                              if d.is_dir() and not d.name.startswith(".")))
        except PermissionError:
            continue
    return out


def _album_rgid_via_adapter(adapter: Any, album_ids: List[int]) -> str:
    """The DB mb_releasegroupid for these album id(s), via the passed adapter
    (not the global), so the tracked-relocation gate can prove the DB already
    carries the resolver's MBID before relocating. "" if none is valid."""
    ad = adapter or beets_adapter
    for aid in album_ids:
        try:
            alb = ad.get_album(int(aid))
        except Exception:
            alb = None
        if alb:
            rg = _s(alb.get("mb_releasegroupid")).strip().lower()
            if _MB_UUID_RE.match(rg):
                return rg
    return ""


def _album_db_paths_stale(adapter: Any, album_id: int) -> bool:
    """True when Beets points this album at paths that are no longer on disk
    (the strip-desync: an earlier folder rename moved the files but the DB
    still names the old location, or ``include_paths`` reports nothing).

    A relocation moves files FROM their recorded DB paths, so against a stale
    DB it would skip every track (a partial-move error) and leave DB and disk
    inconsistent. Detecting it lets the caller HOLD (``needs_db_resync``)
    instead of erroring or desyncing further -- never losing a file.

    Uses ``os.path.exists`` (follows symlinks), not ``lexists``: a DANGLING
    symlink at the DB path has no real file for Beets to move, so it must be
    treated as stale -> HOLD, never relocated into a loud partial_move."""
    ad = adapter or beets_adapter
    try:
        album = ad.get_album(int(album_id), expand=True)
    except Exception:
        return True
    if not album:
        return True
    paths = composite_workflows._album_item_paths(album, ad, int(album_id))
    if not paths:
        return True
    return any(not os.path.exists(composite_workflows._item_abs_path(p))
               for p in paths.values())


def _apply_folder_mbid_names(
    folders: Optional[List[str]] = None,
    *,
    dry_run: bool = True,
    approved_by: str = "operator (folder MBID-name apply)",
    cancel_event: Optional[Any] = None,
    update_state: Optional[Any] = None,
    resume_done: Optional[set] = None,
    prior_operations: Optional[List[Dict[str, Any]]] = None,
    batch_limit: int = 0,
    adapter: Any = None,
    store: Any = None,
    resolver: Any = None,
    resolver_timeout: float = 30.0,
) -> Dict[str, Any]:
    """Rename every album folder to `Album (Year) {release-group-mbid}` using
    the Lidarr resolver, through the canonical mutation engine. Preview
    (``dry_run``) never mutates.

    The Lidarr fetch is SCOPED to the distinct artist MBIDs of the selected
    folders (``LidarrRgidResolver.from_lidarr(artist_mbids=...)``): one
    ``GET /api/v1/artist`` plus one ``GET /api/v1/album?artistId=`` per artist,
    never the full 37k-album list. A ``provider_boundary.ProviderError`` from it
    ABORTS the run, touching nothing -- a provider failure is never downgraded
    to an "unresolved" row. ``resolver`` may be injected (tests); otherwise it
    is built here.

    Per album folder, with the resolver's verdict and a live tracked-status
    re-check (descendant-aware, matching the engine's DB-reference refusal):
      * unresolved                     -> SKIP, carry the resolver's reason.
      * resolved, basename == target   -> already_correct (idempotent skip).
      * resolved, DB-tracked           -> relocate_album ONLY when the DB's
            mb_releasegroupid already equals the resolver's (so the
            template-driven rename writes the resolver's MBID, never another);
            otherwise HELD (``tracked_rgid_mismatch`` / ``tracked_multiple_albums``).
            Tracked status is the SAME descendant-aware, realpath-aware
            DB-reference check the engine refuses with (``norm_library_path``),
            so no tracked (or realpath-desynced) folder is bare-renamed into a
            PATH_IS_TRACKED error. When the DB names paths no longer on disk
            (the strip-desync), it is HELD (``needs_db_resync``) rather than
            relocated off stale paths -- never losing a file or desyncing.
      * resolved, disk-only, target absent -> rename via folder_cleanup_v1.
      * resolved, target path exists   -> HELD (``target_exists``), never clobbered.

    The MBID written to disk (a folder rename) or to the DB template (a
    relocation) is ALWAYS the resolver's, taken verbatim -- nothing is invented.
    Resumable and rollback-by-job identical to the placeholder apply:
    ``operations`` (folder/album op ids, with a write-ahead marker before each
    mutation) feeds ``_rollback_folder_placeholder_apply``. ``ok`` is False when
    any row errored (F4).
    """
    from backend.cleanup_service import _album_cleanup_canonical_name, _album_cleanup_parse_folder_name
    from backend.lidarr_rgid_resolver import LidarrRgidResolver

    st = store if store is not None else composite_workflows.get_default_store()

    if folders is None:
        folders = [str(d) for d in _iter_album_folders(cancel_event=cancel_event)]

    # Scope the Lidarr fetch to the artists actually present on disk instead of
    # pulling Lidarr's ENTIRE album DB (37k+ albums / ~315 MB, which times out on
    # a large Lidarr). Each folder yields one artist MBID; collect the DISTINCT
    # set and fetch only those artists' albums. A provider failure propagates
    # and aborts the run.
    if resolver is None:
        needed_artist_mbids = {_artist_mbid_from_folder(Path(f).parent.name) for f in folders}
        needed_artist_mbids.discard("")
        resolver = LidarrRgidResolver.from_lidarr(
            artist_mbids=needed_artist_mbids, timeout=resolver_timeout)

    folder_db = _placeholder_folder_db(adapter)

    def _classify(source: Path) -> Dict[str, Any]:
        parsed = _album_cleanup_parse_folder_name(source.name)
        artist_mbid = _artist_mbid_from_folder(source.parent.name)
        album_ids, item_count = _placeholder_folder_tracked(folder_db, str(source))
        record: Dict[str, Any] = {
            "folder": str(source),
            "artist_mbid": artist_mbid,
            "album_title": parsed["title"],
            "album_year": parsed["year"],
            "db_item_count": item_count,
            "db_album_ids": album_ids,
        }

        def _skip(reason: str, note: str, **extra: Any) -> Dict[str, Any]:
            return {"record": record, "action": "skip", "reason": reason, "note": note, "extra": extra}

        verdict = resolver.resolve(artist_mbid=artist_mbid, album_title=parsed["title"],
                                   album_year=parsed["year"], album_basename=source.name)
        if verdict.get("status") != "resolved":
            return _skip(verdict.get("reason") or "unresolved",
                         f"skipped (unresolved: {verdict.get('reason')})",
                         resolver_status="unresolved")

        rgid = verdict["release_group_mbid"]
        target_name = _album_cleanup_canonical_name(parsed["title"], parsed["year"], rgid)
        target_path = source.parent / target_name
        record.update({"release_group_mbid": rgid, "matched_tier": verdict.get("matched_tier"),
                       "target_name": target_name, "proposed_folder": str(target_path)})

        # Idempotent: the folder is already named exactly as the resolver says.
        if source.name == target_name:
            return {"record": record, "action": "already_correct"}

        if item_count <= 0:
            # Disk-only: rename the folder through folder_cleanup_v1.
            record["mechanism"] = "folder_rename"
            return {"record": record, "action": "rename", "target": target_path}

        # A DB-tracked album is renamed only by moving its files through Beets
        # (relocate), so its DB paths follow. relocate writes the folder name
        # from the DB's template (the DB mb_releasegroupid) -- so we relocate
        # ONLY when the DB already carries the resolver's MBID, never writing a
        # non-resolver MBID.
        record["mechanism"] = "album_relocation"
        if len(album_ids) != 1:
            return _skip("tracked_multiple_albums", "skipped (multiple tracked albums)",
                         error=f"Folder maps to {len(album_ids)} albums; relocate each directly.")
        db_rgid = _album_rgid_via_adapter(adapter, album_ids)
        if db_rgid != rgid:
            return _skip("tracked_rgid_mismatch", "skipped (DB rgid != resolver rgid)",
                         db_release_group_mbid=db_rgid,
                         error="DB release-group MBID differs from Lidarr's; held for review.")
        # Never clobber an existing same-parent target (the common case).
        if target_path.exists() and _placeholder_norm_path(target_path) != _placeholder_norm_path(source):
            return _skip("target_exists", "skipped (target exists -- needs review)")
        # Strip-desync: the DB may name paths an earlier rename already moved
        # away. Relocation moves files FROM the DB paths, so a stale DB would
        # skip every track and leave DB/disk inconsistent. HOLD for a resync
        # (preview == apply), never error, never lose a file.
        if _album_db_paths_stale(adapter, album_ids[0]):
            return _skip("needs_db_resync", "skipped (needs DB resync)",
                         error="Beets points this album at paths that are no longer on disk; "
                               "resync the DB to the current folder, then rename.")
        return {"record": record, "action": "relocate", "album_id": album_ids[0]}

    return _run_folder_rename_batch(
        folders, classify=_classify,
        preview_task="Previewing MBID folder renames",
        apply_task="Renaming folders to Album (Year) {release-group-mbid}",
        dry_run=dry_run, approved_by=approved_by, cancel_event=cancel_event,
        update_state=update_state, resume_done=resume_done,
        prior_operations=prior_operations, batch_limit=batch_limit,
        adapter=adapter, store=st)


def _root_folder_repair_scan(root: Optional[Path] = None) -> Dict[str, Any]:
    """Find MUSIC_ROOT top-level entries that are actually album/singleton
    folders sitting one level too shallow, e.g. "/data/media/music/Aaliyah
    (2001)" instead of "/data/media/music/Aaliyah (mbid)/Aaliyah (2001)
    {rgid}". A real artist folder in this library always has at least one
    album subfolder underneath it; anything with zero subfolders directly
    under root is either leftover empty junk or content that never got its
    artist-folder wrapper (both invisible to the normal artist/album scans,
    which only look one level down from root for albums)."""
    scan_root = (root or MUSIC_ROOT).resolve(strict=False)
    if not scan_root.exists() or not scan_root.is_dir():
        raise RuntimeError(f"Music library root is not accessible: {scan_root}")

    try:
        top_dirs = [
            p for p in sorted(scan_root.iterdir(), key=lambda x: x.name.casefold())
            if p.is_dir() and not p.name.startswith(".")
        ]
    except Exception as exc:
        raise RuntimeError(f"Could not list {scan_root}: {exc}")

    # Item id -> its top-level folder name, for items whose path is exactly
    # "<folder>/<file>" directly under MUSIC_ROOT (no artist-folder level).
    # Beets stores absolute paths; they used to be skipped, so a tracked
    # shallow folder was queued as "untracked audio". Never strip: a leading
    # space is part of a folder name such as " (0000)" (D6).
    shallow_by_folder: Dict[str, List[int]] = {}
    singleton_tops: set = set()
    roots = {scan_root.as_posix(), Path(root or MUSIC_ROOT).as_posix()}
    try:
        for item in lib.items([]):
            path = _s(getattr(item, "path", "")).replace("\\", "/")
            if not path:
                continue
            if path.startswith("/"):
                base = next((r for r in roots if path.startswith(r.rstrip("/") + "/")), None)
                if base is None:
                    continue
                path = path[len(base.rstrip("/")) + 1:]
            parts = path.split("/")
            if not int(getattr(item, "album_id", 0) or 0):
                # A Beets singleton sits where the user's own `paths: singleton:`
                # template put it (e.g. "Singles/$artist - $title"); its folder
                # is never an album that lost its artist wrapper (C3).
                singleton_tops.add(parts[0])
            elif len(parts) == 2:
                shallow_by_folder.setdefault(parts[0], []).append(int(item.id))
    except Exception:
        pass

    empty_folders: List[str] = []
    shallow_folders: List[Dict[str, Any]] = []
    orphaned_folders: List[Dict[str, Any]] = []

    for top in top_dirs:
        try:
            children = list(top.iterdir())
        except Exception:
            continue
        subdirs = [c for c in children if c.is_dir() and not c.name.startswith(".")]
        if subdirs:
            continue  # real artist folder; its albums live one level down
        if top.name in singleton_tops:
            continue  # Beets' own singleton folder (`paths: singleton:`), not a lost album

        item_ids = shallow_by_folder.get(top.name) or []
        if item_ids:
            shallow_folders.append({
                "folder": str(top),
                "name": top.name,
                "item_ids": sorted(item_ids),
                "item_count": len(item_ids),
            })
            continue

        files = [c for c in children if c.is_file()]
        if not files:
            empty_folders.append(str(top))
            continue

        has_audio = any(c.suffix.lower() in AUDIO_EXT for c in files)
        orphaned_folders.append({
            "folder": str(top),
            "name": top.name,
            "file_count": len(files),
            "has_audio": has_audio,
        })

    return {
        "ok": True,
        "root": str(scan_root),
        "empty_folders": empty_folders,
        "shallow_folders": shallow_folders,
        "orphaned_folders": orphaned_folders,
        "summary": {
            "empty_count": len(empty_folders),
            "shallow_folder_count": len(shallow_folders),
            "shallow_item_count": sum(f["item_count"] for f in shallow_folders),
            "orphaned_count": len(orphaned_folders),
        },
    }


def _root_folder_repair_apply_safe(log: List[str], cancel_event: Optional[Any] = None,
                                   progress: Optional[Any] = None) -> Dict[str, Any]:
    """Remove empty root-level junk folders and re-home shallow-path items
    (already-tracked Beets items missing their artist-folder wrapper) to the
    path the current template says they belong at, via the same per-item
    `beet write` + `beet move` used by /api/items/<iid>/retag. Folders with
    untracked audio are left alone and queued to Import Review instead of
    being touched, matching this app's "queue uncertain matches, don't
    guess" rule for anything under /data/media/music."""
    scan = _root_folder_repair_scan()
    summary = {
        "empty_folders_removed": 0,
        "items_moved": 0,
        "items_failed": 0,
        "orphaned_queued": 0,
        "errors": 0,
    }

    for folder_str in scan["empty_folders"]:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        folder = Path(folder_str)
        removed = _album_cleanup_remove_empty_tree(folder, log)
        if removed:
            summary["empty_folders_removed"] += 1

    shallow_folders = scan["shallow_folders"]
    total_items = sum(f["item_count"] for f in shallow_folders)
    done = 0

    for entry in shallow_folders:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        for iid in entry["item_ids"]:
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("cancelled")
            done += 1
            log.append(f"[{done}/{total_items}] Re-homing item {iid} from {entry['name']}")
            if progress:
                progress({
                    "category": "Cleanup",
                    "current_task": "Re-homing shallow root-level items",
                    "current_item": entry["name"],
                    "scanned_count": done,
                    "total_count": total_items,
                })
            try:
                item = lib.get_item(iid)
                has_mb = bool(item) and bool(
                    getattr(item, "mb_albumid", "") or getattr(item, "mb_trackid", ""))
            except Exception:
                has_mb = False
            aid = getattr(item, "album_id", None) if item else None
            if aid:
                # Wave 26 correction (section 18 of the review brief): every
                # required-or-informative child call's result is now
                # actually inspected. Relocation is the operation's real
                # purpose (see docstring) and remains fatal-on-failure,
                # unchanged. mbsync/tag-rewrite are best-effort refreshes
                # that must not block a successful relocation -- but a
                # silently-ignored failure there is exactly the "call(),
                # ignore response, continue" pattern the brief prohibits,
                # so both are now logged and counted, never discarded.
                if has_mb:
                    mbid = getattr(item, "mb_albumid", "")
                    plan_res = composite_workflows.plan_album_mb_track_repair({"album_id": int(aid), "mb_albumid": mbid})
                    if not plan_res.get("ok"):
                        summary["errors"] += 1
                        log.append(f"  WARN: mbsync plan failed for album_id {aid}: {plan_res.get('error')}")
                    else:
                        track_res = composite_workflows.apply_album_mb_track_repair(plan_res.get("operation_id"), write_tags=True)
                        if not track_res.get("ok"):
                            summary["errors"] += 1
                            log.append(f"  WARN: mbsync apply failed for album_id {aid}: {track_res.get('error')}")
                meta_res = composite_workflows.update_album_metadata(int(aid), {}, force_write_tags=True)
                if not meta_res.get("ok"):
                    summary["errors"] += 1
                    log.append(f"  WARN: tag rewrite failed for album_id {aid}: {meta_res.get('error')}")
                rel_res = composite_workflows.relocate_album(int(aid), mode="move")
                if not rel_res.get("ok"):
                    summary["items_failed"] += 1
                    summary["errors"] += 1
                    log.append(f"  ERROR: relocate_album failed for album_id {aid}: {rel_res.get('error')}")
                    continue
                summary["items_moved"] += 1

        # The move above should have emptied this folder; clean it up if so.
        # Wave 26 correction (sections 16-17): this used to check emptiness
        # via a LOCAL folder.iterdir() call and then delete via the generic
        # composite_workflows.delete_file() passthrough -- both the precondition
        # check and the mutation itself belong on the engine side, which
        # actually owns this mount; the Web Manager has no reliable local
        # view of it in the two-service topology. Reuses
        # _album_cleanup_remove_empty_tree(), the same real
        # folder_cleanup_v1 Plan/Apply composition already used a few lines
        # above for the "empty_folders" scan category -- the engine itself
        # verifies containment, symlink-safety, directory type, actual
        # emptiness, and DB-reference-freedom immediately before removing
        # anything, rather than trusting a stale local stat.
        folder = Path(entry["folder"])
        if _album_cleanup_remove_empty_tree(folder, log):
            summary["empty_folders_removed"] += 1

    for entry in scan["orphaned_folders"]:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        queued = _queue_folder_for_manual_review(
            entry["folder"], None,
            "Root-level folder with untracked audio files, missing its artist-folder level",
            log=log,
        )
        if queued:
            summary["orphaned_queued"] += 1

    if summary["items_moved"] or summary["empty_folders_removed"]:
        _invalidate_lib_cache()

    report = {
        "ok": True,
        "root": scan["root"],
        "summary": summary,
        "final_summary": summary,
        "scan_summary": scan["summary"],
    }
    if progress:
        progress({
            "category": "Cleanup",
            "current_task": "Root folder repair complete",
            "current_item": None,
            "scanned_count": total_items,
            "total_count": total_items,
            "final_summary": summary,
        })
    return report


def _album_cleanup_duplicate_file_choice(candidate: Path, existing: Path,
                                         candidate_info: Optional[Dict[str, Any]] = None,
                                         existing_info: Optional[Dict[str, Any]] = None) -> str:
    candidate_quality = _album_cleanup_quality_tuple(candidate, candidate_info)
    existing_quality = _album_cleanup_quality_tuple(existing, existing_info)
    if candidate_quality > existing_quality:
        return "candidate"
    return "existing"


def _root_folder_repair_save_report(report: Dict[str, Any], log: Optional[List[str]] = None) -> None:
    payload = dict(report)
    payload["updated_at"] = time.time()
    try:
        atomic_write_json(ROOT_FOLDER_REPAIR_LAST_FILE, payload, ensure_ascii=False, indent=2, sort_keys=True, default=str)
    except Exception as exc:
        if log is not None:
            log.append(f"[root-folder-repair] WARN: could not save report: {exc}")


def _merge_artist_dir_contents(src: Path, dst: Path, *, dry_run: bool,
                               log: List[str], moves: List[tuple],
                               verbose_files: bool = True,
                               stats: Optional[Dict[str, int]] = None):
    """Scan and compute artist directory merge moves without local direct filesystem mutations.

    All real mutations are delegated to the Beets engine via
    composite_workflows.plan_artist_folder_reconcile and apply_artist_folder_reconcile (SEC-002 Wave 21).
    """
    stats = stats if stats is not None else {}
    for key in ("files_moved", "duplicate_files_removed", "artwork_collisions_resolved", "filename_conflicts_preserved", "folders_removed"):
        stats.setdefault(key, 0)

    def _v(message: str) -> None:
        if verbose_files:
            log.append(message)

    if not src.exists() or not src.is_dir():
        return

    for child in sorted(src.iterdir(), key=lambda p: (not p.is_dir(), p.name.casefold())):
        target = dst / child.name
        if child.is_dir():
            _merge_artist_dir_contents(child, target, dry_run=dry_run,
                                       log=log, moves=moves,
                                       verbose_files=verbose_files,
                                       stats=stats)
            _v(f"  {'Would remove' if dry_run else 'Remove'} empty folder: {child}")
            stats["folders_removed"] += 1
            continue

        if not child.is_file():
            continue

        final = target
        if target.exists():
            source_info = _album_cleanup_file_info(child)
            target_info = _album_cleanup_file_info(target)
            if _album_cleanup_verified_same_file(source_info, target_info):
                _v(f"  {'Would remove' if dry_run else 'Remove'} duplicate file already present at target: {child}")
                stats["duplicate_files_removed"] += 1
                continue

            if child.suffix.lower() in _ART_EXTS and target.suffix.lower() in _ART_EXTS:
                stats["artwork_collisions_resolved"] += 1
                choice = _album_cleanup_duplicate_file_choice(child, target, source_info, target_info)
                if choice == "candidate":
                    _v(f"  {'Would replace' if dry_run else 'Replace'} lower-quality artwork: {target.name}")
                    moves.append((child, target))
                else:
                    _v(f"  {'Would remove' if dry_run else 'Remove'} lower-quality duplicate artwork: {child}")
                continue

            final = _unique_dest(target)
            stats["filename_conflicts_preserved"] += 1
            _v(f"  Collision: {target.name} exists; preserving different file as {final.name}")

        moves.append((child, final))
        _v(f"  {'Would move' if dry_run else 'Move'}: {child} -> {final}")
        stats["files_moved"] += 1


def _artist_folder_repair_root(raw: Any) -> Tuple[Optional[Path], Optional[str]]:
    """Resolve and validate the artist-folder-repair `root` request value.

    The UI labels this field "Library root" and defaults it to MUSIC_ROOT;
    there is no supported concept of scanning an individual artist or album
    folder as a repair root. Accepting an arbitrary descendant would let
    _scan_artist_folder_groups() misinterpret album folders as "duplicate
    artist folders" and destructively merge two different albums together
    (and rewrite the Beets DB's albumartist column with the album folder's
    name). `root` must therefore resolve to exactly the configured music
    library root -- never a descendant, and never anything else. A failure
    to resolve the trusted root itself fails closed rather than silently
    falling back to an unresolved comparison basis.
    """
    text = _s(raw).strip()
    if not text:
        return None, "root is required"
    error = _import_review_path_text_error(text, allow_relative=False)
    if error:
        return None, error
    candidate = Path(text)
    try:
        music_root = MUSIC_ROOT.resolve(strict=False)
    except Exception:
        return None, "Music library root is not available"
    if candidate != music_root:
        return None, "root must be the configured music library"
    # ARCH-020: no local existence/is_dir() check here -- Web Manager has no
    # local media mount in the supported two-service deployment. Whether the
    # root actually exists is an engine-side fact; the engine's own
    # candidate-discovery and Plan endpoints fail closed with a clear error
    # when it does not, and callers already surface that error to the user.
    try:
        resolved = candidate.resolve(strict=False)
    except Exception:
        return None, "Invalid root path"
    if resolved != music_root:
        return None, "root must be the configured music library"
    return resolved, None


def _apply_artist_folder_groups(root: str, keys: Optional[List[str]],
                                dry_run: bool, log: List[str],
                                use_musicbrainz: bool = True) -> Dict[str, Any]:
    def refused(error: Any) -> Dict[str, Any]:
        """Nothing moved, so every count is zero; ok=False fails the merge job."""
        return {"ok": False, "error": _s(error), "groups": 0, "folders": 0, "files": 0,
                "db_paths": 0, "db_artists": 0, "db_tags": 0}

    root_path, root_error = _artist_folder_repair_root(root)
    if root_path is None:
        log.append(f"Refusing to operate: {root_error}")
        return refused(root_error)
    wanted = set(keys or [])
    groups = _scan_artist_folder_groups(
        str(root_path),
        use_musicbrainz=use_musicbrainz,
        only_keys=wanted if wanted else None,
    )
    if wanted:
        groups = [g for g in groups if g["key"] in wanted]

    summary = {"groups": len(groups), "folders": 0, "files": 0, "db_paths": 0, "db_artists": 0, "db_tags": 0}
    if not groups:
        log.append("No duplicate artist folders found.")
        return summary

    all_moves: List[tuple] = []
    reconcile_candidates: List[Dict[str, Any]] = []
    for group in groups:
        canonical = Path(group["canonical"]["path"])
        canonical_name = group["canonical"]["name"]
        mb_artistid = _s((group.get("musicbrainz") or {}).get("id", "")).strip()
        if not _path_under(canonical, root_path):
            log.append(f"Skipping unsafe canonical path: {canonical}")
            continue
        log.append(f"\nArtist: {canonical_name}")
        if mb_artistid:
            log.append(f"  MusicBrainz canonical: {canonical_name} [{mb_artistid}]")
        for source in group["sources"]:
            src = Path(source["path"])
            if not _path_under(src, root_path) or src.parent != root_path:
                log.append(f"  Skipping unsafe source path: {src}")
                continue
            # NOTE (ARCH-020 investigation): group["musicbrainz"]["id"] here
            # comes from a MusicBrainz TEXT SEARCH on the folder NAME
            # (_mb_canonical_for_artist_entries -> _mb_artist_search_one),
            # not from per-album Beets DB mb_albumartistid evidence like the
            # engine's own CASE A/C/D identity authority uses -- two
            # different real artists with similar names can produce a
            # matching mb_artistid here. This fingerprint check is therefore
            # NOT redundant with the engine's DB-derived identity re-check
            # and must run unconditionally, regardless of whether mb_artistid
            # is set -- do not bypass it (see
            # ArtistFolderMergeIdentityTests.test_group_with_musicbrainz_artist_id_still_requires_fingerprint_confirmation).
            fp_result = _artist_folder_fingerprint_confirms(src, canonical_name)
            if fp_result is not True:
                reason = (
                    "AcoustID fingerprint of sampled tracks resolved to a different artist"
                    if fp_result is False
                    else "no AcoustID fingerprint evidence was available to confirm this match"
                )
                log.append(
                    f"  Skipping {src.name!r}: folder name matches {canonical.name!r} but {reason}"
                )
                continue
            # Unsupported: keep the folder-level preview, but no per-file
            # "Would move/remove" lines for moves the planner refuses.
            supported = composite_workflows.ARTIST_FOLDER_CHANGES_SUPPORTED
            log.append(f"  {'Merge folder:' if supported else 'Not applied: merge folder'} {src.name} -> {canonical.name}")
            _merge_artist_dir_contents(src, canonical, dry_run=dry_run, log=log, moves=all_moves,
                                       verbose_files=supported)
            summary["folders"] += 1
            reconcile_candidates.append({
                "source_path": str(src),
                "target_path": str(canonical),
                # Evidence only, not authority -- the engine independently
                # re-derives each folder's established Artist ID(s) from
                # Beets DB state before treating any merge as eligible (SEC-002
                # Wave 21 final review, findings #4-#6). fingerprint_confirmed
                # is safe to assert here because this loop iteration only
                # reaches this point when fp_result was already checked True
                # a few lines above.
                "source_mbid": mb_artistid,
                "target_mbid": mb_artistid,
                "fingerprint_confirmed": True,
            })

    summary["files"] = len(all_moves)
    if dry_run:
        log.append(f"\nDry run: {summary['groups']} artist group(s), "
                   f"{summary['folders']} folder(s), {summary['files']} file move(s).")
        if not composite_workflows.ARTIST_FOLDER_CHANGES_SUPPORTED:
            log.append(composite_workflows.ARTIST_FOLDER_CHANGES_UNSUPPORTED_REASON)
        return summary

    if not reconcile_candidates:
        log.append("No duplicate artist folders passed validation.")
        return summary

    # Apply phase: delegate all real mutations to Beets Engine transaction boundary
    op_payload = {
        "root": str(root_path),
        "mode": "scan_merge",
        "selected_keys": list(wanted) if wanted else [],
        "candidates": reconcile_candidates,
    }
    # SEC-002 Wave 21 final review: the previous implementation fell back to
    # importing and directly executing backend.transaction_engine's Plan/
    # Apply functions IN-PROCESS inside the Web Manager whenever the
    # composite_workflows IPC call raised any exception -- meaning the Web Manager
    # silently became the mutation authority (bypassing every engine-side
    # TOCTOU/root/symlink/identity check) any time the engine was
    # unreachable, authentication failed, DNS failed, or the response
    # failed to parse. That is exactly the architecture violation SEC-002/
    # ARCH-003 exists to close. There is no local fallback: if the engine
    # cannot be reached, this fails closed and reports a stable error --
    # nothing is mutated locally, ever.
    try:
        plan_res = composite_workflows.plan_artist_folder_reconcile(op_payload)
    except (BeetsUnavailableError, BeetsError) as ex:
        log.append("Engine unavailable; artist folder merge was not performed.")
        _app_logger.error("Artist folder merge: engine unavailable: %s", ex)
        return refused("Engine unavailable; artist folder merge was not performed.")
    except Exception as ex:
        log.append("Engine communication failed; artist folder merge was not performed.")
        _app_logger.error("Artist folder merge: unexpected engine communication failure: %s", ex)
        return refused("Engine communication failed; artist folder merge was not performed.")

    if not plan_res.get("ok"):
        log.append(f"Refusing to operate: {plan_res.get('error')}")
        return refused(plan_res.get("error"))

    op_id = plan_res["operation_id"]
    apply_res = _apply_artist_folder_reconcile_resilient(op_id, log, log_prefix="Artist folder merge")

    if not apply_res.get("ok"):
        log.append(f"Engine artist folder merge failed: {apply_res.get('error')}")
        return refused(apply_res.get("error"))

    _invalidate_lib_cache()
    log.append(f"  [merge] Delegated artist folder merge to engine (op_id={op_id})")
    summary["files"] = apply_res.get("moved_files", 0)
    summary["folders"] = summary.get("groups", 0)

    log.append(f"\nDone: merged {summary['groups']} artist group(s), moved {summary['files']} file(s).")
    return summary


_STAMP_UUID_IN_NAME_CAPTURE_RE = re.compile(
    r'\s*(?:\{|\()([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\}|\))\s*$',
    re.IGNORECASE,
)


def _artist_folder_mbid_from_name(name: str) -> str:
    match = _STAMP_UUID_IN_NAME_CAPTURE_RE.search(_s(name))
    return match.group(1).lower() if match else ""


def _artist_folder_canonical_name(artist_name: str, mb_artistid: str = "") -> str:
    """Return the configured artist-folder form used by imports."""
    base = _safe_artist_folder_name(artist_name)
    mbid = _s(mb_artistid).strip().lower()
    if _MB_UUID_RE.match(mbid):
        return f"{base} ({mbid})"
    return base


def _stamp_artist_folder_scan(root: Path) -> Dict[str, Any]:
    """Scan artist folders under root for MB ID stamping eligibility.

    A folder is eligible when >=75% of its Beets albums share a single
    mb_albumartistid UUID and the folder is not already canonical.
    Already-stamped same-UUID duplicates are also candidates, but only when
    the Beets albums in each folder carry that UUID; a UUID in a folder name
    alone is not evidence.
    Returns both eligible candidates and skipped folders with blockers.
    """
    candidates = []
    skipped = []
    try:
        # ARCH-020: folder listing is an engine-side fact -- Web Manager has
        # no local media mount in the supported two-service deployment and
        # must never walk MUSIC_ROOT itself. The engine's raw path strings
        # are turned back into Path objects purely for string manipulation
        # (.name/.parent/.resolve(strict=False)) below; none of that requires
        # the path to actually exist locally.
        folders = sorted(
            (Path(_s(entry.get("path")) or str(root / _s(entry.get("name"))))
             for entry in composite_workflows.get_artist_folder_inventory(str(root))
             if _s(entry.get("name")) and not _s(entry.get("name")).startswith(".")),
            key=lambda p: p.name.casefold(),
        )
    except (BeetsUnavailableError, BeetsAuthError, BeetsBadRequestError, BeetsNotFoundError, BeetsError) as ex:
        # Independent review finding: an engine inventory failure (timeout,
        # auth, 4xx/5xx) must never be indistinguishable from a genuine
        # successful scan that found zero eligible folders -- callers used
        # to see the same empty {"candidates": [], "skipped": []} shape for
        # both and would report "No artist folders need MB ID stamping" /
        # mark the phase complete even though the engine was never actually
        # reached. ok=False plus the structured error fields let every
        # caller fail closed instead.
        #
        # Independent review follow-up (CodeQL: information exposure
        # through an exception): str(ex) can carry internal URLs, paths, or
        # transport details, and this "error" field flows into HTTP JSON
        # responses and job-visible logs. Log the real exception
        # server-side only; return a sanitized message plus the structured
        # error_code/status_code fields (which are agent-controlled,
        # stable, and safe to expose).
        _app_logger.error("Artist folder inventory scan failed: %s", ex, exc_info=True)
        return {
            "ok": False, "candidates": [], "skipped": [],
            "error": _safe_inventory_error_message(ex),
            "error_code": getattr(ex, "error_code", "") or "",
            "status_code": getattr(ex, "status_code", 0) or 0,
        }
    except Exception as ex:
        _app_logger.error("Artist folder inventory scan failed with an unexpected error: %s", ex, exc_info=True)
        return {"ok": False, "candidates": [], "skipped": [], "error": _safe_inventory_error_message(ex), "error_code": "", "status_code": 0}
    existing_names = {f.name for f in folders}

    folder_id_album_sets, folder_album_totals, scan_error = _stamp_artist_folder_album_mbid_counts(root, folders)
    if scan_error:
        return {
            "ok": False,
            "error": scan_error,
            "error_code": "",
            "status_code": 0,
            "candidates": [],
            "skipped": [
                {
                    "path": str(folder),
                    "name": folder.name,
                    "reason": f"scan error: {scan_error}",
                }
                for folder in folders
            ],
        }

    for folder in folders:
        folder_info = {
            "path": str(folder),
            "name": folder.name,
        }
        folder_key = str(folder)
        album_total = int(folder_album_totals.get(folder_key) or 0)
        if not album_total:
            skipped.append({
                **folder_info,
                "reason": "no albums with MB artist IDs were found under this folder",
            })
            continue
        id_counts = {
            aid: len(album_ids)
            for aid, album_ids in (folder_id_album_sets.get(folder_key) or {}).items()
        }
        if not id_counts:
            skipped.append({
                **folder_info,
                "reason": "albums were found, but none had a valid MB artist UUID",
            })
            continue
        best_id, best_count = max(id_counts.items(), key=lambda kv: kv[1])
        match_ratio = best_count / album_total if album_total else 0.0
        if album_total < 1 or match_ratio < 0.75:
            skipped.append({
                **folder_info,
                "reason": f"best MB artist UUID only matched {best_count}/{album_total} album(s) ({round(match_ratio * 100):.0f}%)",
                "match_ratio": round(match_ratio, 3),
                "album_count": album_total,
                "mb_albumartistid": best_id,
            })
            continue
        canonical_lookup = _mb_artist_lookup_by_id(best_id)
        canonical_name = _safe_artist_folder_name(
            canonical_lookup.get("name") or _artist_folder_name_without_mbid(folder.name)
        )
        new_name = _artist_folder_canonical_name(canonical_name, best_id)
        new_path = folder.parent / new_name
        if folder.resolve(strict=False) == new_path.resolve(strict=False):
            skipped.append({
                **folder_info,
                "reason": "already stamped with the canonical MB artist folder name",
                "mb_albumartistid": best_id,
            })
            continue
        candidates.append({
            **folder_info,
            "new_name": new_name,
            "new_path": str(new_path),
            "mb_albumartistid": best_id,
            "canonical_artist": canonical_name,
            "target_exists": new_path.name in existing_names,
            "album_count": album_total,
            "match_ratio": round(match_ratio, 3),
        })

    candidate_paths = {
        str(Path(c["path"]).resolve(strict=False))
        for c in candidates
    }
    stamped_folders_by_mbid: Dict[str, List[Path]] = {}
    for folder in folders:
        stamped_mbid = _artist_folder_mbid_from_name(folder.name)
        if stamped_mbid:
            stamped_folders_by_mbid.setdefault(stamped_mbid, []).append(folder)

    def _beets_corroborates(folder: Path, mbid: str) -> bool:
        # A UUID in a folder name is only a claim. The folder's Beets albums
        # must carry it (same 75% bar as above) before it counts as evidence.
        total = int(folder_album_totals.get(str(folder)) or 0)
        with_id = len((folder_id_album_sets.get(str(folder)) or {}).get(mbid) or ())
        return bool(total) and with_id / total >= 0.75

    for stamped_mbid, same_id_folders in stamped_folders_by_mbid.items():
        # Uncorroborated folders keep the skip reason the loop above gave them.
        same_id_folders = [f for f in same_id_folders if _beets_corroborates(f, stamped_mbid)]
        if len(same_id_folders) < 2:
            continue
        canonical_lookup = _mb_artist_lookup_by_id(stamped_mbid)
        fallback_name = _artist_folder_name_without_mbid(
            sorted(same_id_folders, key=lambda p: p.name.casefold())[0].name
        )
        canonical_name = _safe_artist_folder_name(canonical_lookup.get("name") or fallback_name)
        new_name = _artist_folder_canonical_name(canonical_name, stamped_mbid)
        new_path = root / new_name
        new_resolved = new_path.resolve(strict=False)
        for folder in same_id_folders:
            folder_resolved = folder.resolve(strict=False)
            if folder_resolved == new_resolved:
                continue
            folder_key = str(folder_resolved)
            if folder_key in candidate_paths:
                continue
            album_total = int(folder_album_totals.get(str(folder)) or 0)
            candidates.append({
                "path": str(folder),
                "name": folder.name,
                "new_name": new_name,
                "new_path": str(new_path),
                "mb_albumartistid": stamped_mbid,
                "canonical_artist": canonical_name,
                "target_exists": new_path.name in existing_names,
                "album_count": album_total,
                "match_ratio": 1.0,
                "same_mbid_duplicate": True,
            })
            candidate_paths.add(folder_key)

    stamped_targets_by_key: Dict[str, List[Path]] = {}
    for folder in folders:
        stamped_mbid = _artist_folder_mbid_from_name(folder.name)
        if not stamped_mbid:
            continue
        merge_key = _artist_folder_merge_key(folder.name)
        if merge_key:
            stamped_targets_by_key.setdefault(merge_key, []).append(folder)

    for folder in folders:
        if _artist_folder_mbid_from_name(folder.name):
            continue
        folder_key = str(folder.resolve(strict=False))
        if folder_key in candidate_paths:
            continue
        merge_key = _artist_folder_merge_key(folder.name)
        if not merge_key:
            continue
        target_folders = stamped_targets_by_key.get(merge_key) or []
        target_mbids = {
            _artist_folder_mbid_from_name(target.name)
            for target in target_folders
            if _artist_folder_mbid_from_name(target.name)
        }
        if len(target_mbids) != 1:
            continue
        target = sorted(target_folders, key=lambda p: p.name.casefold())[0]
        target_mbid = next(iter(target_mbids))
        if folder.resolve(strict=False) == target.resolve(strict=False):
            continue

        # This merge is keyed on case-folded folder-name equality alone — no
        # per-album MB artist UUID evidence like the block above. Two
        # different artists that happen to share a folder name would
        # otherwise be silently commingled under one wrong MBID. Sample a
        # few audio files and AcoustID-verify before trusting the name match.
        # Only an explicit True confirmation authorizes it -- an absent or
        # unavailable fingerprint result (None) is not evidence of a safe
        # match and must not be treated as though it were confirmed.
        canonical_artist = _artist_folder_name_without_mbid(target.name)
        fp_result = _artist_folder_fingerprint_confirms(folder, canonical_artist)
        if fp_result is not True:
            reason = (
                f"folder name matches {target.name!r} but AcoustID fingerprint of sampled "
                f"tracks resolved to a different artist — not merging to avoid commingling "
                f"two different artists"
                if fp_result is False
                else (
                    f"folder name matches {target.name!r} but no AcoustID fingerprint evidence "
                    f"was available to confirm this match"
                )
            )
            skipped.append({
                "path": str(folder),
                "name": folder.name,
                "reason": reason,
                "mb_albumartistid": target_mbid,
                "canonical_artist": canonical_artist,
            })
            # Deliberately not added to candidate_paths: this folder was
            # skipped, not promoted to a candidate. candidate_paths is used
            # below to drop *stale* skip entries superseded by a real
            # candidacy elsewhere -- adding a skip-only path here would
            # cause the end-of-function filter to erroneously discard this
            # exact skip reason, silently hiding why the merge was blocked.
            continue

        album_total = int(folder_album_totals.get(str(folder)) or 0)
        candidates.append({
            "path": str(folder),
            "name": folder.name,
            "new_name": target.name,
            "new_path": str(target),
            "mb_albumartistid": target_mbid,
            "canonical_artist": canonical_artist,
            "target_exists": True,
            "album_count": album_total,
            "match_ratio": 1.0,
            "plain_stamped_duplicate": True,
            "fingerprint_verified": fp_result is True,
        })
        candidate_paths.add(folder_key)

    if candidate_paths:
        skipped = [
            entry for entry in skipped
            if str(Path(entry["path"]).resolve(strict=False)) not in candidate_paths
        ]
    return {"ok": True, "candidates": candidates, "skipped": skipped}


def _append_stamp_candidate_log(log: List[str], candidates: List[Dict[str, Any]], limit: int = 20) -> None:
    supported = composite_workflows.ARTIST_FOLDER_CHANGES_SUPPORTED
    if candidates and not supported:
        log.append(composite_workflows.ARTIST_FOLDER_CHANGES_UNSUPPORTED_REASON)
    for c in candidates[:limit]:
        action = "merge into" if c.get("target_exists") else "rename to"
        prefix = "Would" if supported else "Not applied:"
        detail = (
            "same MBID duplicate"
            if c.get("same_mbid_duplicate")
            else "plain folder matches stamped artist folder"
            if c.get("plain_stamped_duplicate")
            else f"{c['album_count']} album(s), {c['match_ratio']*100:.0f}% match"
        )
        log.append(f"  {prefix} {action} {c['name']!r} → {c['new_name']!r}  ({detail})")
    if len(candidates) > limit:
        log.append(f"  … and {len(candidates) - limit} more candidate folder(s)")


def _append_stamp_skipped_log(
    log: List[str],
    skipped: List[Dict[str, Any]],
    *,
    include_examples: bool = True,
    limit: int = 20,
) -> None:
    if not skipped:
        return
    reason_counts = Counter(s["reason"] for s in skipped)
    log.append("  Skipped folders:")
    for reason, count in reason_counts.most_common():
        log.append(f"    {count} folder(s): {reason}")
    if not include_examples:
        return
    for entry in skipped[:limit]:
        log.append(f"    {entry['name']!r}: {entry['reason']}")
    if len(skipped) > limit:
        log.append(f"    … and {len(skipped) - limit} more")


def item_dict(item) -> Dict[str, Any]:
    return {
        "id":          item.id,
        "title":       item.title,
        "artist":      item.artist,
        "album":       item.album,
        "albumartist": item.albumartist,
        "track":       item.track,
        "disc":        item.disc,
        "year":        item.year,
        "genre":       _s(getattr(item, "genre", "")),
        "path":        _s(item.path),
        "added":       getattr(item, "added", 0),
    }


def item_dict_full(item) -> Dict[str, Any]:
    d = item_dict(item)
    for field, _ in EDITABLE_FIELDS:
        if field not in d:
            d[field] = _s(getattr(item, field, "") or "")
    d["length"]  = round(float(getattr(item, "length",  0) or 0), 1)
    d["bitrate"] = getattr(item, "bitrate", 0)
    d["format"]  = _s(getattr(item, "format", ""))
    return d


def album_dict(album) -> Dict[str, Any]:
    return {
        "id":          getattr(album, "id", None) if not isinstance(album, dict) else album.get("id"),
        "album":       _s(getattr(album, "album", "") if not isinstance(album, dict) else album.get("album", "")),
        "albumartist": _s(getattr(album, "albumartist", "") if not isinstance(album, dict) else album.get("albumartist", "")),
        "year":        getattr(album, "year", 0) if not isinstance(album, dict) else album.get("year", 0),
        "genre":       _s(getattr(album, "genre", "") if not isinstance(album, dict) else album.get("genre", "")),
        "mb_albumid":  _s(getattr(album, "mb_albumid", "") if not isinstance(album, dict) else album.get("mb_albumid", "")),
        "mb_releasegroupid": _s(getattr(album, "mb_releasegroupid", "") if not isinstance(album, dict) else album.get("mb_releasegroupid", "")),
        "path":        _get_album_item_dir(album),
    }


# Service behind POST /api/fetch-missing-art (ARCH-001): request-free,
# returns (json_body, http_status); the route and in-process callers share it.
def start_fetch_missing_art(payload_in: Dict[str, Any]) -> Tuple[Any, int]:
    """Background job: find albums missing usable local art and repair them."""
    def _do(log, cancel_event=None):
        started_at = time.time()
        report = _art_repair_build_report()
        items = list(report.get("items") or [])
        skipped = max(0, int(report.get("total_albums") or 0) - len(items))
        unresolved_items = [item for item in items if item.get("issue") == "unresolved"]
        actionable = [item for item in items if item.get("actionable")]
        log.append(f"Checking {report.get('total_albums', 0)} albums for missing art...")
        log.append(
            f"Found {len(items)} album(s) needing art repair; "
            f"{len(actionable)} actionable, {len(unresolved_items)} unresolved, {skipped} already have art."
        )

        saved_items: List[Dict[str, Any]] = []
        failed_items: List[Dict[str, Any]] = []

        for idx, info in enumerate(actionable, start=1):
            if cancel_event and cancel_event.is_set():
                log.append("[cancelled]")
                break
            aid = int(info["album_id"])
            artist_name = info["albumartist"]
            album_name = info["album"]
            log.append(f"[{idx}/{len(actionable)}] Fetching: {artist_name} - {album_name}")
            try:
                result = _repair_album_art(aid, log, cancel_event)
                if result.get("status") == "saved":
                    log.append(f"  saved by {result.get('source') or 'repair'}")
                    saved_items.append(result)
                else:
                    log.append(f"  failed: {result.get('error') or 'unknown error'}")
                    failed_items.append(result)
                time.sleep(0.42)
            except Exception as ex:
                log.append(f"  warning: {ex}")
                failed_items.append({**info, "status": "failed", "source": "", "error": str(ex)})
                continue

        _invalidate_lib_cache()
        refreshed = _art_repair_build_report()
        summary = {
            "ok": True,
            "started_at": started_at,
            "finished_at": time.time(),
            "missing": len(items),
            "saved": len(saved_items),
            "fetchart_saved": sum(1 for item in saved_items if item.get("source") == "fetchart"),
            "fallback_saved": sum(1 for item in saved_items if item.get("source") == "discogs"),
            "failed": len(failed_items),
            "skipped": skipped,
            "unresolved": len(unresolved_items),
            "saved_items": saved_items,
            "failed_items": failed_items,
            "unresolved_items": unresolved_items,
            "remaining_items": refreshed.get("items") or [],
            "counts": refreshed.get("counts") or {},
        }
        _art_repair_save_last(summary)
        log.append(
            f"Done - {len(items)} missing, {len(saved_items)} saved "
            f"({summary['fetchart_saved']} fetchart, {summary['fallback_saved']} fallback), "
            f"{len(failed_items)} failed, {len(unresolved_items)} unresolved, {skipped} already had art"
        )
        return summary
    job = jobs.start_python(
        _do,
        label="Fetch Missing Album Art",
        metadata={"type": "fetch-missing-art"},
    )
    return {"ok": True, "job_id": job.job_id}, 200


_STAMP_DB_PATH_COLUMNS = {
    ("items", "path"),
    ("albums", "artpath"),
}


# ── Library: missing MusicBrainz IDs (Review Queue split, audit F5/F6) ────────

MISSING_MB_KINDS = ("all", "album", "item")
MISSING_MB_SORTS = ("added_desc", "added_asc", "artist", "title")
MISSING_MB_MOVED_TO = "/api/library/missing-mb-ids"


def _missing_mb_album_row(r: Dict[str, Any]) -> Dict[str, Any]:
    folder = _album_folder_from_item_path(r.get("first_item_path"))
    album = _s(r.get("album"))
    albumartist = _s(r.get("albumartist"))
    # Has a Release ID but no Release Group (the canonical album identity).
    release_id = _s(r.get("mb_albumid")).strip().lower()
    return {
        "id": f"album:{r['id']}",
        "type": "library_no_mb",
        "target_kind": "album",
        "status": "Needs MB ID",
        "status_key": "needs_mb_id",
        "missing_id_type": "Release Group ID" if release_id else "Release ID",
        "missing_reason": "missing_release_group" if release_id else "missing_release_id",
        "current_mb_albumid": release_id,
        "title": album or "(unknown album)",
        "artist": albumartist,
        "album": album,
        "albumartist": albumartist,
        "year": int(r.get("year") or 0),
        "album_id": int(r["id"]),
        "item_id": 0,
        "first_item_id": int(r.get("first_item_id") or 0),
        "tracks": int(r.get("tracks") or 0),
        "path": folder,
        "folder": str(Path(folder).parent) if folder else "",
        "folder_name": Path(folder).name if folder else "",
        "sort_ts": float(r.get("added") or 0),
    }


def _missing_mb_item_row(r: Dict[str, Any]) -> Dict[str, Any]:
    item_path = _s(r.get("path"))
    abs_path = item_path if item_path.startswith("/") else str(MUSIC_ROOT / item_path)
    title = _s(r.get("title"))
    artist = _s(r.get("artist"))
    albumartist = _s(r.get("albumartist"))
    album = _s(r.get("album"))
    year = int(r.get("year") or 0)
    track_number = int(r.get("track") or 0)
    duration_seconds = float(r.get("length") or 0)
    mb_trackid = _s(r.get("mb_trackid"))
    mb_albumid = _s(r.get("mb_albumid"))
    return {
        "id": f"item:{int(r['id'])}",
        "type": "library_no_mb",
        "target_kind": "item",
        "status": "Needs recording ID",
        "status_key": "needs_mb_id",
        "missing_id_type": "Recording ID",
        "title": title or Path(abs_path).stem or "(unknown title)",
        "artist": artist,
        "album": album,
        "albumartist": albumartist,
        "year": year,
        "track": track_number or "",
        "duration": _format_duration(duration_seconds),
        "duration_seconds": duration_seconds,
        "mb_trackid": mb_trackid,
        "mb_albumid": mb_albumid,
        "album_id": 0,
        "item_id": int(r["id"]),
        "first_item_id": int(r["id"]),
        "tracks": 1,
        "path": abs_path,
        "folder": str(Path(abs_path).parent),
        "folder_name": Path(abs_path).parent.name,
        "sort_ts": float(r.get("added") or 0),
        "evidence": {
            "missing_id_type": "Recording ID",
            "current": {
                "filename": Path(abs_path).name,
                "source_path": abs_path,
                "title": title,
                "artist": artist,
                "album": album,
                "albumartist": albumartist,
                "year": str(year) if year else "",
                "track": track_number or "",
                "disc": int(r.get("disc") or 0) or "",
                "duration_seconds": duration_seconds,
                "duration": _format_duration(duration_seconds),
                "mb_trackid": mb_trackid,
                "mb_albumid": mb_albumid,
            },
            "fingerprint": {"status": "not_checked", "acoustid_status": "not_checked"},
            "recording_candidates": [],
        },
    }


_MISSING_MB_SORT_KEYS = {
    "added_desc": lambda r: (-r["sort_ts"], r["id"]),
    "added_asc": lambda r: (r["sort_ts"], r["id"]),
    "artist": lambda r: (_s(r.get("artist")).casefold(), _s(r.get("title")).casefold(), r["id"]),
    "title": lambda r: (_s(r.get("title")).casefold(), _s(r.get("artist")).casefold(), r["id"]),
}


def _missing_mb_rows(search: str = "") -> List[Dict[str, Any]]:
    """Every Missing-IDs row under MUSIC_ROOT matching ``search``, unsorted.
    One full ``get_items`` + ``get_albums`` read; Beets errors propagate."""
    unmatched = composite_workflows.get_unmatched_review_items(limit=0, offset=0, include_singletons=True)

    claimed: set = set()
    for pending in _load_pending_reviews(prune_resolved=False):
        for aid in ((pending.get("suggestion") or {}).get("existing_album_ids") or []):
            try:
                claimed.add(int(aid))
            except (TypeError, ValueError):
                pass
    suggestions = _load_album_mb_suggestions() or {}

    rows: List[Dict[str, Any]] = []
    for r in unmatched.get("albums", []):
        if not _is_music_root_path(r.get("first_item_path") or ""):
            continue
        row = _missing_mb_album_row(r)
        row["in_import_review"] = row["album_id"] in claimed
        stored = suggestions.get(str(row["album_id"]))
        if stored:
            # Only a suggestion that passed the artist gate counts as usable; one
            # rejected by it, or cached before it existed, stays a low lead.
            validated = stored.get("identity_validated") is True
            mb_url = _s(stored.get("mb_url"))
            # Import Review prefills its ID box from these, so an unvalidated
            # entry's IDs would be one click from Apply; drop them.
            row.update({
                "mb_albumid": stored.get("mb_albumid", "") if validated else "",
                "mb_releasegroupid": stored.get("mb_releasegroupid", "") if validated else "",
                "mb_releasegroupurl": stored.get("mb_releasegroupurl", "") if validated else "",
                "confidence": stored.get("confidence", "") if validated else "low",
                "reason": stored.get("reason", ""),
                "mb_valid": bool(stored.get("mb_valid")) and validated,
                "identity_validated": validated,
                "candidate_identity_error": _s(stored.get("candidate_identity_error")),
                # A pre-allowlist cache entry could hold an AI-written URL; the UI renders it as a link.
                "mb_url": mb_url if validated and mb_url.startswith("https://musicbrainz.org/") else "",
                "top_candidates": stored.get("top_candidates") or [],
                "preflight": stored.get("preflight"),
            })
        rows.append(row)
    for r in unmatched.get("singletons", []):
        if not _is_music_root_path(_s(r.get("path"))):
            continue
        row = _missing_mb_item_row(r)
        row["in_import_review"] = False
        rows.append(row)

    needle = _s(search).strip().casefold()
    if needle:
        rows = [r for r in rows if needle in " ".join(
            _s(r.get(f)) for f in ("title", "artist", "album", "path")).casefold()]
    return rows


def library_missing_mb_payload(*, kind: str = "all", search: str = "", offset: int = 0,
                               limit: int = 100, sort: str = "added_desc") -> Dict[str, Any]:
    """Library albums (no Release ID) and singleton items (no Recording ID)
    under MUSIC_ROOT, as review rows. One full ``get_items`` + ``get_albums``
    read per call; no per-album Beets calls (F6). The whole list is built and
    sorted before the page is sliced, so ``total``/``counts`` are real (F5).

    ``counts`` are per kind after the search filter; ``total`` is the row
    count after search and kind. Beets errors propagate to the route.
    """
    rows = _missing_mb_rows(search)
    counts = Counter(r["target_kind"] for r in rows)
    counts_out = {"all": len(rows), "album": counts.get("album", 0), "item": counts.get("item", 0)}
    if kind != "all":
        rows = [r for r in rows if r["target_kind"] == kind]
    rows.sort(key=_MISSING_MB_SORT_KEYS[sort])
    page = rows[offset:offset + limit] if limit else []
    for row in page:
        _apply_review_origin(row, _review_origin_payload(row["path"], row, item=row,
                                                         evidence=row.get("evidence") or {}))
    return {"ok": True, "items": page, "total": len(rows), "offset": offset, "limit": limit,
            "counts": counts_out}


_MBID_STATUS_ITEM_FIELDS = ("album_id", "path", "mb_albumid", "mb_trackid", "title", "track", "disc")
_MBID_STATUS_ALBUM_FIELDS = ("mb_albumid", "albumartist", "album", "year")


def library_mbid_status_payload() -> Dict[str, Any]:
    """MusicBrainz coverage for albums/tracks already under the music root."""
    total_albums = missing_album_mb = total_tracks = missing_track_mb = 0
    item_release_gap_rows = 0
    albums_with_item_release_gaps = 0
    track_recording_gap_rows = 0
    albums_with_track_recording_gaps = 0
    inferred_album_mbid_rows = 0
    albums_with_template_tokens = 0
    template_token_rows = 0
    examples: List[Dict[str, Any]] = []
    release_gap_examples: List[Dict[str, Any]] = []
    track_gap_examples: List[Dict[str, Any]] = []
    template_token_examples: List[Dict[str, Any]] = []
    # One projected album read and one projected item read grouped by album
    # (both in Beets' default sort, so each album's items keep the order
    # album.items() gave), not one items query per album. An older plugin
    # answers both with the stock full read inside get_fields().
    items_by_album: Dict[Any, List[Any]] = {}
    for item in lib.items([], fields=_MBID_STATUS_ITEM_FIELDS):
        if item.album_id:
            items_by_album.setdefault(item.album_id, []).append(item)
    for album in lib.albums([], fields=_MBID_STATUS_ALBUM_FIELDS):
        items = items_by_album.get(album.id, [])
        music_items = [i for i in items if _is_music_root_path(getattr(i, "path", ""))]
        if not music_items:
            continue
        total_albums += 1
        total_tracks += len(music_items)
        album_mb = _s(getattr(album, "mb_albumid", "") or "").strip().lower()
        if not album_mb:
            missing_album_mb += 1
            item_release_ids = {
                _s(getattr(i, "mb_albumid", "") or "").strip().lower()
                for i in music_items
                if _s(getattr(i, "mb_albumid", "") or "").strip()
            }
            if len(item_release_ids) == 1:
                inferred_album_mbid_rows += 1
            if len(examples) < 12:
                examples.append({
                    "album_id": album.id,
                    "artist": _s(getattr(album, "albumartist", "") or ""),
                    "album": _s(getattr(album, "album", "") or ""),
                    "tracks": len(music_items),
                    "year": int(getattr(album, "year", 0) or 0),
                })
        album_release_gaps = 0
        album_track_gaps = 0
        album_template_tokens = 0
        for item in music_items:
            item_mb = _s(getattr(item, "mb_albumid", "") or "").strip().lower()
            if album_mb and (not item_mb or item_mb != album_mb):
                item_release_gap_rows += 1
                album_release_gaps += 1
                if len(release_gap_examples) < 8:
                    release_gap_examples.append({
                        "album_id": album.id,
                        "item_id": getattr(item, "id", 0),
                        "artist": _s(getattr(album, "albumartist", "") or ""),
                        "album": _s(getattr(album, "album", "") or ""),
                        "title": _s(getattr(item, "title", "") or ""),
                        "album_mb_albumid": album_mb,
                        "item_mb_albumid": item_mb,
                    })
            if not _s(getattr(item, "mb_trackid", "") or "").strip():
                missing_track_mb += 1
                track_recording_gap_rows += 1
                album_track_gaps += 1
                if len(track_gap_examples) < 8:
                    track_gap_examples.append({
                        "album_id": album.id,
                        "item_id": getattr(item, "id", 0),
                        "artist": _s(getattr(album, "albumartist", "") or ""),
                        "album": _s(getattr(album, "album", "") or ""),
                        "title": _s(getattr(item, "title", "") or ""),
                        "track": int(getattr(item, "track", 0) or 0),
                        "disc": int(getattr(item, "disc", 1) or 1),
                    })
            item_path = _s(getattr(item, "path", "") or "")
            if item_path and _UNRESOLVED_TEMPLATE_TOKEN_RE.search(item_path):
                template_token_rows += 1
                album_template_tokens += 1
                if len(template_token_examples) < 8:
                    template_token_examples.append({
                        "album_id": album.id,
                        "item_id": getattr(item, "id", 0),
                        "artist": _s(getattr(album, "albumartist", "") or ""),
                        "album": _s(getattr(album, "album", "") or ""),
                        "title": _s(getattr(item, "title", "") or ""),
                        "path": item_path,
                    })
        if album_release_gaps:
            albums_with_item_release_gaps += 1
        if album_track_gaps:
            albums_with_track_recording_gaps += 1
        if album_template_tokens:
            albums_with_template_tokens += 1
    return {
        "ok": True,
        "root": str(MUSIC_ROOT),
        "total_albums": total_albums,
        "missing_album_mb": missing_album_mb,
        "total_tracks": total_tracks,
        "missing_track_mb": missing_track_mb,
        "item_release_gap_rows": item_release_gap_rows,
        "albums_with_item_release_gaps": albums_with_item_release_gaps,
        "track_recording_gap_rows": track_recording_gap_rows,
        "albums_with_track_recording_gaps": albums_with_track_recording_gaps,
        "inferred_album_mbid_rows": inferred_album_mbid_rows,
        "template_token_rows": template_token_rows,
        "albums_with_template_tokens": albums_with_template_tokens,
        "examples": examples,
        "release_gap_examples": release_gap_examples,
        "track_gap_examples": track_gap_examples,
        "template_token_examples": template_token_examples,
    }


_DISC_FOLDER_RE = re.compile(r'^(?:cd|disc|disk)\s*0*\d+$', re.IGNORECASE)


def album_tracks_with_disk_files(album: Any, aid: int) -> List[Dict[str, Any]]:
    """The album's tracks plus audio files in its folder that are not its items
    (imported under another album, or not imported at all)."""
    items = sorted(album.items(), key=lambda i: (i.disc or 0, i.track or 0))
    resolver = PathRootResolver(str(MUSIC_ROOT))
    tracks = [_library_track_dict(i, resolver) for i in items]
    known_paths = {
        str(Path(t.get(key) or "").resolve(strict=False)).lower()
        for t in tracks
        for key in ("path", "found_path")
        if t.get(key)
    }
    all_path_items: Optional[Dict[str, Any]] = None

    def _library_paths() -> Dict[str, Any]:
        # Built only when the folder holds a file that is not one of this
        # album's tracks: reading and resolving every library path took about
        # 20 s on 19,200 items, on every album the user opened. Only path and
        # album_id are read; an other-album row reads its item in full below.
        # Each folder is resolved once; a file that is itself a symlink is
        # resolved on its own.
        nonlocal all_path_items
        if all_path_items is None:
            all_path_items = {}
            resolved_dirs: Dict[str, Path] = {}
            try:
                for other in lib.items([], fields=("path", "album_id")):
                    raw_path = _s(getattr(other, "path", "") or "")
                    if not raw_path:
                        continue
                    abs_path = Path(raw_path if Path(raw_path).is_absolute() else str(MUSIC_ROOT / raw_path))
                    if abs_path.is_symlink() or abs_path.name in ("", ".", ".."):
                        resolved = abs_path.resolve(strict=False)
                    else:
                        key = str(abs_path.parent)
                        if key not in resolved_dirs:
                            resolved_dirs[key] = abs_path.parent.resolve(strict=False)
                        resolved = resolved_dirs[key] / abs_path.name
                    all_path_items[str(resolved).lower()] = other
            except Exception:
                all_path_items = {}
        return all_path_items

    album_dir = _album_dir_for_art(album)
    if album_dir is None:
        # Beets stores the album outside MUSIC_ROOT; use the folder its files were found in (C7).
        found = next((Path(t["found_path"]) for t in tracks if t.get("found_path")), None)
        if found is not None:
            album_dir = found.parent
            if _DISC_FOLDER_RE.match(album_dir.name):
                album_dir = album_dir.parent
    if album_dir and album_dir.exists():
        disc_sub_re = re.compile(r'^(?:cd|disc|disk)\s*0*(\d+)$', re.IGNORECASE)
        disk_files: List[Path] = []
        try:
            disk_files.extend(
                sorted(
                    [p for p in album_dir.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXT],
                    key=lambda p: p.name.lower(),
                )
            )
            for sub in sorted([p for p in album_dir.iterdir() if p.is_dir()], key=lambda p: p.name.lower()):
                if not disc_sub_re.match(sub.name):
                    continue
                disk_files.extend(
                    sorted(
                        [p for p in sub.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXT],
                        key=lambda p: p.name.lower(),
                    )
                )
        except Exception:
            disk_files = []

        for fpath in disk_files:
            key = str(fpath.resolve(strict=False)).lower()
            if key in known_paths:
                continue
            other_item = _library_paths().get(key) or next(
                (_library_paths()[c.lower()] for c in resolver.stored_candidates(str(fpath))
                 if c.lower() in _library_paths()), None)
            if other_item:
                other_album_id = int(getattr(other_item, "album_id", 0) or 0)
                if other_album_id == aid:
                    continue
                if other_album_id:
                    row = _library_track_dict(lib.get_item(int(getattr(other_item, "id", 0) or 0)) or other_item)
                    row["status"] = "other_album"
                    row["other_album_id"] = other_album_id
                    row["imported"] = True
                    row["disk_only"] = False
                    row["missing"] = False
                    tracks.append(row)
                    continue
            disc = 1
            dm = disc_sub_re.match(fpath.parent.name)
            if dm:
                disc = int(dm.group(1))
            tracks.append({
                "id": 0,
                "album_id": aid,
                "path": str(fpath),
                "title": fpath.stem,
                "track": 0,
                "disc": disc,
                "tracktotal": 0,
                "ok": False,
                "missing": False,
                "imported": False,
                "disk_only": True,
                "status": "not_imported",
                "mb_trackid": "",
            })
    tracks.sort(key=lambda t: (
        int(t.get("disc") or 1),
        int(t.get("track") or 999),
        _s(t.get("title") or "").lower(),
    ))
    return tracks
