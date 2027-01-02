"""Acquisition: wanted tracks, download methods and album downloads (ARCH-001).
"""

from __future__ import annotations

import backend.provider_boundary as provider_boundary
from backend import config_layers
from backend.library_paths import is_file_present
import contextlib, copy, datetime, difflib, hashlib, json, math, os, re, socket, threading, time, uuid
import urllib.error
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
import backend.job_contract as job_contract
from backend.app_runtime import _app_logger, AUDIO_EXT, LIDARR_KEY, LIDARR_URL, LIDARR_WANTED_DEADLINE_SECONDS, MUSIC_ROOT, QBIT_CATEGORY, QBIT_FILTER, QBIT_IMPORT_CATEGORY, QBIT_IMPORT_TAG, QBIT_PASSWORD, QBIT_PATH_ALIASES, QBIT_REPAIR_ALLOWED_ROOTS, QBIT_URL, QBIT_USERNAME, TORRENT_SOURCE_ROOTS, _MB_UUID_RE, _s, _ur
from backend.ytdlp_service import _audio_files_in_dir, _direct_source_unavailable_reason, _download_method_label, _spotiflac_album_download, _spotiflac_missing_tracks_download, _ytdlp_album_download, _ytdlp_missing_tracks_download
from backend.ai_service import _ai_match_evidence_packet, _qbit_rel_name_unsafe, _validate_import_source_audio
from backend.import_service import _delete_staged_import_folder, _recovery_plex_sync_leg, _stage_selected_audio_files, _start_reimport_disk_job_internal, _wanted_tracks_not_in_album
from backend.library_service import _album_folder_for_album_id, _library_payload_for_response, _build_folder_evidence, _representative_tracktotal, _resolve_album_release_for_import, get_library_payload
from backend.pending_review_store import _load_pending_reviews, _queue_folder_for_manual_review
import backend.recovery_carrier as recovery_carrier
import backend.acquisition_batch as acquisition_batch
from backend.beets_adapter import beets_adapter
from backend.library_cache import library_cache
import backend.lidarr_service as lidarr_service
from backend.lidarr_service import LIDARR_WANTED_MAX_AGE, lidarr_wanted_status
import backend.recovery_service as recovery_service
from backend.playlist_service import _playlist_download_audio_allowed, _playlist_download_match, _playlist_filter_preview_downloads, _playlist_identity_log, _playlist_stamp_download_tags
from backend.app_runtime import _path_under, _redact_security_text, validated_downloads_root
from helpers_mb import _resolve_release_group_to_release
import backend.composite_workflows as composite_workflows
from backend.audio_preferences import AUDIO_INSPECTION_INCOMPLETE, AudioInspectionIncomplete
from backend.acoustid_service import _album_track_norm
from backend.matching.normalize import normalize_title
from backend.matching.recording import DURATION_MATCH_SECONDS, recording_version_markers
from backend.slskd import SLOT_DEFERRED_SUFFIX, direct_download_folder_name, mark_app_download_dir
from backend.slskd_service import SLSKD_NOT_CONFIGURED, SoulseekTrackNotShared, slskd_configured, _find_slskd_downloaded_files, _normalise_download_method, _normalise_wanted_tracks, _slskd_cancel_queued_downloads, _slskd_cleanup_failed_candidate_files, _slskd_fallback_methods, _slskd_file_wanted_match_score, _slskd_search_and_queue, _slskd_wait_downloads, _wanted_track_key, _wanted_track_label
from backend.matching_service import EXISTING_ALBUM_MERGE_FAILED, IMPORT_REFUSAL_REASONS, import_refusal_reason_code, _album_key, _album_mb_completeness, _artist_folder_name_without_mbid, _fetch_mb_release_tracklist, _folder_release_preflight, _invalidate_lib_cache, _normalize_album
from backend.app_runtime import jobs, WEB_MANAGER_DATA_DIR
from backend.job_service import ALBUM_DOWNLOAD_WAIT, CHILD_OUTCOME_UNKNOWN, ChildJobFailed, _call_job_fn, _wait_for_child_job
from job_engine import DuplicateJobError
from backend.serializers import _json_from_flask_response

# ── ARCH-001 extracted code ──


class ImportStillRunning(AudioInspectionIncomplete):
    """The parent stopped waiting while the child import job was still
    running. Same handling as an incomplete inspection (keep the staging
    folder, no peer cleanup, no fallback source), so it subclasses it."""

    reason_code = CHILD_OUTCOME_UNKNOWN


def _wanted_tracks_satisfied_by_names(names: List[Any],
                                     wanted_tracks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    wanted_tracks = _normalise_wanted_tracks(wanted_tracks)
    if not names or not wanted_tracks:
        return []
    best_by_key: Dict[tuple, Dict[str, Any]] = {}
    for raw in names:
        match = _slskd_file_wanted_match_score(_s(raw), wanted_tracks)
        if not match.get("ok"):
            continue
        track = match.get("track") or {}
        key = match.get("key") or _wanted_track_key(track)
        current = best_by_key.get(key)
        if current and float(current.get("score") or 0) >= float(match.get("score") or 0):
            continue
        best_by_key[key] = {
            "track": track,
            "score": float(match.get("score") or 0),
        }
    wanted_keys = {_wanted_track_key(t): t for t in wanted_tracks}
    return [
        wanted_keys[key]
        for key in wanted_keys
        if key in best_by_key
    ]


_DOWNLOAD_METHODS = {"slskd", "spotiflac", "ytdlp", "soundcloud"}


def _download_method_job_label(method: Any) -> str:
    method = _normalise_download_method(method)
    return {
        "slskd": "Soulseek",
        "ytdlp": "YouTube",
        "soundcloud": "SoundCloud",
        "spotiflac": "SpotiFLAC",
    }.get(method, method)


_DOWNLOAD_FOLDER_ERROR = "Artist and album must be usable folder names."
_DOWNLOAD_ESCAPE_ERROR = "The download folder would resolve outside the downloads root."


def _download_folder_segment(value: Any) -> str:
    """``value`` as one folder name (separators, reserved characters and "$"
    become "_"), or "" for "", "." and "..". Other dot names ("...") are real
    titles; _download_dest_under's realpath check still contains them.
    "$" goes because downloaders expand "$VAR" in paths (#269 F-2);
    "%" stays ("100% Pure") and is escaped where a template is built."""
    text = re.sub(r'[\\/:*?"<>|$]', '_', str(value)).strip()
    return "" if text in (".", "..") else text


def _download_dest_under(root: Path, *segments: str) -> Path:
    """root/segments, or ValueError unless it lands strictly inside root (#268 S-1)."""
    if not all(segments):
        raise ValueError(_DOWNLOAD_FOLDER_ERROR)
    dest = root.joinpath(*segments)
    if Path(os.path.realpath(str(root))) not in Path(os.path.realpath(str(dest))).parents:
        # e.g. an existing artist folder that is a symlink out of the root.
        raise ValueError(_DOWNLOAD_ESCAPE_ERROR)
    return dest


_RG_UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_RG_PATH_RE = re.compile(r"/release-group/(" + _RG_UUID_RE + r")", re.I)
_SLSKD_MAX_ATTEMPTS = 12


@dataclass
class _AlbumDownloadRequest:
    """A POST /api/download/album request, parsed. Shared by every run of its
    job; only ``job_id`` changes after the job starts."""
    artist: str
    album: str
    year: str
    track_count: int
    mb_albumid: str
    method: str
    auto_import: bool
    forced_albumartist: str
    try_source_fallback: bool
    source_fallback_methods: List[str]
    wanted_tracks: List[Dict[str, Any]]
    replace_existing_item_ids: List[int]
    replace_existing: bool
    existing_album_id: int
    # Set by _album_download_refusal.
    downloads_root: Optional[Path] = None
    safe_artist: str = ""
    safe_album: str = ""
    yr_sfx: str = ""
    dest_dir: str = ""
    # Set by _acq_bind_recovery_identity.
    is_recovery: bool = False
    requested_rgid: str = ""
    resume_carrier_id: str = ""
    recovery_carrier_id: str = ""
    recovery_identity_key: str = ""
    recovery_stage_prefix: Optional[str] = None
    # The release group the request names outright; its lock is taken at start.
    lock_release_group: str = ""
    # The Download All batch job that started it, if any.
    parent_job_id: str = ""
    # Set once the job has started.
    job_id: str = ""


def _album_download_request(data: Dict[str, Any]) -> _AlbumDownloadRequest:
    artist      = (data.get("artist")      or "").strip()
    album       = (data.get("album")       or "").strip()
    year        = str(data.get("year")     or "").strip()
    track_count = int(data.get("track_count") or 0)
    # A release group (e.g. a Lidarr wanted row) is passed as such and
    # resolved to a concrete release below -- never used as a release ID.
    mb_albumid  = ((data.get("mb_albumid") or "").strip()
                   or _acq_release_group_url(data.get("mb_releasegroupid")))
    method     = _normalise_download_method(data.get("method") or "slskd")
    auto_import = bool(data.get("auto_import", True))
    forced_albumartist = _artist_folder_name_without_mbid(data.get("albumartist") or artist).strip()
    raw_fallback_method = data.get("fallback_method")
    fallback_method = _normalise_download_method(raw_fallback_method, "") if raw_fallback_method else ""
    source_fallback_methods = _slskd_fallback_methods()
    try_source_fallback = (
        (raw_fallback_method is not None and fallback_method in {"soundcloud", "spotiflac", "ytdlp"})
        or bool(data.get("try_ytdlp_fallback"))
        or bool(data.get("ytdlp_fallback"))
        or bool(data.get("try_source_fallback"))
    )
    wanted_tracks = _normalise_wanted_tracks(
        data.get("missing_tracks") or data.get("wanted_tracks") or [])
    for track in wanted_tracks:  # live-release status comes from MusicBrainz only, never the client
        track.pop("release_live", None)
    replace_existing_item_ids = []
    for raw_id in (data.get("replace_existing_item_ids") or []):
        try:
            item_id = int(raw_id or 0)
            if item_id > 0:
                replace_existing_item_ids.append(item_id)
        except Exception:
            pass
    replace_existing = bool(data.get("replace_existing") or replace_existing_item_ids)
    try:
        existing_album_id = int(data.get("existing_album_id") or data.get("album_id") or 0)
    except Exception:
        existing_album_id = 0
    # method: "slskd" | "soundcloud" | "spotiflac";
    # slskd can optionally fall back through non-YouTube direct sources.
    return _AlbumDownloadRequest(
        artist=artist, album=album, year=year, track_count=track_count,
        mb_albumid=mb_albumid, method=method, auto_import=auto_import,
        forced_albumartist=forced_albumartist, try_source_fallback=try_source_fallback,
        source_fallback_methods=source_fallback_methods, wanted_tracks=wanted_tracks,
        replace_existing_item_ids=replace_existing_item_ids, replace_existing=replace_existing,
        existing_album_id=existing_album_id,
    )


def _album_download_refusal(req: _AlbumDownloadRequest) -> Optional[Tuple[Any, int]]:
    """The (body, status) refusing this request, or None after recording its
    download folder on ``req``."""
    if not req.artist or not req.album:
        return {"ok": False, "error": "artist and album required"}, 200
    if req.method not in _DOWNLOAD_METHODS:
        return {
            "ok": False,
            "error": (
                f"Unknown method {req.method!r}; use 'slskd', 'spotiflac', "
                "'ytdlp', or 'soundcloud'"
            ),
        }, 200
    try:
        req.downloads_root = validated_downloads_root()
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}, 200
    # Refused here, before any job or folder exists: "."/".." names would
    # otherwise climb out of DOWNLOADS_ROOT (#268 S-1).
    req.safe_artist = _download_folder_segment(req.artist)
    req.safe_album = _download_folder_segment(req.album)
    req.yr_sfx = f" ({_download_folder_segment(req.year)})" if req.year else ""
    try:
        req.dest_dir = str(_download_dest_under(
            req.downloads_root, req.safe_artist, req.safe_album and req.safe_album + req.yr_sfx))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 200
    # ACQ-1: without an API key slskd cannot run. With a direct-source
    # fallback the job skips straight to it (and logs why); without one
    # there is nothing to start.
    if req.method == "slskd" and not slskd_configured() and not req.try_source_fallback:
        return {"ok": False, "error": SLSKD_NOT_CONFIGURED}, 200
    return None


# F7: the canonical Release Group may arrive either as mb_releasegroupid or
# folded into mb_albumid as a release-GROUP reference (the handler builds
# mb_albumid from mb_releasegroupid, and callers may pass a release-group
# URL directly as mb_albumid). Resolve the requested RG from the same
# field(s) the rest of the handler already accepts so the identity
# cross-check is never silently downgraded to album-only. Only a
# release-GROUP reference contributes -- never a release id (ADR-0002).
# NF-4: resolve the canonical RG from a bare mb_releasegroupid UUID, or from
# a release-group reference folded into mb_albumid -- but ONLY from an
# anchored ``/release-group/<uuid>`` path segment, never a loose substring
# and never a ``/release/<uuid>`` (edition) reference. A crafted mb_albumid
# (e.g. ``/release/<uuid>#release-group``) must not yield a release id as the
# canonical Release Group (ADR-0002). Worst case on no match is a lost resume
# optimisation (the consumer is fail-closed); this hardens the producer.
def _acq_canonical_rgid(value: Any) -> str:
    v = _s(value).strip()
    if re.fullmatch(_RG_UUID_RE, v, re.I):      # a bare canonical RG UUID
        return v.lower()
    m = _RG_PATH_RE.search(v)                    # a /release-group/<uuid> path
    return m.group(1).lower() if m else ""


def _acq_resolve_release_rgid(value: Any) -> str:
    """C9: resolve the canonical Release Group for the dedup/resume key.
    A bare ``mb_albumid`` is usually a RELEASE id, but a release UUID and a
    release-group UUID are indistinguishable by shape, so ``_acq_canonical_rgid``
    returns the release id as-if it were the RG. create_carrier instead keys
    on the RESOLVED rgid (read from the release's release-group), so the two
    diverge: get_by_identity misses the carrier created under the real RG and
    a retry mints a DUPLICATE carrier/folder. Resolve the release's canonical
    RG up front so the dedup key, the identity-match guard and create_carrier
    all agree. Fail-open to the bare id when MusicBrainz cannot answer (worst
    case: a lost resume optimisation -- never block the download)."""
    raw = _acq_canonical_rgid(value)
    if not raw:
        return ""
    try:
        from helpers_mb import _fetch_mb_release_group_strict
        resolved = _s(_fetch_mb_release_group_strict(raw)).strip().lower()
    except Exception:
        return raw
    return resolved or raw


def _acq_request_release_group(payload: Dict[str, Any]) -> str:
    """The release group a download request names outright, without asking
    MusicBrainz: an explicit ``mb_releasegroupid`` or a ``/release-group/``
    path in ``mb_albumid``. A release id is resolved later, by the run
    (``_AlbumDownloadRun._hold_release_group``)."""
    explicit = _acq_canonical_rgid(payload.get("mb_releasegroupid"))
    if explicit:
        return explicit
    m = _RG_PATH_RE.search(_s(payload.get("mb_albumid")))
    return m.group(1).lower() if m else ""


DOWNLOAD_RG_WORKFLOW = "download-import-rg-"
# Search Lidarr hands an album to Lidarr, which grabs it later on its own. The
# release group stays claimed meanwhile, so Web Manager does not download it
# too (#889 round 12, N8). Each search owns its claims
# (``lidarr-album-search:<uuid>``); a claim ends early once Lidarr shows the
# search over (round 13, K4), else at its expiry.
LIDARR_SEARCH_CLAIM_SECONDS = 30 * 60
LIDARR_SEARCH_CLAIM_OWNER = "lidarr-album-search"
LIDARR_SEARCH_MAX_ALBUMS = 100
LIDARR_CLAIM_CHECK_SECONDS = 60  # how long one "still in progress" (or "Lidarr down") answer is reused
LIDARR_CHECK_PASS_SECONDS = 10.0  # wall-clock budget of one round of claim checks (round 14, T1)
_LIDARR_DOWN = "lidarr-down"  # _claim_checks entry (never a claim key): when a check last failed
# HTTP answers that prove Lidarr refused the command (round 14, R3); 408,
# 429, 499 and 5xx may follow a command Lidarr already took.
_LIDARR_NOT_ACCEPTED_HTTP = frozenset({400, 401, 403, 404, 405, 409, 413, 415, 422})
_LIDARR_COMMAND_DONE = {"completed", "failed", "aborted", "cancelled", "orphaned"}
_LIDARR_TERMINAL_EVENTS = {"downloadimported", "trackfileimported", "albumimportincomplete", "downloadfailed",
                           "importfailed", "downloadignored"}
_claim_checks: Dict[str, float] = {}  # claim key -> when Lidarr last said "still in progress"
_claim_checks_lock = threading.Lock()
_claim_tried: Dict[str, float] = {}  # claim key -> when a settle pass last read its command (round 16, S1)
_lidarr_lists_seconds: Optional[float] = None  # how long the last pass's queue + history reads took (round 17)


def release_group_claim_key(group: str) -> str:
    """The durable claim key of one release group (resource_locks claims)."""
    return "rg:" + _s(group).strip().lower()


def release_group_claim(group: str, *, check: bool = True) -> Optional[Dict[str, Any]]:
    """The claim in force on ``group`` (a pending Lidarr search), or None. A
    Lidarr search claim that Lidarr shows is over is released first (K4),
    in one bounded pass; ``check=False`` makes no Lidarr call at all."""
    key = release_group_claim_key(group)
    claim = job_contract.resource_locks().active_claim(key)
    if claim and check and _lidarr_claim_over(claim, _LidarrPass()):
        job_contract.resource_locks().release_claim(key, _s(claim.get("owner")))
        return job_contract.resource_locks().active_claim(key)
    return claim


# ── Pre-acquisition coordination (ACQ-COORD PR2) ────────────────────────────
# Before any source is asked for an album, Web Manager checks, under the
# release group's download lock, that nobody already has or is getting it:
# its Review queue, its own staging, Lidarr's queue and Lidarr's files. The
# lock itself (DOWNLOAD_RG_WORKFLOW, plus DOWNLOAD_REC_WORKFLOW per wanted
# recording) is the Web Manager claim: a durable lock file under the data
# dir that lives while the job runs and is released when it ends, fails, is
# cancelled, or its process is gone. Every check fails closed.

DOWNLOAD_REC_WORKFLOW = "download-rec-"
#: Recovery carrier states whose files sit in staging, not imported yet.
_STAGED_CARRIER_STATES = ("downloaded", "verifying", "importing", "review_required")
#: Refusals that mean "someone else has or is getting it": a Download All row
#: ends ``skipped`` with them, never ``failed``.
COORDINATION_SKIP_CODES = ("pending_review", "staged_unimported", "lidarr_downloading",
                           "lidarr_has_files", "lidarr_check_failed", "coordination_check_failed")


def acquisition_recordings(wanted_tracks: Any) -> List[str]:
    """The MusicBrainz recording ids a request downloads (sorted, unique)."""
    return sorted({_s(t.get("mb_trackid")).strip().lower() for t in _normalise_wanted_tracks(wanted_tracks)
                   if _MB_UUID_RE.match(_s(t.get("mb_trackid")).strip().lower())})


def local_acquisition_refusal(group: str, release_ids: Any = (), own_carrier: str = "") -> Optional[Tuple[str, str]]:
    """(reason_code, detail) when Web Manager itself already holds this
    release group: a Review row for it (by release group or release id,
    never by text), or a recovery's files in staging (another carrier than
    ``own_carrier``, whose folder still exists). None when neither."""
    group = _s(group).strip().lower()
    releases = {_s(r).strip().lower() for r in release_ids or () if _MB_UUID_RE.match(_s(r).strip().lower())}
    try:
        rows = _load_pending_reviews(prune_resolved=False, strict=True)
        # No carrier database yet means no recovery has staged anything: read, never create, it.
        carriers = (recovery_carrier.list_carriers_by_state(_STAGED_CARRIER_STATES, limit=100_000)
                    if recovery_carrier.store_path().exists() else [])
    except Exception as exc:
        return ("coordination_check_failed",
                f"The Review queue or staging could not be read ({type(exc).__name__}); nothing was downloaded.")
    for row in rows:
        sug = row.get("suggestion") if isinstance(row, dict) else None
        if not isinstance(sug, dict):
            continue
        groups = {_s(sug.get(k)).strip().lower() for k in ("mb_releasegroupid", "recovery_mb_releasegroupid")}
        named = {_s(sug.get(k)).strip().lower() for k in ("mb_albumid", "rejected_mb_albumid", "recovery_release_id")}
        if group in groups or releases & named:
            return ("pending_review", f"Review item {_s(row.get('id'))[:40]} is waiting for a decision on this "
                                      "album; nothing was downloaded.")
    for carrier in carriers:
        folder = _s(carrier.get("staged_folder_path"))
        if (_s(carrier.get("mb_releasegroupid")).strip().lower() == group
                and _s(carrier.get("carrier_id")) != own_carrier and folder and Path(folder).is_dir()):
            return ("staged_unimported", f"Recovery {_s(carrier.get('carrier_id'))[:12]} has this album's files "
                                         f"in staging ({_s(carrier.get('state'))}); nothing was downloaded.")
    return None


#: How long one download keeps asking Lidarr before it gives up on this try
#: (a Download All child; the batch holds the row and tries it again later).
LIDARR_CHECK_BUDGET_SECONDS = 60.0
#: How long a standalone download waits for Lidarr, asking again with backoff.
LIDARR_HOLD_SECONDS = 600.0
#: Download All: how often, and how long apart, rows held for Lidarr are tried again.
LIDARR_HOLD_ROUNDS = 2
LIDARR_HOLD_WAIT_SECONDS = 120.0
_LIDARR_CHECK_BACKOFF = (5.0, 15.0, 30.0, 60.0)


def _lidarr_check_once(group: str) -> Dict[str, Any]:
    """One round of Lidarr reads for release group ``group``: its album
    (targeted), its queue rows and its tracks' recordings. ``failed``
    (the call, the ProviderResult) when Lidarr did not answer."""
    O = provider_boundary.ProviderOutcome
    out: Dict[str, Any] = {"refusal": None, "failed": None, "album_id": 0, "on_disk": set(), "on_disk_tracks": [],
                           "release_id": ""}
    found = lidarr_service.album_for_release_group(group)
    if found.outcome in (O.NOT_CONFIGURED, O.NO_RESULT):
        return out
    if found.outcome is not O.CONFIRMED:
        out["failed"] = ("the album lookup", found)
        return out
    album = found.data
    out["album_id"] = album["id"]
    out["release_id"] = next((r["foreign_release_id"] for r in album.get("releases") or []
                              if r.get("monitored") and _MB_UUID_RE.match(r.get("foreign_release_id") or "")), "")
    queue = lidarr_service.queue_for_album(album["id"], album["artist_id"])
    if queue.outcome is not O.CONFIRMED:
        out["failed"] = ("the queue read", queue)
        return out
    if queue.data:
        out["refusal"] = ("lidarr_downloading", f"Lidarr album {album['id']} is in Lidarr's queue "
                                                f"({_s(queue.data[0].get('status'))[:40]}); nothing was downloaded.")
        return out
    tracks = lidarr_service.tracks_for_album(album["id"])
    if tracks.outcome is not O.CONFIRMED:
        out["failed"] = ("the track read", tracks)
        return out
    # By recording id only: release-independent, and never by title.
    out["on_disk"] = {t["recording_id"] for t in tracks.data if t["has_file"] and t["recording_id"]}
    # Titles and lengths, only for the no-overlap case (_skip_recordings_lidarr_has).
    out["on_disk_tracks"] = [t for t in tracks.data if t["has_file"]]
    return out


def lidarr_coordination(group: str, *, budget: float = LIDARR_CHECK_BUDGET_SECONDS, cancel_event: Any = None,
                        on_wait: Optional[Callable[[str, float], None]] = None) -> Dict[str, Any]:
    """What Lidarr has of release group ``group``: ``refusal`` (reason_code,
    detail) when nothing may download, else ``album_id``, ``on_disk``
    (the recording ids Lidarr holds a file for) and ``on_disk_tracks``
    (those tracks, with title and length) and ``release_id`` (the
    MusicBrainz release Lidarr monitors, "" when unknown). Not configured, or an album
    Lidarr does not have, is no refusal. A Lidarr that does not answer is
    asked again with backoff for up to ``budget`` seconds (``on_wait`` hears
    each wait: its sentence and the retry time), then refuses
    ``lidarr_check_failed``, naming the call and the error: fail closed."""
    retryable = provider_boundary.RETRYABLE
    started = time.monotonic()
    tries = 0
    while True:
        tries += 1
        out = _lidarr_check_once(group)
        if not out["failed"]:
            return out
        call, result = out["failed"]
        why = f"{result.outcome.value}: {result.message}" if result.message else result.outcome.value
        delay = _LIDARR_CHECK_BACKOFF[min(tries - 1, len(_LIDARR_CHECK_BACKOFF) - 1)]
        if result.outcome not in retryable or time.monotonic() - started + delay > budget:
            out["refusal"] = ("lidarr_check_failed",
                              f"Lidarr did not answer {call} ({why}) after {tries} tr{'y' if tries == 1 else 'ies'} "
                              f"over {int(time.monotonic() - started)} s; nothing was downloaded.")
            return out
        if on_wait is not None:
            on_wait(f"Waiting for Lidarr: {call} failed ({why}); asking again in {int(delay)} s", time.time() + delay)
        if cancel_event is not None:
            if cancel_event.wait(delay):
                raise RuntimeError("cancelled")
        else:
            time.sleep(delay)


def _lidarr_get(path: str, params: Dict[str, Any], timeout: float = 10.0) -> Any:
    """One GET, one attempt (round 14, T1): a claim check never retries."""
    query = urllib.parse.urlencode(params)
    req = _ur.Request(f"{LIDARR_URL.rstrip('/')}{path}{'?' + query if query else ''}",
                      headers={"X-Api-Key": LIDARR_KEY, "Accept": "application/json"})
    with provider_boundary.opened("lidarr", req, timeout=timeout, max_attempts=1) as r:
        return json.loads(r.read())


class _LidarrPassOver(Exception):
    """The pass stopped (deadline, an earlier failure, Lidarr recently down)."""


class _LidarrPass:
    """One bounded round of K4 checks (round 14, T1/L1): each answer is read
    once per pass (a command once per id, the queue and history once), the
    first failure stops the pass, a failure keeps later passes off Lidarr for
    LIDARR_CLAIM_CHECK_SECONDS, and no request runs past the deadline.
    Every claim left unchecked stays held. A 404/410 (one command Lidarr no
    longer has) fails only its own claim (round 15, F3); errors are cached
    like answers, so one id is asked once."""

    def __init__(self, seconds: float = LIDARR_CHECK_PASS_SECONDS):
        self.deadline = time.monotonic() + seconds
        self.failed = False
        self.answers: Dict[Any, Any] = {}
        self.slowest = 0.0  # the longest command request so far
        self.lists = 0.0  # time spent on queue and history requests, failed ones included
        self.lists_failed = False

    @property
    def stopped(self) -> bool:
        with _claim_checks_lock:
            down = time.time() - _claim_checks.get(_LIDARR_DOWN, 0.0) < LIDARR_CLAIM_CHECK_SECONDS
        return self.failed or down or time.monotonic() >= self.deadline

    def get(self, path: str, params: Dict[str, Any]) -> Any:
        key = (path, tuple(sorted(params.items())))
        if key in self.answers:
            if isinstance(self.answers[key], Exception):
                raise self.answers[key]
            return self.answers[key]
        if self.stopped:
            raise _LidarrPassOver()
        started = time.monotonic()
        try:
            answer = _lidarr_get(path, params, timeout=max(0.5, min(10.0, self.deadline - time.monotonic())))
        except Exception as exc:
            self.answers[key] = exc
            if not path.startswith("/api/v1/command/"):
                self.lists_failed = True
            # Only a command Lidarr no longer has is that claim's own
            # problem; a 404 anywhere else trips the breaker (round 16, N1).
            if not (isinstance(exc, urllib.error.HTTPError) and exc.code in (404, 410)
                    and path.startswith("/api/v1/command/")):
                self.failed = True
                with _claim_checks_lock:
                    _claim_checks[_LIDARR_DOWN] = time.time()
            raise
        finally:
            took = time.monotonic() - started
            if path.startswith("/api/v1/command/"):
                self.slowest = max(self.slowest, took)
            else:
                self.lists += took
        self.answers[key] = answer
        return answer

    def has(self, path: str) -> bool:
        return (path, ()) in self.answers


def _lidarr_time(value: Any) -> Optional[float]:
    """A Lidarr timestamp; None unless it names its timezone (round 14, L2)."""
    try:
        when = datetime.datetime.fromisoformat(_s(value).replace("Z", "+00:00"))
        return when.timestamp() if when.utcoffset() is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _lidarr_total(answer: Any) -> Optional[int]:
    """A page's totalRecords: a non-negative int, else None (round 14, L2)."""
    total = answer.get("totalRecords") if isinstance(answer, dict) else None
    return total if _is_int(total) and total >= 0 else None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _lidarr_search_over(claim: Dict[str, Any], lidarr: Optional[_LidarrPass] = None) -> bool:
    """True only when Lidarr shows the claimed search over for every album:
    its command finished, none of the albums is in Lidarr's queue, and every
    grab since the claim was followed by its own import or failure. Anything
    Lidarr does not show completely or plainly (a paged list, a missing
    command id, a malformed row, a timestamp without a zone) reads as still
    in progress."""
    lidarr = lidarr or _LidarrPass()
    data = claim.get("data") if isinstance(claim.get("data"), dict) else {}
    command_id = data.get("command_id")
    albums = {a for a in data.get("lidarr_album_ids") or [] if _is_int(a)}
    claimed_at = claim.get("claimed_at")
    if not (LIDARR_URL and LIDARR_KEY) or not albums or not _is_int(command_id) \
            or not isinstance(claimed_at, (int, float)) or isinstance(claimed_at, bool) \
            or not math.isfinite(claimed_at):
        return False
    command = lidarr.get(f"/api/v1/command/{command_id}", {})
    if not isinstance(command, dict) or _s(command.get("status")).lower() not in _LIDARR_COMMAND_DONE:
        return False
    queue = lidarr.get("/api/v1/queue", {"page": 1, "pageSize": 1000})
    rows = queue.get("records") if isinstance(queue, dict) else None
    total = _lidarr_total(queue)
    if not isinstance(rows, list) or total is None or total > len(rows) \
            or not all(isinstance(r, dict) for r in rows):
        return False
    queued = [r.get("albumId", (r.get("album") if isinstance(r.get("album"), dict) else {}).get("id")) for r in rows]
    if not all(_is_int(a) for a in queued) or albums & set(queued):
        return False  # one of the albums, or a row that names no album, is still queued
    since = float(claimed_at) - 120  # clock skew between hosts
    history = lidarr.get("/api/v1/history", {"page": 1, "pageSize": 250, "sortKey": "date",
                                             "sortDirection": "descending"})
    rows = history.get("records") if isinstance(history, dict) else None
    total = _lidarr_total(history)
    if not isinstance(rows, list) or total is None \
            or not all(isinstance(r, dict) and _is_int(r.get("albumId")) for r in rows):
        return False
    events = [(_lidarr_time(r.get("date")), _s(r.get("eventType")).lower(), r.get("albumId"),
               _s(r.get("downloadId")).strip()) for r in rows]
    if any(t is None for t, _e, _a, _d in events):
        return False
    times = [t for t, _e, _a, _d in events]
    if total > len(rows) and not (times == sorted(times, reverse=True) and times and times[-1] < since):
        return False  # the page does not reach back to the claim
    for album in albums:
        # R1: every grab needs its own later ending (matched by downloadId
        # when Lidarr gives one); a grab nothing ended keeps the claim,
        # whatever event came last.
        pending: List[str] = []
        for _t, e, _a, d in sorted((ev for ev in events if ev[2] == album and ev[0] >= since),
                                   key=lambda ev: (ev[0], ev[1] != "grabbed")):
            if e == "grabbed":
                pending.append(d)
            elif e in _LIDARR_TERMINAL_EVENTS and pending:
                if d in pending:
                    pending.remove(d)  # an ending without an id ends only a grab without one (N2)
        if pending:
            return False  # grabbed, not imported or failed yet
    return True


def _lidarr_claim_due(claim: Dict[str, Any]) -> bool:
    """A readable Lidarr search claim not checked in the last minute."""
    if claim.get("unreadable") or not _s(claim.get("owner")).startswith(LIDARR_SEARCH_CLAIM_OWNER + ":"):
        return False
    key = _s(claim.get("key"))
    if not key:
        return False
    with _claim_checks_lock:
        return time.time() - _claim_checks.get(key, 0.0) >= LIDARR_CLAIM_CHECK_SECONDS


def _lidarr_claim_over(claim: Dict[str, Any], lidarr: Optional[_LidarrPass] = None) -> bool:
    """K4, cached: a Lidarr search claim is checked at most once a minute,
    within one bounded pass; an unreadable Lidarr keeps the claim (fail
    closed)."""
    if not _lidarr_claim_due(claim):
        return False
    key = _s(claim.get("key"))
    try:
        over = _lidarr_search_over(claim, lidarr or _LidarrPass())
    except _LidarrPassOver:
        return False  # not checked this pass: the claim stays, nothing cached
    except Exception as exc:
        _app_logger.warning("Lidarr search claim %s not checked: %s", key, type(exc).__name__)
        over = False
    with _claim_checks_lock:
        if over:
            _claim_checks.pop(key, None)
        else:
            _claim_checks[key] = time.time()
    return over


def settle_lidarr_search_claims(seconds: float = LIDARR_CHECK_PASS_SECONDS) -> int:
    """Release every Lidarr search claim Lidarr shows is over, in one
    bounded pass (round 14, T1): at most ``seconds`` of wall clock, one
    attempt per request, and the pass ends at Lidarr's first failure. The
    count released. Called when the Find Music list is built."""
    released = 0
    registry = job_contract.resource_locks()
    lidarr = _LidarrPass(seconds)
    active = registry.active_claims("rg:")
    due = [c for c in active if _lidarr_claim_due(c)]
    with _claim_checks_lock:  # least recently tried first, so passes rotate (round 16, S1)
        for gone in set(_claim_tried) - {_s(c.get("key")) for c in active}:
            _claim_tried.pop(gone, None)
        claims = sorted(due, key=lambda c: _claim_tried.get(_s(c.get("key")), 0.0))
    # Round 15 (B1): commands first, then the queue and history once, and
    # only claims whose command was read are judged, so no claim is judged
    # on a queue or history read older than its command's answer. Round 16
    # (S1): commands stop while the time left is under twice the slowest
    # request, which keeps time for the queue and history.
    # Round 17 (S1b): the time kept for the queue and history is half again
    # what they took last pass (half the budget before any measurement),
    # so slow list reads cannot be starved by fast command reads. Round 18
    # (S1c): the headroom is at most a quarter of the time the lists leave
    # free (a miss costs one pass, below), so lists that need most of the
    # budget still leave time for commands.
    global _lidarr_lists_seconds
    lists_estimate = _lidarr_lists_seconds if _lidarr_lists_seconds is not None else seconds / 2
    reserve = lists_estimate + min(lists_estimate / 2, max(0.0, seconds - lists_estimate) / 4)
    read: List[Dict[str, Any]] = []
    for claim in claims:
        data = claim.get("data") if isinstance(claim.get("data"), dict) else {}
        # at least two command-length requests (round 16), plus one command of margin
        if lidarr.stopped or (read and lidarr.deadline - time.monotonic()
                              < max(reserve, 2 * lidarr.slowest) + lidarr.slowest):
            break
        path = f"/api/v1/command/{data.get('command_id')}"
        if _is_int(data.get("command_id")):
            try:
                lidarr.get(path, {})
            except Exception:
                pass  # cached in the pass; the claim's own check logs it
        if not lidarr.has(path):
            continue
        with _claim_checks_lock:
            _claim_tried[_s(claim.get("key"))] = time.time()
        answer = lidarr.answers[(path, ())]
        if isinstance(answer, dict) and _s(answer.get("status")).lower() not in _LIDARR_COMMAND_DONE:
            # Still searching, so not over: cached like any "in progress"
            # answer and left out of the pass (round 16, QA B2).
            with _claim_checks_lock:
                _claim_checks[_s(claim.get("key"))] = time.time()
            continue
        read.append(claim)
    for claim in read:
        key = _s(claim.get("key"))
        if key and _lidarr_claim_over(claim, lidarr) and registry.release_claim(key, _s(claim.get("owner"))):
            released += 1
    if lidarr.lists_failed:
        # The lists did not fit, so the estimate was too small. Never fall
        # back to it (round 18, S1c): assume they need nearly the whole
        # budget, so the next pass reads only its first claim before them.
        _lidarr_lists_seconds = max(_lidarr_lists_seconds or 0.0, lidarr.lists, seconds * 0.9)
    elif lidarr.lists:
        _lidarr_lists_seconds = lidarr.lists
    return released


def _lidarr_send_not_accepted(exc: BaseException) -> bool:
    """True only when the AlbumSearch command certainly did not reach Lidarr
    (round 13, K1): Lidarr refused it (HTTP 4xx), or the request failed
    before a connection existed. A timeout or anything else may have been
    accepted, so the caller keeps its claims."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _LIDARR_NOT_ACCEPTED_HTTP
    if provider_boundary.outbound_block(exc, "lidarr") or provider_boundary.unresolved_host(exc):
        return True
    reason = getattr(exc, "reason", None) if isinstance(exc, urllib.error.URLError) else None
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


class DownloadRefused(RuntimeError):
    """A download stopped, before any provider call, for a stable reason
    (acquisition_batch.ACQUISITION_REASON_CODES). The message is the log detail.
    ``library_untouched``: its job's transaction ends Cancelled, not Failed."""

    library_untouched = True

    def __init__(self, reason_code: str, detail: str = "") -> None:
        if reason_code not in acquisition_batch.ACQUISITION_REASON_CODES:
            raise ValueError(f"unknown reason code {reason_code!r}")
        super().__init__(detail or acquisition_batch.failure_reason(reason_code))
        self.reason_code = reason_code


_NO_RESULTS_RE = re.compile(r"could not find a usable candidate|no (?:search |soulseek )?results|found no|"
                            r"no (?:remaining )?(?:soulseek )?candidates|no audio files in soulseek results|"
                            r"refusing incomplete album candidate|no (?:missing )?tracks? downloaded|no \w+ results? downloaded", re.I)
# Checked before the import-failure text: an import that went to Review did
# not fail (#889 round 12, N2).
_REVIEW_RE = re.compile(r"queued for review", re.I)
_VERIFY_FAILED_RE = re.compile(r"fingerprint-verify|refusing incomplete import|no downloaded audio files", re.I)
# _slskd_fill_remaining_tracks after at least one track was imported.
_PARTIAL_IMPORT_RE = re.compile(r"SLSKD imported [1-9]\d*/\d+ requested missing track\(s\), but ")
_IMPORT_FAILED_RE = re.compile(r"import stopped|import job failed|requested missing track\(s\), but|"
                               r"could not merge", re.I)
# A source that itself failed. Sources mark these errors where they raise
# them (provider_error: SlskdProviderError, a refused yt-dlp run); this text
# check is the fallback for a message that lost its exception, and matches
# only the exact forms the sources write, after quoted search text is
# removed, so an artist, album or track name can never trigger it.
_PROVIDER_FAILED_RE = re.compile(
    r"\bslskd [A-Z]+ /\S* (?:\S+ HTTP (?:401|403|429|5\d\d)\b|returned an unexpected response|timed out|is unreachable)"
    r"|\bslskd is (?:unavailable;|not configured \(SLSKD_API_KEY\))"
    r"|\bslskd stayed busy and would not start a new search"
    r"|\bis blocked by the outbound network policy\."
    r"|^SLSKD failed: HTTP (?:Error )?(?:401|403|429|5\d\d)\b|<urlopen error "
    r"|\bHTTP Error (?:403|429): |\[youtube\] \S+: Sign in to confirm|^yt-dlp YouTube auth failed: "
    r"|the source refused requests \(rate limit or block\)")
# Quoted text ('{artist} {album}', a title); an apostrophe inside a word is not a quote.
_QUOTED_RE = re.compile(r"(?<!\w)'[^']*'(?!\w)|(?<!\w)\"[^\"]*\"(?!\w)")
_PROVIDER_FAILED_TYPES = (urllib.error.URLError, ConnectionError, TimeoutError, socket.timeout)
# _try_direct_sources_after_slskd joins the Soulseek reason and the fallbacks' with this.
_FALLBACK_SPLIT = "; direct-source fallback also failed: "


def _is_provider_error(text: str, excs: List[BaseException]) -> bool:
    """A source that itself failed: by its fixed text, its exception type, or
    a source that marked the error (a rate-limited or blocked yt-dlp)."""
    return bool(_PROVIDER_FAILED_RE.search(_QUOTED_RE.sub("''", text))) or any(
        isinstance(e, _PROVIDER_FAILED_TYPES) or getattr(e, "provider_error", False) for e in excs)


def _failure_chain(exc: BaseException) -> List[BaseException]:
    """``exc`` and the exceptions it was raised from (``__cause__``)."""
    chain: List[BaseException] = []
    while exc is not None and all(exc is not seen for seen in chain):
        chain.append(exc)
        exc = exc.__cause__  # type: ignore[assignment]
    return chain


def _chain_attr(chain: List[BaseException], name: str) -> Any:
    return next((getattr(e, name) for e in chain if getattr(e, name, None)), None)


def download_failure_code(exc: BaseException, cancelled: bool = False, track_mode: bool = False) -> str:
    """The stable code for why a download job failed (#889 review round 11).
    ``track_mode``: the job asked for missing tracks, not a whole album."""
    if cancelled or _s(exc).strip().lower() == "cancelled":
        return "cancelled"
    code = _s(getattr(exc, "reason_code", ""))
    if isinstance(exc, DownloadRefused) and code in acquisition_batch.ACQUISITION_REASON_CODES:
        return code
    if isinstance(exc, job_contract.WorkflowBusyError):
        return "already_downloading"
    chain = _failure_chain(exc)
    text = _s(exc)
    slskd_text, _, fallback_text = text.partition(_FALLBACK_SPLIT)
    if _REVIEW_RE.search(text):
        return "queued_for_review"
    # Some requested tracks were imported; the rest are still missing.
    partial = _chain_attr(chain, "partial_import")
    if (partial and partial.get("imported")) or _PARTIAL_IMPORT_RE.match(text):
        return "tracks_partly_imported"
    # What a fallback copy reached (downloaded, then refused or not imported)
    # is the job's last outcome.
    for pattern, code in ((_VERIFY_FAILED_RE, "verification_failed"), (_IMPORT_FAILED_RE, "import_failed")):
        if fallback_text and pattern.search(fallback_text):
            return code
    # A source that itself failed is never "no copy", even when a fallback
    # then found nothing: the source was not searched.
    if _is_provider_error(slskd_text, chain) or (
            fallback_text and _is_provider_error(fallback_text, _chain_attr(chain, "fallback_errors") or [])):
        return "provider_failed"
    # The search worked and no result holds the track: not a source failure.
    # After peers that had it failed, the track was shared, so it is not this.
    if any(isinstance(e, SoulseekTrackNotShared) for e in chain) and not _chain_attr(chain, "failed_candidates"):
        return "no_peer_has_track"
    for pattern, code in ((_NO_RESULTS_RE, "no_results"), (_VERIFY_FAILED_RE, "verification_failed"),
                          (_IMPORT_FAILED_RE, "import_failed")):
        if pattern.search(text):
            return "no_track_results" if code == "no_results" and track_mode else code
    if isinstance(exc, (AudioInspectionIncomplete, ChildJobFailed)):
        return "import_failed"
    return "download_failed"


#: Codes whose sentence names the requested tracks (download_failure_summary).
TRACK_DETAIL_CODES = ("no_peer_has_track", "no_track_results", "tracks_partly_imported")
#: Codes whose child-job sentence a Download All row shows as is.
CHILD_SENTENCE_CODES = TRACK_DETAIL_CODES + ("verification_failed",)


def _quoted_titles(titles: List[str]) -> str:
    titles = [_s(t).strip()[:80] for t in titles if _s(t).strip()]
    head = ", ".join(f"'{t}'" for t in titles[:3])
    return head + (f" and {len(titles) - 3} more" if len(titles) > 3 else "")


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def download_failure_summary(exc: BaseException, code: str, wanted_titles: Optional[List[str]] = None) -> str:
    """The plain sentence for a failed download: the code's fixed sentence,
    and for the missing-track codes, the requested titles, counts and
    whether fallback sources ran. Built only from fixed text, counts, titles
    from the request (MusicBrainz) and source labels; never provider text."""
    base = acquisition_batch.failure_reason(code)
    if code == "verification_failed" and wanted_titles:
        titles = _quoted_titles(wanted_titles)
        return f"The downloaded files did not match {titles}, so they were not imported." if titles else base
    if code not in TRACK_DETAIL_CODES:
        return base
    chain = _failure_chain(exc)
    not_shared = next((e for e in chain if isinstance(e, SoulseekTrackNotShared)), None)
    titles = _quoted_titles((not_shared.tracks if not_shared else None) or wanted_titles or [])
    partial = _chain_attr(chain, "partial_import")
    if code == "tracks_partly_imported":
        if not partial:
            return base
        n, total, remaining = int(partial["imported"]), int(partial["total"]), partial["remaining"]
        left = _quoted_titles(remaining)
        text = (f"{n} of {total} requested tracks {'was' if n == 1 else 'were'} imported; "
                + (f"{left} {'is' if len(remaining) == 1 else 'are'} still missing." if left
                   else "the rest are still missing."))
        if _VERIFY_FAILED_RE.search(_s(exc)):
            text += " The downloaded copy did not match, so it was not imported."
    elif code == "no_peer_has_track":
        # slskd searches "{artist} {album}", so this is about that search's results.
        n = not_shared.responses if not_shared else 0
        text = (base if not titles
                else f"None of the {_plural(n, 'Soulseek result', 'Soulseek results')} for this album had {titles}."
                if n > 1 else f"No Soulseek result for this album had {titles}.")
    else:
        text = f"No download source had a usable copy of {titles}." if titles else base
        failed = _chain_attr(chain, "failed_candidates")
        if failed:
            text += f" {_plural(int(failed), 'Soulseek copy', 'Soulseek copies')} failed."
    fallback = _chain_attr(chain, "fallback")
    labels = _chain_attr(chain, "fallback_labels") or []
    if fallback == "off":
        text += (f" Fallback sources ({', '.join(labels)}) are off for this download, so they were not tried."
                 if labels else " Fallback sources are off for this download.")
    elif fallback == "unavailable":
        text += " No fallback source is available."
    elif fallback == "tried" and labels:
        text += f" {', '.join(labels)} {'was' if len(labels) == 1 else 'were'} also tried."
    return text


def _with_failure_contract(fn: Callable[..., Any],
                           wanted_tracks: Optional[List[Dict[str, Any]]] = None) -> Callable[..., Any]:
    """Wrap a download job so every failure leaves ``error_code`` and a plain
    ``error_summary`` in its state (the frontend shows error_summary); the
    raw detail stays in the job log. ``wanted_tracks``: a missing-track job's
    requested tracks (its failures name tracks, not the album)."""
    wanted_titles = [_s(t.get("title", "")) for t in (wanted_tracks or [])]

    def _job(log, cancel_event=None, update_state=None):
        def record(code: str, summary: str = "") -> None:
            log.append(f"[download] Stopped: {code}")
            if update_state is not None:
                update_state(error_code=code, error_summary=summary or acquisition_batch.failure_reason(code))
        try:
            result = fn(log, cancel_event, update_state)
        except Exception as exc:
            code = download_failure_code(exc, cancel_event is not None and cancel_event.is_set(),
                                         track_mode=bool(wanted_tracks))
            record(code, download_failure_summary(exc, code, wanted_titles))
            raise
        _stamp_download_outcome(result)
        if isinstance(result, dict) and result.get("ok") is False:
            record(result["reason_code"])
        return result
    return _job


# Results that end a download without a success (#890 QA F6).
_OK_FALSE_CODES = {"review_handoff_failed": "review_unavailable", "recovery_carrier_unreadable": "recovery_unreadable",
                   "review_handoff_failed_kept": "review_unavailable_kept"}


def _stamp_download_outcome(result: Any) -> Any:
    """Give a download job's result an explicit ``outcome`` and a canonical
    ``reason_code`` so no ending reads as a plain success: ``failed`` (ok is
    False), ``review``, ``already_complete``, ``staged``, ``not_imported`` or
    ``imported`` (the only one with an empty reason)."""
    if not isinstance(result, dict):
        return result
    code = _s(result.get("reason_code"))
    if code not in acquisition_batch.ACQUISITION_REASON_CODES:
        code = ""
    if result.get("ok") is False:
        outcome = "failed"
        code = code or _OK_FALSE_CODES.get(_s(result.get("error")), "download_failed")
    elif result.get("queued_for_review"):
        outcome, code = "review", "queued_for_review"
    elif result.get("already_complete"):
        outcome, code = "already_complete", "already_complete"
    elif result.get("staged_for_slot_gate"):
        outcome, code = "staged", "staged_for_slot_gate"
    elif not result.get("imported"):
        outcome, code = "not_imported", code or "not_imported"
    else:
        outcome, code = "imported", ""
    if outcome not in ("imported", "already_complete"):
        result["imported"] = False
    result.update(outcome=outcome, reason_code=code)
    return result


def _acq_carrier_identity_matches(req: _AlbumDownloadRequest, carrier: Optional[Dict[str, Any]]) -> bool:
    """Finding A / QA-2: a client-supplied recovery_carrier_id may only be
    honored when the STORED carrier is the SAME recovery as THIS request --
    same existing album, and same canonical Release Group when the request
    names one (ADR-0002). Used by BOTH the create-path reuse guard and the
    IMPORTED/PLEX_SYNCED resume short-circuit, so a stolen/stale id can
    neither clobber another recovery's row nor have its completed state
    returned as a false success for a different requested recovery."""
    if not carrier:
        return False
    if int(carrier.get("existing_album_id") or 0) != int(req.existing_album_id or 0):
        return False
    if req.requested_rgid and _s(carrier.get("mb_releasegroupid")).strip().lower() != req.requested_rgid:
        return False
    return True


def _acq_carrier_track_identity(t: Any) -> Tuple[str, Optional[Tuple[int, int]]]:
    """(rid, (disc,track)|None) for a track dict; rid '' when absent,
    position None when unknown (F5: unknown position is not a signature)."""
    if not isinstance(t, dict):
        return "", None
    rid = _s(t.get("mb_trackid") or t.get("recording_id")).strip().lower()
    try:
        trk = int(t.get("track") or 0)
        disc = int(t.get("disc") or 1)
    except Exception:
        trk, disc = 0, 1
    return rid, ((disc, trk) if trk > 0 else None)


def _acq_requested_tracks_covered(req: _AlbumDownloadRequest, carrier: Optional[Dict[str, Any]]) -> bool:
    """QA-2: only treat a carrier as covering THIS request's track(s) when
    every requested track is provably present in the carrier's track scope
    -- otherwise a recovery of track 6 would falsely report a requested
    track 3 as covered and strand it. Used by the IMPORTED/PLEX short-circuit
    and (F1) the sibling-carrier reuse decision.

    A track matches by MB recording id OR by (disc, track position), so a
    request identified by rid still matches a carrier identified only by
    position and vice versa. NF-1: when the carrier has an IDENTIFIED
    recording at a (disc,track) slot, a request for a DIFFERENT recording at
    that same slot must NOT read as covered -- a bare position fallback may
    not override a known-conflicting recording id. Position is a fallback
    only when the carrier carries no conflicting identified recording at the
    slot. F5: a track with neither a recording id nor a KNOWN position
    (title-only / unknown position) is UNPROVEN -- it must never compare as
    COVERED, so a request containing one is never reported already-done.
    Tolerant only for a genuinely empty/opaque request (identity gated)."""
    carrier = carrier or {}
    wanted = req.wanted_tracks or []
    if not wanted:
        return True
    cov_rids: set = set()                 # every recording id the carrier carries
    cov_pos: set = set()                  # every KNOWN (disc,track) slot it carries
    pos_rids: Dict[tuple, set] = {}        # identified recording ids per slot
    for t in (list(carrier.get("expected_tracks") or [])
              + list(carrier.get("wanted_tracks") or [])):
        rid, pos = _acq_carrier_track_identity(t)
        if rid:
            cov_rids.add(rid)
        if pos is not None:
            cov_pos.add(pos)
            if rid:
                pos_rids.setdefault(pos, set()).add(rid)
    for t in wanted:
        w_rid, w_pos = _acq_carrier_track_identity(t)
        if not w_rid and w_pos is None:    # F5: no rid, no known position -> UNPROVEN
            return False
        if w_rid:
            if w_rid in cov_rids:          # rid match anywhere -> covered
                continue
            # NF-1: no rid match. A (disc,track) fallback is allowed only when
            # the carrier has NO different identified recording at that slot.
            if w_pos is not None and w_pos in cov_pos and not pos_rids.get(w_pos):
                continue
            return False
        else:                              # request carries no rid -> position only
            if w_pos is not None and w_pos in cov_pos:
                continue
            return False
    return True


def _acq_bind_recovery_identity(req: _AlbumDownloadRequest, data: Dict[str, Any]) -> None:
    """Decide whether this request is a recovery and which carrier it uses."""
    # ── Phase-2 missing-track recovery carrier (identity SPINE) ──
    # A download that targets a known existing album for specific missing
    # track(s) IS a recovery. We mint a durable carrier id up front so the
    # staged folder can be bound to the album identity and found later by the
    # AI-batch scan, pending-review and preflight. A plain full-album download
    # (no existing_album_id / no wanted tracks) is not a recovery and gets no
    # carrier. Canonical identity is the Release Group (ADR-0002).
    # F8: a format-replacement (replace_existing) downloads wanted_tracks for a
    # track that is PRESENT, not missing. It is NOT a recovery -- misclassifying
    # it would mint a carrier whose fail-closed precheck sees the slot already
    # filled and mis-routes the replacement to Review. The replacement path
    # (Preview-until-approved) owns it instead.
    req.is_recovery = bool(req.existing_album_id and req.wanted_tracks and not req.replace_existing)
    # F7: a resume re-triggers the download with the SAME carrier id (so the one
    # guarded workflow and its durable checkpoints are reused, not split); a
    # fresh recovery mints a new id. A non-recovery never carries one.
    _incoming = _s(data.get("recovery_carrier_id")).strip().lower()
    if re.fullmatch(r"[0-9a-f]{32}", _incoming or ""):
        req.resume_carrier_id = _incoming
    # An explicit mb_releasegroupid is trusted as an RG (never resolved). Only a
    # bare mb_albumid is ambiguous, and only a recovery keys on it, so resolve
    # there (and nowhere else -- a non-recovery keeps the fast, network-free path).
    req.requested_rgid = _acq_canonical_rgid(data.get("mb_releasegroupid")) or (
        _acq_resolve_release_rgid(req.mb_albumid) if req.is_recovery else _acq_canonical_rgid(req.mb_albumid))

    # Finding A (security / integrity): recovery_carrier_id is client-supplied.
    # Only honor an incoming id as a resume of an EXISTING carrier that is the
    # SAME recovery (identity cross-checked above). A mismatch (a forged/stolen
    # id that belongs to another in-flight recovery) or a carrier that cannot be
    # loaded is IGNORED: we mint a fresh uuid instead, so create_carrier can
    # never upsert over -- and reset the durable checkpoint/evidence of --
    # another recovery's row, and the stolen id cannot drive the resume
    # short-circuit or the victim's guarded workflow slug. A fresh recovery
    # never supplies an id.
    if req.resume_carrier_id and req.is_recovery:
        try:
            _existing = recovery_carrier.get_carrier(req.resume_carrier_id)
        except Exception:
            _existing = None
        # F1: identity (album + canonical RG) is necessary but not sufficient.
        # A same-album+same-RG carrier for a DIFFERENT track set is a SIBLING,
        # not this recovery: reusing it would bind the request to the sibling's
        # stale expected_tracks. Apply the same track-scope check the resume
        # short-circuit uses -- when the requested tracks are not covered by the
        # stored carrier, mint a FRESH uuid instead of reusing the sibling.
        if not (_acq_carrier_identity_matches(req, _existing)
                and _acq_requested_tracks_covered(req, _existing)):
            req.resume_carrier_id = ""
    # Step-2 dedup/resume: the SERVER-derived stable recovery identity
    # (existing album | canonical RG | sorted wanted-track signatures). Two
    # identical "download missing" requests resolve to the SAME key, so the
    # second RESUMES the existing non-terminal carrier instead of minting a new
    # one -- fixing the duplicate-folder storm and giving the recovery path the
    # same cross-request + sequential dedup the full-album content-hash path has.
    # Never client-trusted: derived only from the already-validated structured
    # request fields, never from the client carrier id or a folder name.
    req.recovery_identity_key = (
        recovery_carrier.compute_identity_key(req.existing_album_id, req.requested_rgid, req.wanted_tracks)
        if req.is_recovery else "")
    # C10 (residual race): this get_by_identity runs BEFORE the job's identity
    # workflow lock, so two concurrent duplicate requests can both read "no
    # carrier" and both mint a fresh uuid here. That is benign and NOT fixed in
    # this layer: the guarded job workflow below is keyed on the SAME stable
    # identity slug, so `fail_fast_in_process` refuses the second job before it
    # runs -- only one `_do` executes and only one carrier is ever created. This
    # lookup is an advisory resume optimisation; the workflow lock is the actual
    # uniqueness guarantee. Moving it under that lock means reaching into
    # job_engine's guard acquisition (backend-architecture's) -- not a small,
    # safe change, and unnecessary given the lock already serialises creation.
    # ponytail: advisory pre-lock read; job workflow lock enforces uniqueness.
    if req.is_recovery and not req.resume_carrier_id and req.recovery_identity_key:
        try:
            _by_identity = recovery_carrier.get_by_identity(identity_key=req.recovery_identity_key)
        except Exception:
            _by_identity = None
        # A non-terminal carrier for this exact identity is this recovery:
        # resume it (and its one guarded workflow + staged folder set) rather
        # than start a parallel one. The identity match + track-coverage checks
        # are the same ones the client-id resume path uses (defense in depth).
        if (_by_identity and _acq_carrier_identity_matches(req, _by_identity)
                and _acq_requested_tracks_covered(req, _by_identity)):
            req.resume_carrier_id = _s(_by_identity.get("carrier_id")).strip()
    req.recovery_carrier_id = (req.resume_carrier_id or uuid.uuid4().hex) if req.is_recovery else ""
    # Step-3: a DETERMINISTIC staging-folder prefix derived from the stable
    # recovery identity, so every retry of the SAME recovery REUSES one staged
    # folder instead of minting a fresh uuid/timestamp family each attempt (the
    # duplicate-folder storm). Fixed-length hex of the identity hash with a
    # constant ``rec-`` marker (lets Step-4 cleanup recognise recovery folders);
    # never raw identity text -- the staging layer still re-sanitises it and
    # re-checks containment (SEC-007/#325). None for a non-recovery (keeps the
    # random-token behaviour).
    req.recovery_stage_prefix = (
        ("rec-" + req.recovery_identity_key[:16])
        if (req.is_recovery and req.recovery_identity_key) else None)


# Service behind POST /api/download/album (ARCH-001): request-free,
# returns (json_body, http_status); the route and in-process callers share it.
def start_album_download(payload_in: Dict[str, Any]) -> Tuple[Any, int]:
    """Start a background job to download an album via slskd (primary)
    or yt-dlp (fallback), then import/tag/move it unless auto_import=false."""
    req = _album_download_request(payload_in)
    refusal = _album_download_refusal(req)
    if refusal is not None:
        return refusal
    _acq_bind_recovery_identity(req, payload_in)
    release_group = req.lock_release_group = _acq_request_release_group(payload_in)
    req.parent_job_id = _acq_parent_job_id(payload_in)

    def _do(log, cancel_event=None, update_state=None):
        # Fresh state per run: a re-run starts from the request, not the last run.
        return _AlbumDownloadRun(req, log, cancel_event, update_state).execute()

    _do_and_patch = _mark_queue_done_after(_do, mbid=req.mb_albumid, album_id=req.existing_album_id)
    label = f"{_download_method_job_label(req.method)} Import: {req.artist} – {req.album}"
    # One download+import per album at a time, across processes and restarts.
    # A missing-track recovery runs as ONE guarded, resumable workflow keyed on
    # the STABLE server-derived identity (not the ephemeral per-request carrier
    # uuid), so two concurrent duplicate requests collide on the same workflow
    # lock (fail_fast => the second is refused as a live duplicate) and a
    # restart resumes the same recovery -- cross-request + sequential dedup
    # parity with the full-album content-hash path (ARCH-030). A plain
    # full-album download keeps the per-album download-import workflow.
    if req.is_recovery and req.recovery_carrier_id:
        # Hash the identity to a lock-safe 16-char slug (the full-album path
        # hashes its content key the same way); the raw 64-char key exceeds the
        # resource-lock key length limit.
        workflow = recovery_carrier.recovery_workflow_id(
            job_contract.slug(req.recovery_identity_key) if req.recovery_identity_key
            else req.recovery_carrier_id)
    else:
        workflow = "download-import-" + job_contract.slug(f"{req.artist}|{req.album}|{req.mb_albumid}")
    # Also one download per release group (#889 review round 7): a release id
    # and its group's URL name the same album but not the same text. A group
    # named outright is locked here; one reached from a release id is locked
    # by the run as soon as it is resolved (_hold_release_group).
    lock_keys = [job_contract.workflow_key(workflow)]
    if release_group:
        lock_keys.append(job_contract.workflow_key(DOWNLOAD_RG_WORKFLOW + release_group))
    # One acquisition per recording too (ACQ-COORD PR2): the same recording
    # wanted for two editions is not downloaded twice at once.
    lock_keys += [job_contract.workflow_key(DOWNLOAD_REC_WORKFLOW + r)
                  for r in acquisition_recordings(req.wanted_tracks)]
    guarded = job_contract.guarded(_do_and_patch, workflow=workflow, keys=lock_keys, fail_fast_in_process=True)
    job = jobs.start_python(_with_failure_contract(guarded, req.wanted_tracks), label=label,
                            metadata={"type": "download-import", "mutating": True, "artist": req.artist,
                                      "album": req.album, "year": req.year,
                                      "track_count": req.track_count,
                                      "mb_albumid": req.mb_albumid, "method": req.method,
                                      "release_group_id": release_group,
                                      "albumartist": req.forced_albumartist,
                                      "existing_album_id": req.existing_album_id,
                                      "missing_track_count": len(req.wanted_tracks),
                                      "try_source_fallback": req.try_source_fallback,
                                      "try_ytdlp_fallback": req.try_source_fallback,
                                      "fallback_methods": req.source_fallback_methods,
                                      "recovery_carrier_id": req.recovery_carrier_id,
                                      # WB-01: the Download All batch that started it, if any.
                                      "parent_job_id": req.parent_job_id})
    # Thread the origin job id to the carrier (provenance + recovery-job
    # resume via recovery_carrier.load_for_job). The carrier is created inside
    # _do after the download, by which time this is set.
    req.job_id = job.job_id
    return {"ok": True, "job_id": job.job_id}, 200


class _AlbumDownloadRun:
    """One run of the album download job: the state that used to be ``_do``'s
    locals, and one method per step. ``execute`` is the order of the steps."""

    def __init__(self, req: _AlbumDownloadRequest, log: List[str], cancel_event: Any = None,
                 update_state: Optional[Callable[..., None]] = None) -> None:
        self.req = req
        self.log = log
        self.cancel_event = cancel_event
        self.update_state = update_state
        self._report_seq = 0
        self.resolved_mbid = req.mb_albumid
        self.effective_track_count = req.track_count
        self.job_wanted_tracks = list(req.wanted_tracks)
        self.release_tracks: List[Any] = []  # the resolved release's tracklist
        self.release_is_live = False  # MB release-group secondary type "Live"
        self.release_group_requested = False
        self.resolved_release_group_id = ""
        self.locked_release_group = ""  # the verified group whose lock this run holds
        self.expected_download_count = 0
        self.available_fallbacks: List[str] = []
        self.fallbacks_checked = False
        self.slskd_skip_candidates: set = set()
        self.prior_carrier: Optional[Dict[str, Any]] = None  # set by _recovery_resume_short_circuit
        self.lidarr_album_id = 0
        self.lidarr_on_disk: set = set()  # recording ids Lidarr holds a file for (_coordination_gate)
        self.lidarr_on_disk_tracks: List[Dict[str, Any]] = []  # those tracks, with title and length
        self.lidarr_release_id = ""  # the MusicBrainz release Lidarr monitors for the album

    def report(self, stage: str, **fields: Any) -> None:
        """Publish where this download is (WB-01) as ``state["acquisition"]``:
        ``stage`` is one of acquisition_batch.STAGES; optional ``wait_reason``,
        ``next_retry_at``, ``import_job_id`` and ``transfer``. ``seq`` orders
        the reports, so a reader can drop one that arrives out of order."""
        if self.update_state is None:
            return
        self._report_seq += 1
        try:
            self.update_state(acquisition={"stage": stage, "seq": self._report_seq,
                                           "at": time.time(), **fields})
        except Exception:
            pass  # progress is diagnostics; it never fails the download

    def report_transfer(self, summary: Dict[str, Any]) -> None:
        """``on_state`` for slskd (T1.2): fold slskd's transfer summary
        ``{state, peer, reason, next_retry_at, counts, files: [{file, state,
        queue_position, bytes_transferred, size, speed_bps, eta_seconds,
        last_progress_at, reason}]}`` into this job's ``acquisition`` report.
        Bytes are reliable only when slskd gave every file's size; speed and
        ETA only when slskd reported them for every transferring file."""
        if not isinstance(summary, dict):
            return
        files = [f for f in summary.get("files") or [] if isinstance(f, dict)]
        counts = summary.get("counts") if isinstance(summary.get("counts"), dict) else {}
        state = _s(summary.get("state"))
        stage = state if state in ("searching", "queued_at_peer", "transferring", "stalled") else "transferring"
        sizes = [f.get("size") for f in files]
        reliable = bool(files) and all(isinstance(v, int) and v > 0 for v in sizes)
        live = [f for f in files if f.get("state") == "transferring"]
        speeds = [f.get("speed_bps") for f in live]
        etas = [f.get("eta_seconds") for f in live]
        positions = [f.get("queue_position") for f in files if isinstance(f.get("queue_position"), int)]
        reason = _s(summary.get("reason") or "")
        if not reason and stage == "queued_at_peer" and positions:
            reason = f"Queued at the peer (position {min(positions)})"
        elif not reason and stage == "stalled":
            reason = "No data from the peer"
        transfer: Dict[str, Any] = {
            "files_total": len(files) if files else None,
            "files_done": int(counts.get("completed") or 0) if files else None,
            "files_failed": int(counts.get("failed") or 0) if files else None,
            "bytes_total": sum(sizes) if reliable else None,
            "bytes_done": sum(int(f.get("bytes_transferred") or 0) for f in files) if reliable else None,
            "speed_bps": int(sum(speeds)) if live and all(isinstance(v, (int, float)) for v in speeds) else None,
            "eta_seconds": int(max(etas)) if live and all(isinstance(v, (int, float)) for v in etas) else None,
            "reliable": reliable,
            "provider": "slskd",
            "provider_state": state,
            "peer": _s(summary.get("peer") or ""),
            "files": files[:100],
        }
        self.report(stage, transfer=transfer, wait_reason=reason, next_retry_at=summary.get("next_retry_at"))

    def execute(self) -> Dict[str, Any]:
        resume_result = self._recovery_resume_short_circuit()
        if resume_result is not None:
            return resume_result
        # #556: hold the recovery's staged folder from the running-import check
        # through the restage and this run's own import, so a Review or
        # advancer import cannot start on it in between (and this retry is
        # refused while one of those holds it).
        with recovery_service.staging_reservation(_s(self.req.recovery_stage_prefix), self.log):
            self._recovery_refuse_while_import_runs()
            return self._execute_reserved()

    def _execute_reserved(self) -> Dict[str, Any]:
        self._resolve_release()
        with self._hold_release_group():
            return self._execute_resolved()

    def _hold_release_group(self) -> Any:
        """One download per release group (#889 review round 7). The request
        may name a release; once it is resolved, hold its group's lock for
        the rest of the run, so a download of the same album by another
        reference (its group URL, another edition) cannot run alongside.
        Fails closed: a request that names a MusicBrainz id whose group could
        not be resolved does not download."""
        group = _s(self.resolved_release_group_id).strip().lower()
        supplied = _s(getattr(self.req, "lock_release_group", "")).strip().lower()
        if not _MB_UUID_RE.match(group):
            # Round 8: a group named by the caller is never trusted on its own.
            if supplied or self.req.auto_import or re.search(_RG_UUID_RE, _s(self.req.mb_albumid), re.I):
                raise DownloadRefused("identity_unproven",
                                      "The album's MusicBrainz release group could not be resolved, so the "
                                      "one-download-per-album check cannot run; nothing was downloaded.")
            return contextlib.nullcontext()  # no MusicBrainz identity at all: the text lock only
        if supplied and supplied != group:
            # The start lock was taken on the supplied group; the album is another one.
            raise DownloadRefused("identity_unproven",
                                  f"The request names release group {supplied}, but MusicBrainz places this "
                                  f"release in {group}; nothing was downloaded.")
        self.locked_release_group = group
        if self.update_state is not None:
            self.update_state(release_group_id=group)  # the retry route's already-downloading check reads it
        if group == supplied:
            return contextlib.nullcontext()  # locked at start, now verified
        # Published as the job's nested lock, so a restart releases it at
        # once instead of after its ttl (#889 review round 11).
        return job_contract.held(DOWNLOAD_RG_WORKFLOW + group, log=self.log, cancel_event=self.cancel_event,
                                 update_state=self.update_state, fail_fast_in_process=True, nested=True)

    def _library_gate(self) -> Optional[Dict[str, Any]]:
        """Invariant I (#889 review round 8): nothing downloads unless, while
        this run holds the verified release group's lock, the library has
        just been read and the album is not complete there. An earlier check
        (the retry route's, the batch's) is only an early filter: another
        download may have imported the album before this run got the lock.
        The run's result when it must not download, else None.

        Per path (#889 review round 9), all under the lock, before any
        provider call:
        - full album / missing tracks of a known album (no wanted list):
          complete -> already_complete; unreadable, ambiguous or another
          album of the group now present -> fail closed.
        - missing-track recovery and format replacement (existing album +
          wanted tracks): the album row and the group's albums are read; an
          unreadable library, the album gone, the album now in another
          group, or another album of the group present -> fail closed. Then
          _reconcile_existing_album reads the album's tracks strictly: a
          recovery whose wanted tracks are all present downloads nothing
          (already_complete); a replacement re-downloads present tracks by
          design, so it is not refused for being complete."""
        req, group = self.req, self.locked_release_group
        if not group:
            return None
        claim = release_group_claim(group)  # read under the group's lock
        if claim:
            raise DownloadRefused("already_downloading", f"This album is claimed ({_s(claim.get('reason'))}) "
                                                         "until Lidarr is done or the claim expires; nothing was "
                                                         "downloaded.")
        existing = int(req.existing_album_id or 0)
        if existing:
            # Every path that names an existing album needs the positive
            # identity proof first (#889 round 12, B1), not only recoveries.
            self._existing_album_gate(existing, group)
            if req.replace_existing or req.is_recovery:
                self._replacement_items_gate(existing)
                return None
        now = acq_retry_library_state(self.resolved_mbid, group, int(req.existing_album_id or 0))
        if now["reason"] == "already_present":
            self.log.append(f"[import] The album is already complete in the library (album {now['album_id']}); "
                            "nothing to download")
            return {"aldir": "", "method": req.method, "files": 0, "mb_albumid": self.resolved_mbid,
                    "imported": True, "already_complete": True, "existing_album_id": now["album_id"]}
        if now["action"] != "queue":
            raise DownloadRefused(_LIBRARY_SKIP_CODES.get(now["reason"], "library_unavailable"),
                                  f"The library could not be checked safely right before the download "
                                  f"({now['reason']}); nothing was downloaded.")
        if now["album_id"] and now["album_id"] != int(req.existing_album_id or 0):
            raise DownloadRefused("partly_present",
                                  f"This album is now partly in the library (album {now['album_id']}); start the "
                                  "download again so it fetches only the missing tracks. Nothing was downloaded.")
        return None

    def _coordination_gate(self) -> None:
        """ACQ-COORD PR2, under the release group's lock and before any
        source is asked: refuse when Web Manager's Review queue or staging,
        or Lidarr's queue, already has or is getting this album. Lidarr's
        files are kept per recording (``lidarr_on_disk``) for
        _skip_recordings_lidarr_has. A standalone download waits up to
        LIDARR_HOLD_SECONDS for Lidarr; a Download All child gives up sooner
        and the batch holds the row instead."""
        req, group = self.req, self.locked_release_group
        if not group:
            return
        refusal = local_acquisition_refusal(group, (self.resolved_mbid, req.mb_albumid),
                                            own_carrier=_s(req.recovery_carrier_id))
        if not refusal:
            def waiting(sentence: str, retry_at: float) -> None:
                self.log.append(f"[coordination] {sentence}")
                self.report("pending", wait_reason=sentence[:200], next_retry_at=retry_at)
            standalone = not req.parent_job_id
            lidarr = lidarr_coordination(group, cancel_event=self.cancel_event, on_wait=waiting,
                                         budget=LIDARR_HOLD_SECONDS if standalone else LIDARR_CHECK_BUDGET_SECONDS)
            refusal = lidarr["refusal"]
            self.lidarr_album_id, self.lidarr_on_disk = lidarr["album_id"], lidarr["on_disk"]
            self.lidarr_on_disk_tracks = lidarr.get("on_disk_tracks") or []
            self.lidarr_release_id = lidarr.get("release_id") or ""
        if refusal:
            self.log.append(f"[coordination] {refusal[1]}")
            raise DownloadRefused(*refusal)

    def _skip_recordings_lidarr_has(self) -> None:
        """Do not download a wanted recording Lidarr already holds a file for
        (matched by recording id, whatever release either side has): it is on
        disk, but the library does not track it (the library check already
        dropped what Beets has), so it is imported from disk instead. A whole
        album is wanted as its release's tracks; a track whose recording id
        is unknown is never skipped. When no wanted id is held, the
        equivalent-recording rule is asked instead (_lidarr_equivalent_tracks,
        QA N1). Nothing left to download refuses
        ``lidarr_has_files``. A format replacement replaces files on purpose,
        so it is not narrowed."""
        req, held = self.req, self.lidarr_on_disk
        if not held or req.replace_existing:
            return
        wanted = self.job_wanted_tracks or (
            [] if req.existing_album_id else _normalise_wanted_tracks(self.release_tracks))
        if not wanted:
            if not req.existing_album_id:
                # Which recordings are missing cannot be told: never download over Lidarr's files.
                raise DownloadRefused("lidarr_has_files", f"Lidarr album {self.lidarr_album_id} already has files "
                                                          "and this release's tracklist is unknown, so which "
                                                          "recordings are missing cannot be told; nothing was "
                                                          "downloaded.")
            return
        on_disk = [t for t in wanted if _s(t.get("mb_trackid")).strip().lower() in held]
        if not on_disk:
            on_disk = self._lidarr_equivalent_tracks(wanted)
        if not on_disk:
            return
        rest = [t for t in wanted if t not in on_disk]
        titles = ", ".join(_s(t.get("title")) or _s(t.get("mb_trackid")) for t in on_disk[:10])
        self.log.append(f"[coordination] Lidarr album {self.lidarr_album_id} already has {len(on_disk)} of the "
                        f"{len(wanted)} wanted recording(s) on disk ({titles}); they are not downloaded. Add "
                        "them with Tag+Import from disk.")
        if not rest:
            raise DownloadRefused("lidarr_has_files", f"Lidarr album {self.lidarr_album_id} already has every "
                                                      "wanted recording on disk; nothing was downloaded.")
        self.job_wanted_tracks = rest

    def _lidarr_equivalent_tracks(self, wanted: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """QA N1 on #1050: Lidarr holds files, but none of its recording ids
        is wanted. MusicBrainz can hold unmerged duplicate recordings, so its
        files may be the same songs under other ids. The equivalent-recording
        rule (owner 2026-12-26) decides per wanted track with a recording id,
        one held file per wanted track: the same normalized title, no version
        marker on either recording (title or MusicBrainz disambiguation), and
        lengths within DURATION_MATCH_SECONDS when both are known, means
        Lidarr has it. Lidarr gives no disambiguation, so its held
        recordings' come from the MusicBrainz tracklist of Lidarr's monitored
        release (one cached read); when that cannot be read, or an id is on
        neither tracklist, the pair is not equivalent and the track
        downloads (QA #1055 B1/N1). A
        held file without a title cannot be compared: refuse."""
        candidates = [t for t in wanted if _MB_UUID_RE.match(_s(t.get("mb_trackid")).strip().lower())]
        if not candidates:
            return []
        files = [(normalize_title(f.get("title")), f) for f in self.lidarr_on_disk_tracks]
        if any(not title for title, _ in files):
            raise DownloadRefused("lidarr_has_files", f"Lidarr album {self.lidarr_album_id} already has files "
                                                      "under other MusicBrainz recording ids, and one has no "
                                                      "title to compare; nothing was downloaded. Add Lidarr's "
                                                      "files with Tag+Import from disk.")
        lidarr_mb = (_fetch_mb_release_tracklist(self.lidarr_release_id, self.log)
                     if self.lidarr_release_id else {})
        if not lidarr_mb.get("ok"):
            self.log.append(f"[coordination] Lidarr album {self.lidarr_album_id}: the MusicBrainz tracklist of its "
                            "release could not be read, so its files are compared by recording id only.")
            return []
        # A row without the key (a tracklist cached before it carried one) is unknown: not equivalent.
        held_disambiguation = {_s(t.get("mb_trackid")).lower(): (_s(t["disambiguation"]) if "disambiguation" in t
                                                                  else None)
                               for t in lidarr_mb.get("tracks") or []}
        # The wanted side's from the resolved release's MusicBrainz tracklist.
        wanted_disambiguation = {_s(t.get("mb_trackid")).lower(): (_s(t["disambiguation"]) if "disambiguation" in t
                                                                    else None)
                                 for t in self.release_tracks or []}

        def unmarked(title: Any, disambiguation: Optional[str]) -> bool:
            return disambiguation is not None and not recording_version_markers(_s(title), disambiguation)

        def seconds(row: Dict[str, Any]) -> float:
            return int(row.get("duration_ms") or 0) / 1000

        free = [(title, f) for title, f in files
                if unmarked(f.get("title"), held_disambiguation.get(_s(f.get("recording_id")).lower()))]
        out = []
        for t in candidates:
            rid = _s(t.get("mb_trackid")).strip().lower()
            if not unmarked(t.get("title"), wanted_disambiguation.get(rid)):  # unknown: downloads
                continue
            match = next((pair for pair in free if pair[0] == normalize_title(t.get("title"))
                          and not (seconds(t) and seconds(pair[1])
                                   and abs(seconds(t) - seconds(pair[1])) > DURATION_MATCH_SECONDS)), None)
            if match:
                free.remove(match)  # one held file stands for one wanted track
                out.append(t)
        if out:
            self.log.append(f"[coordination] Lidarr album {self.lidarr_album_id} holds none of the wanted "
                            f"recording ids, but {len(out)} of its files are the same song (equal title and "
                            "length, no version marker) under another MusicBrainz recording id.")
        return out

    def _replacement_items_gate(self, existing: int) -> None:
        """A format replacement (round 11, QA F4): under the lock, the tracks
        it replaces must still be on the album. Named items are read one by
        one; without names the album's tracks are read strictly. Unreadable
        or gone fails closed."""
        req = self.req
        if not (req.replace_existing and self.job_wanted_tracks):
            return
        ids = [int(i) for i in (req.replace_existing_item_ids or [])]
        try:
            if not ids:
                _wanted_tracks_not_in_album(existing, self.resolved_mbid, self.job_wanted_tracks, self.log,
                                            strict=True)
                return
            items = [beets_adapter.get_item_strict(i) for i in ids]
        except Exception as exc:
            raise DownloadRefused("tracks_unreadable", f"The tracks of album {existing} could not be read right "
                                                       "before the download; nothing was downloaded.") from exc
        gone = [i for i, item in zip(ids, items)
                if not isinstance(item, dict) or int(item.get("album_id") or 0) != existing]
        if gone:
            raise DownloadRefused("items_gone", f"Item(s) {gone} chosen for replacement are no longer on album "
                                                f"{existing}; nothing was downloaded.")

    def _existing_album_gate(self, existing: int, group: str) -> None:
        """Invariant I for a recovery or replacement of album ``existing``:
        raise (nothing downloads) unless the album is still there, still in
        ``group`` (its own valid group id says so, or the strict group lookup
        returns it; round 10), and the only album of that group."""
        try:
            album = beets_adapter.get_album_strict(existing)
            ids = {_acq_positive_album_id(a) for a in beets_adapter.find_albums_by_releasegroupid_strict(group)}
        except Exception as exc:
            raise DownloadRefused("library_unavailable", "The library could not be read right before the "
                                                         "download; nothing was downloaded.") from exc
        if album is None:
            raise DownloadRefused("album_gone", f"Album {existing} is no longer in the library; nothing was "
                                                "downloaded.")
        album_group = _s(album.get("mb_releasegroupid")).strip().lower()
        if _MB_UUID_RE.match(album_group) and album_group != group:
            raise DownloadRefused("album_regrouped", f"Album {existing} now belongs to release group "
                                                     f"{album_group}, not {group}; nothing was downloaded.")
        if album_group != group and existing not in ids:
            raise DownloadRefused("identity_unproven", f"Album {existing} cannot be confirmed as part of release "
                                                       f"group {group}; nothing was downloaded.")
        others = sorted(ids - {existing})
        if others:
            raise DownloadRefused("group_conflict", f"Another album of this release group is now in the library "
                                                    f"(album {others[0]}); nothing was downloaded. Check the "
                                                    "library before downloading again.")

    def _execute_resolved(self) -> Dict[str, Any]:
        present = self._library_gate()
        if present is not None:
            return present
        self._coordination_gate()
        already_complete = self._reconcile_existing_album()
        if already_complete is not None:
            return already_complete
        self.expected_download_count = (
            len(self.job_wanted_tracks) if self.job_wanted_tracks else self.effective_track_count)

        req = self.req
        if req.method == "slskd" and not slskd_configured():
            self.log.append(f"[slskd] Skipped: {SLSKD_NOT_CONFIGURED}; going straight to direct sources.")
            return self._try_direct_sources_after_slskd(RuntimeError(SLSKD_NOT_CONFIGURED))

        download_result: Dict[str, Any]
        if req.method == "slskd":
            # ── Soulseek via slskd ───────────────────────────────────────────
            if self.job_wanted_tracks:
                self.log.append(
                    f"[import] SLSKD batch mode: {len(self.job_wanted_tracks)} "
                    "requested missing track(s) will be queued together"
                )
            else:
                self.log.append("[import] SLSKD batch mode: album tracks will be queued together")
            if req.auto_import:
                return self._slskd_import_candidates()
            try:
                dl = self._download_slskd_selection(self.job_wanted_tracks, self.expected_download_count)
            except Exception as ex:
                return self._try_direct_sources_after_slskd(ex)
            download_result = {"aldir": dl["aldir"], "method": "slskd",
                               "files": len(dl["files"]), "mb_albumid": self.resolved_mbid}
        else:
            # ── Direct non-SLSKD source ──────────────────────────────────────
            download_result = self._download_ytdlp_selection(direct_method=req.method)

        if not req.auto_import:
            return self._finish_without_import(download_result)

        aldir = download_result["aldir"]
        download_result["mb_albumid"] = self.resolved_mbid
        download_result.update(self._import_downloaded_album(aldir))
        return download_result

    # ── recovery carrier ─────────────────────────────────────────────────────

    def _recovery_resume_short_circuit(self) -> Optional[Dict[str, Any]]:
        """F7: resume the one guarded recovery workflow from its last durable
        checkpoint instead of restarting from scratch or splitting jobs. When
        the carrier already reached IMPORTED (the verified track is on the
        album) a resume must NOT re-download or re-import -- the carrier CAS
        claim + merge precheck would already refuse that, but here we skip it
        entirely and only run the best-effort Plex tail (idempotent if it
        already ran). Returns a terminal result dict to short-circuit the job,
        or None to run the normal download/import flow."""
        req, log = self.req, self.log
        if not (req.is_recovery and req.recovery_carrier_id):
            return None
        try:
            resumed = (recovery_carrier.get_carrier(req.recovery_carrier_id)
                       or recovery_carrier.load_for_job(req.job_id))
        except Exception as ex:
            # QA-3: a resume whose carrier read FAILED must not silently fall
            # through to a full re-download/re-import of a recovery that may
            # already be complete. Surface it as a retryable error instead of
            # redoing/resetting -- but only for an actual resume (an honored
            # incoming id); a fresh recovery has no prior state to protect.
            if req.resume_carrier_id:
                log.append("[recovery] Could not read carrier to resume "
                           f"({type(ex).__name__}); not re-running -- retry later.")
                return {"ok": False, "error": "recovery_carrier_unreadable",
                        "retryable": True,
                        "existing_album_id": req.existing_album_id,
                        "recovery_carrier_id": req.recovery_carrier_id}
            return None
        self.prior_carrier = resumed  # #548: read once, also for the running-import check
        # QA-2: only short-circuit as already-done when the stored carrier is
        # THIS request's recovery (same album + Release Group) AND covers the
        # requested track(s). A stale/mismatched completed carrier must not
        # return a false "imported" success for a different recovery.
        if not (_acq_carrier_identity_matches(req, resumed) and _acq_requested_tracks_covered(req, resumed)):
            return None
        cp = _s((resumed or {}).get("checkpoint"))
        if not resumed or cp not in ("IMPORTED", "PLEX_SYNCED"):
            return None
        log.append(f"[recovery] Resuming workflow at checkpoint {cp}; the verified "
                   "track is already imported -- not re-downloading or re-importing.")
        if cp == "IMPORTED":
            _recovery_plex_sync_leg(resumed, log)
        return {
            "imported": True,
            "resumed": True,
            "existing_album_id": req.existing_album_id,
            "recovery_carrier_id": req.recovery_carrier_id,
            "checkpoint": _s((recovery_carrier.get_carrier(req.recovery_carrier_id) or {}).get("checkpoint")) or cp,
        }

    def _recovery_provenance_payload(self, folder_path: str) -> Optional[Dict[str, Any]]:
        """Additive durable provenance (requirement 2) for the carrier
        ``source`` dict, computed from the landed download ``folder_path``.
        The discovery query/provider was recorded at create; this adds the
        CHOSEN-result reference (resolved MB release + method + staged folder)
        and the per-file source of what was actually delivered. Returned as a
        ``payload_extra`` fragment so it merges onto an EXISTING carrier
        advance (no extra lifecycle transition / checkpoint). Records no
        secret or token. Returns None off the recovery path or when the
        carrier cannot be read."""
        req = self.req
        if not req.recovery_carrier_id or not _s(folder_path).strip():
            return None
        try:
            carrier = recovery_carrier.get_carrier(req.recovery_carrier_id)
        except Exception:
            carrier = None
        if not carrier:
            return None
        src = dict(carrier.get("source") or {})
        src["result"] = {
            "provider": req.method,
            "mb_release": _s(self.resolved_mbid),
            "mb_releasegroupid": _s(carrier.get("mb_releasegroupid")),
            "staged_folder": _s(folder_path),
        }
        try:
            files = sorted(
                p.name for p in Path(folder_path).rglob("*")
                if p.is_file() and p.suffix.lower() in AUDIO_EXT)
        except OSError:
            files = []
        if files:
            src["per_file"] = [{"name": n, "source": req.method} for n in files]
        return {"source": src}

    def _recovery_bind_folder(self, folder_path: str) -> None:
        """Bind the staged download folder to the recovery carrier so
        load_for_folder() resolves the album identity (AI-batch scan,
        pending-review, preflight). Best-effort: a store failure never
        breaks the download/import."""
        if not self.req.recovery_carrier_id or not _s(folder_path).strip():
            return
        try:
            recovery_carrier.bind_staged_folder(self.req.recovery_carrier_id, folder_path)
        except Exception as ex:
            self.log.append(f"  [recovery] WARN could not bind staged folder: {type(ex).__name__}")

    def _recovery_note_import_job(self, job_id: str) -> None:
        """#548: remember the import job reading the deterministic staging
        folder, so a retry does not restage over it while it runs."""
        if not self.req.recovery_carrier_id:
            return
        problem = "carrier not found"
        for _attempt in range(2):  # one retry on a concurrent carrier write
            try:
                if recovery_carrier.note_active_import_job(self.req.recovery_carrier_id, job_id) is not None:
                    return
                break
            except Exception as ex:
                problem = type(ex).__name__
        # Not fatal: _recovery_refuse_while_import_runs also finds the job by
        # its staging path, so a retry is still held off.
        self.log.append(f"  [recovery] WARN could not record import job {job_id} on the carrier: {problem}")

    def _recovery_refuse_while_import_runs(self) -> None:
        """#548: an earlier attempt's import job may still be reading the
        deterministic staging folder this retry would restage over (an
        ImportStillRunning outcome). Refuse while any running job works on a
        path carrying this recovery's ``rec-<hex>`` prefix, or is the import job
        noted on the carrier. The path check does not depend on the carrier, so
        it also holds when the carrier read failed or the note was not written.
        If the running jobs cannot be listed, refuse (fail closed)."""
        prefix = _s(self.req.recovery_stage_prefix).strip()
        if not prefix:
            return
        carrier = self.prior_carrier or {}
        noted = (_s(carrier.get("active_import_job_id")).strip()
                 if _s(carrier.get("carrier_id")) == _s(self.req.recovery_carrier_id) else "")
        try:
            running = [j for j in jobs.all() if getattr(j, "status", "") == "running"]
        except Exception as ex:
            raise RuntimeError(
                "Could not check whether an earlier import job is still using the staged files "
                f"({type(ex).__name__}); retry the download later.") from ex
        for job in running:
            meta = getattr(job, "metadata", None) or {}
            if (noted and job.job_id == noted) or any(
                    prefix in _s(meta.get(key)) for key in ("aldir", "path")):
                raise RuntimeError(
                    f"Import job {job.job_id} from an earlier attempt is still running on the staged files. "
                    "Wait for it to finish in Jobs, then retry the download.")

    def _recovery_advance(self, state: str, checkpoint: str, *,
                          source_folder: str = "",
                          extra: Optional[Dict[str, Any]] = None) -> None:
        """Advance the recovery carrier as the download progresses
        (CREATED->DOWNLOADED->STAGED) so the single guarded recovery
        workflow can resume from the last checkpoint. When ``source_folder``
        is given, the additive result/per-file provenance is merged onto the
        SAME transition (no separate write). Best-effort: a store failure
        never breaks the download/import."""
        if not self.req.recovery_carrier_id:
            return
        payload_extra = (self._recovery_provenance_payload(source_folder)
                         if source_folder else None)
        if extra:
            payload_extra = {**(payload_extra or {}), **extra}
        try:
            recovery_carrier.advance_state(
                self.req.recovery_carrier_id, state, checkpoint=checkpoint,
                payload_extra=payload_extra)
        except Exception as ex:
            self.log.append(
                f"  [recovery] WARN could not advance carrier to {checkpoint}: "
                f"{type(ex).__name__}")

    def _recovery_create_carrier(self) -> None:
        """Create the carrier once identity is resolved (stage 5). Canonical
        mb_releasegroupid required; the Release is supporting. Best-effort.

        Finding A: create_carrier is an unconditional upsert that RESETS an
        existing row's checkpoint->CREATED and verification_evidence->{}. A
        legitimately-resumed carrier already holds those durable values, so
        never create OVER an existing carrier -- only mint a brand-new one.
        A mismatching incoming id was already rejected upstream, so the id
        here is either this recovery's own existing carrier (skip, resume via
        the non-resetting advance_state CAS) or a fresh uuid (create)."""
        req, log = self.req, self.log
        if not req.recovery_carrier_id:
            return
        rgid = _s(self.resolved_release_group_id or req.requested_rgid).strip()
        if not rgid or not self.job_wanted_tracks:
            return
        try:
            if recovery_carrier.get_carrier(req.recovery_carrier_id) is not None:
                return
        except Exception as ex:
            # F3: fail CLOSED. A transient carrier-read error must NOT fall
            # through to create_carrier's unconditional upsert, which RESETS
            # an existing row's checkpoint->CREATED and verification_evidence
            # ->{} -- re-opening the Finding-A clobber under a read error.
            # Skip creation this pass; advance_state (non-resetting CAS)
            # resumes the row on a later leg.
            log.append("  [recovery] WARN carrier read failed; not creating "
                       f"over a possibly-existing row: {type(ex).__name__}")
            return
        try:
            recovery_carrier.create_carrier(
                carrier_id=req.recovery_carrier_id,
                existing_album_id=req.existing_album_id,
                mb_releasegroupid=rgid,
                release_id=_s(self.resolved_mbid),
                destination_album_path=_s(_album_folder_for_album_id(req.existing_album_id) or ""),
                wanted_tracks=self.job_wanted_tracks,
                # Recording-level evidence the verifier (music-identity) needs
                # to prove a downloaded file IS the expected track. Sourced
                # from the missing-track queue (already reconciled against MB
                # completeness by _wanted_tracks_not_in_album). mb_trackid is
                # the MB recording id; duration is the MB length in ms.
                expected_tracks=[
                    {
                        "recording_id": t.get("mb_trackid"),
                        "track": t.get("track"),
                        "disc": t.get("disc"),
                        "duration": t.get("duration_ms"),
                        "title": t.get("title"),
                    }
                    for t in self.job_wanted_tracks
                ],
                # Durable discovery + search provenance (requirement 2): the
                # provider/method and the discovery QUERY the recovery was
                # launched from. The chosen-result reference and per-file
                # source are added after the download lands (see
                # ``_recovery_provenance_payload``). Additive to the carrier
                # ``source`` dict; no secret/token is recorded here.
                source={
                    "method": req.method,
                    "provider": req.method,
                    "provenance": "download-import",
                    "discovery_query": {
                        "artist": req.artist,
                        "album": req.album,
                        "year": req.year,
                        "mb_releasegroupid": rgid,
                        "release_id": _s(self.resolved_mbid),
                        "tracks": [
                            {"title": _s(t.get("title")),
                             "track": t.get("track"),
                             "disc": t.get("disc")}
                            for t in self.job_wanted_tracks
                        ],
                    },
                },
                origin_job_id=req.job_id,
                state="downloading",
            )
        except Exception as ex:
            log.append(f"  [recovery] WARN could not create recovery carrier: {type(ex).__name__}")

    # ── release and existing album ───────────────────────────────────────────

    def _resolve_release(self) -> None:
        req, log = self.req, self.log
        supplied_mbid_match = re.search(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            req.mb_albumid,
            re.I,
        )
        supplied_mbid = supplied_mbid_match.group(0).lower() if supplied_mbid_match else ""
        self.release_group_requested = "release-group" in _s(req.mb_albumid).casefold()
        if not (req.auto_import or req.mb_albumid):
            return
        log.append("[import] Resolving MusicBrainz release before download…")
        self.resolved_mbid = _resolve_album_release_for_import(
            req.mb_albumid, req.artist, req.album, req.year, req.track_count, log)
        if self.resolved_mbid:
            if supplied_mbid and supplied_mbid != _s(self.resolved_mbid).strip().lower():
                # Resolution stayed inside the supplied ID's Release Group;
                # that group is read from the resolved Release below.
                self.release_group_requested = True
            mb_release = _fetch_mb_release_tracklist(self.resolved_mbid, log)
            self.release_tracks = list(mb_release.get("tracks") or []) if mb_release.get("ok") else []
            self.release_is_live = bool(mb_release.get("ok")) and "live" in {
                _s(t).strip().casefold() for t in (mb_release.get("release_group_secondary_types") or [])}
            mb_tracks = len(mb_release.get("tracks") or []) if mb_release.get("ok") else 0
            if mb_release.get("release_group"):
                self.resolved_release_group_id = _s(mb_release.get("release_group")).strip().lower()
            if mb_tracks and (not self.effective_track_count or self.effective_track_count != mb_tracks):
                log.append(f"  MusicBrainz track count: {mb_tracks}")
                self.effective_track_count = mb_tracks
        elif req.auto_import:
            raise DownloadRefused("identity_unproven", "Could not resolve a MusicBrainz release ID before download")

    def _reconcile_existing_album(self) -> Optional[Dict[str, Any]]:
        """Narrow the wanted tracks to what the existing album still lacks; the
        job's final result when nothing is left to download, else None."""
        req, log = self.req, self.log
        if not (req.existing_album_id and self.resolved_mbid):
            self._skip_recordings_lidarr_has()
            return None
        if req.replace_existing and self.job_wanted_tracks:
            log.append(
                f"[import] Replacement mode: {len(self.job_wanted_tracks)} track(s) "
                f"will be downloaded for existing album_id {req.existing_album_id}"
            )
        else:
            try:
                # Strict: an unread album must not download (#889 review round 9).
                self.job_wanted_tracks = _wanted_tracks_not_in_album(
                    req.existing_album_id, self.resolved_mbid, self.job_wanted_tracks, log, strict=True)
            except Exception as exc:
                raise DownloadRefused("tracks_unreadable", f"The tracks of album {req.existing_album_id} could "
                                                           "not be read right before the download; nothing was "
                                                           "downloaded.") from exc
            self._skip_recordings_lidarr_has()
        if self.job_wanted_tracks:
            log.append(
                f"[import] Missing-track mode: {len(self.job_wanted_tracks)} track(s) "
                f"will be downloaded for existing album_id {req.existing_album_id}"
            )
            self._recovery_create_carrier()
            return None
        if self._requested_tracks_on_release():
            # Read strictly just now and nothing requested is missing: the
            # tracks are present. Done, and nothing for Review (QA F6).
            log.append(f"[import] Every requested track is in the library now (album {req.existing_album_id}); "
                       "nothing to download")
            return {"aldir": "", "method": req.method, "files": 0, "mb_albumid": self.resolved_mbid,
                    "imported": True, "already_complete": True, "existing_album_id": req.existing_album_id}
        review_reason = (
            "Requested missing track(s) are not missing for the selected "
            "MusicBrainz release. Verify the release edition before downloading."
        )
        log.append(
            "[import] No requested tracks are still missing for this selected "
            "MusicBrainz release; skipping download"
        )
        album_folder = _album_folder_for_album_id(req.existing_album_id)
        if not (album_folder and self._queue_requested_tracks_for_review(album_folder, review_reason)):
            # Not proven present and not handed to Review: never "already in
            # your library" (#889 round 12, N4).
            raise DownloadRefused("review_unavailable", "The requested track(s) are not on the selected release and "
                                                        "could not be queued for Review; nothing was downloaded.")
        # A decision is pending in Review: a distinct outcome, not "already
        # complete" (#889 round 12, N4).
        return {"aldir": "", "method": req.method, "files": 0, "mb_albumid": self.resolved_mbid,
                "imported": False, "already_complete": False, "queued_for_review": True,
                "reason_code": "queued_for_review", "existing_album_id": req.existing_album_id}

    def _requested_tracks_on_release(self) -> bool:
        """Every requested track is a track of the resolved release (by
        recording id, or disc and position), so "not missing" means present.
        A request with no tracks needs only a readable release. Anything else
        (another edition's track) still goes to Review."""
        release = [t for t in self.release_tracks if isinstance(t, dict)]
        if not release:
            return False
        ids = {_s(t.get("mb_trackid")).strip().lower() for t in release} - {""}
        slots = {(int(t.get("disc") or 1), int(t.get("track") or 0)) for t in release}
        for want in _normalise_wanted_tracks(self.req.wanted_tracks):
            rid = _s(want.get("mb_trackid")).strip().lower()
            slot = (int(want.get("disc") or 1), int(want.get("track") or 0))
            if not ((rid and rid in ids) or (slot[1] and slot in slots)):
                return False
        return True

    def _queue_requested_tracks_for_review(self, album_folder: str, review_reason: str) -> bool:
        """True when the Review entry was queued."""
        req, log = self.req, self.log
        resolved_mbid = self.resolved_mbid
        try:
            comp = _album_mb_completeness(req.existing_album_id, resolved_mbid, log)
        except Exception:
            comp = {}
        requested = _normalise_wanted_tracks(req.wanted_tracks)
        currently_missing = _normalise_wanted_tracks((comp or {}).get("missing") or [])
        suggestion = {
            "albumartist": req.artist,
            "album": req.album,
            "year": req.year,
            "mb_albumid": resolved_mbid,
            "mb_url": f"https://musicbrainz.org/release/{resolved_mbid}",
            "mb_valid": bool(_MB_UUID_RE.match(_s(resolved_mbid).strip().lower())),
            "confidence": "low",
            "reason": review_reason,
        }
        evidence = _ai_match_evidence_packet(
            "missing_track",
            folder_path=album_folder,
            suggestion=suggestion,
            folder_evidence=_build_folder_evidence(album_folder),
            preflight=_folder_release_preflight(
                album_folder,
                resolved_mbid,
                existing_album_id=req.existing_album_id,
                log=None,
            ),
            wanted_tracks=requested,
            reason=review_reason,
        )
        evidence["requested_tracks"] = requested
        evidence["currently_missing_tracks"] = currently_missing
        if _queue_folder_for_manual_review(
            album_folder,
            suggestion,
            review_reason,
            log,
            allow_existing=True,
            evidence=evidence,
        ):
            self.report("awaiting_review", wait_reason="Queued for Review")
            log.append(
                "[import] Queued existing album for Review with requested-track evidence."
            )
            return True
        return False

    def _maybe_switch_release_for_slskd_candidate(self, candidate_dir: str,
                                                  candidate_count: int) -> int:
        log = self.log
        if (
            self.job_wanted_tracks
            or not self.release_group_requested
            or not self.resolved_release_group_id
            or not candidate_count
            or candidate_count == self.effective_track_count
        ):
            return 0
        if self.effective_track_count:
            min_viable = max(1, min(self.effective_track_count, int(self.effective_track_count * 0.70)))
            if candidate_count < min_viable:
                return 0
        replacement = _resolve_release_group_to_release(
            self.resolved_release_group_id,
            log,
            year=self.req.year,
            track_count=candidate_count,
        )
        replacement = _s(replacement).strip().lower()
        if not replacement or replacement == _s(self.resolved_mbid).strip().lower():
            return 0
        replacement_mb = _fetch_mb_release_tracklist(replacement, log)
        replacement_count = len(replacement_mb.get("tracks") or []) if replacement_mb.get("ok") else 0
        if replacement_count != candidate_count:
            log.append(
                "  [slskd] Same-release-group candidate did not match downloaded "
                f"file count: MB has {replacement_count or '?'} track(s), "
                f"download has {candidate_count}."
            )
            return 0
        preflight = _folder_release_preflight(
            candidate_dir,
            replacement,
            existing_album_id=self.req.existing_album_id,
            log=None,
        )
        if not preflight.get("ok"):
            log.append(
                "  [slskd] Same-release-group candidate rejected by downloaded "
                f"folder tracklist: {preflight.get('matches', 0)}/"
                f"{preflight.get('expected', 0)} track(s) matched."
            )
            return 0
        old_mbid = _s(self.resolved_mbid).strip().lower()
        old_count = int(self.effective_track_count or 0)
        self.resolved_mbid = replacement
        self.effective_track_count = replacement_count
        self.expected_download_count = replacement_count
        log.append(
            "  [slskd] Downloaded folder has "
            f"{candidate_count} file(s); switched MusicBrainz release within "
            f"release-group {self.resolved_release_group_id}: "
            f"{old_mbid or '?'} ({old_count or '?'} tracks) -> "
            f"{replacement} ({replacement_count} tracks)."
        )
        return replacement_count

    # ── import ───────────────────────────────────────────────────────────────

    def _import_downloaded_album(
        self,
        import_dir: str,
        import_wanted_tracks: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        req, log = self.req, self.log
        if not self.resolved_mbid:
            raise RuntimeError("Could not resolve a MusicBrainz release ID for import")
        # Spine: bind the staged folder so a Review hand-off from the
        # reimport-disk child job carries the recovery identity, and record
        # that the files landed in it (DOWNLOADED = folder bound).
        self._recovery_bind_folder(import_dir)
        # Each attempt starts with no equivalence evidence: a retry must never
        # show the previous attempt's files on the Review card.
        self._recovery_advance("downloaded", "DOWNLOADED", source_folder=import_dir,
                               extra={"identity_equivalence": []})
        self.report("validating", wait_reason="")
        active_wanted_tracks = (
            _normalise_wanted_tracks(import_wanted_tracks)
            if import_wanted_tracks is not None
            else self.job_wanted_tracks
        )
        undelivered: List[Dict[str, Any]] = []
        deferred_slot_paths: List[str] = []
        had_wanted_tracks = bool(active_wanted_tracks)
        if active_wanted_tracks:
            # Only fingerprint-accepted tracks import inline; the rest stay
            # missing. A genuine AcoustID NO_RESULT / UNAVAILABLE file is kept
            # staged (not deleted) for the slot-gate advancer (ARCH-030 C1).
            active_wanted_tracks, undelivered, deferred_slot_paths = (
                _validate_wanted_download_identity_before_import(
                    import_dir,
                    active_wanted_tracks,
                    log,
                    fallback_artist=req.forced_albumartist or req.artist,
                ))
        if active_wanted_tracks and deferred_slot_paths:
            held = self._separate_deferred_files(import_dir, deferred_slot_paths, undelivered)
            if held is not None:
                return held
        _validate_import_source_audio(import_dir, log, reject_downloads=True)
        # Verified audio is staged and ready for Beets (STAGED). Later
        # checkpoints (VERIFIED/IMPORTED/PLEX_SYNCED) are advanced by the
        # downstream import/verify/Plex owners.
        equivalences = [t["identity_equivalence"] for t in [*(active_wanted_tracks or []), *undelivered]
                        if isinstance(t.get("identity_equivalence"), dict)]
        self._recovery_advance("downloaded", "STAGED",
                               extra={"identity_equivalence": equivalences})
        if had_wanted_tracks and not active_wanted_tracks:
            # ARCH-030 C1: every requested-track file returned a genuine
            # AcoustID NO_RESULT / UNAVAILABLE and was LEFT staged (not
            # deleted). Do NOT run the inline Beets import on unverified
            # audio -- leave the carrier STAGED (an advancer state) so the
            # DETERMINISTIC_METADATA_SLOT advancer gate, the sole auto-insert
            # authority, decides accept-vs-review on the staged folder
            # downstream. (An empty active_wanted_tracks only reaches here
            # when files were deferred: the validator fails closed and raises
            # when nothing verified AND nothing was deferred.)
            log.append(
                f"[import] No downloaded file fingerprint-accepted; "
                f"{len(undelivered)} requested track(s) left staged in "
                f"{import_dir} for track verification."
            )
            return self._deferred_result(import_dir, undelivered)
        return self._run_import_job(import_dir, active_wanted_tracks, undelivered)

    def _separate_deferred_files(self, import_dir: str, deferred_slot_paths: List[str],
                                 undelivered: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Move deferred files out of a mixed batch; the import's result when
        they could not all be moved, else None."""
        # ARCH-030 B2: a MIXED batch (>=1 verified + >=1 deferred). The
        # deferred NO_RESULT/UNAVAILABLE files are still physically in
        # import_dir; the inline Beets import below runs on the WHOLE
        # folder, so they would ride into autotag and bypass the slot gate
        # ("no track bypasses identity verification", req-5). Separate them
        # out to a carrier-bound slot-gate folder so only verified audio
        # imports inline; the deferred files reach the slot gate only.
        slot_dir, separation_complete = _separate_deferred_slot_files(
            import_dir, deferred_slot_paths, self.log)
        if not separation_complete:
            # ARCH-030 F8: fail CLOSED. At least one deferred
            # NO_RESULT/UNAVAILABLE file could not be moved out of
            # import_dir (collision / symlink refusal / I/O). Running the
            # inline Beets import now would let that leftover UNVERIFIED
            # file ride into autotag and bypass the slot gate (req-5:
            # "no track bypasses identity verification"); a later
            # import-validation raise would then delete the whole folder
            # and destroy the RETAINED acquisition (B3: retain, never
            # delete). So do NOT inline-import and do NOT delete -- keep
            # the carrier bound to import_dir and leave it STAGED for the
            # metadata-slot recovery gate to verify downstream.
            self._recovery_advance("downloaded", "STAGED")
            self.log.append(
                "[import] ARCH-030 F8: deferred-file separation incomplete; "
                f"leaving the whole carrier staged in {import_dir} for the "
                "metadata-slot recovery gate (no inline import, retained "
                "audio not deleted).")
            return self._deferred_result(import_dir, undelivered)
        if slot_dir:
            self._recovery_bind_folder(slot_dir)
            if not self.req.recovery_carrier_id and not self._queue_deferred_for_review(slot_dir):
                self.log.append("[import] WARN the unverified file(s) could not be queued for Review; "
                                f"they stay in {slot_dir} and are still missing from the album.")
        return None

    def _deferred_result(self, folder: str, undelivered: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Result for a download whose files all stayed staged unverified.

        With a recovery carrier the advancer re-verifies the folder and moves
        the carrier to review (ARCH-030). Without one nothing ever looks at the
        folder again and the orphan sweep deletes it, so queue it for Review
        (the sweep keeps folders that have a Review row). Nothing imports."""
        base = {"imported": False, "existing_album_id": self.req.existing_album_id,
                "missing_track_count": len(undelivered), "undelivered_tracks": undelivered}
        if self.req.recovery_carrier_id:
            self.log.append("[import] The unverified file(s) wait for the recovery re-check.")
            return {**base, "staged_for_slot_gate": True}
        if self._queue_deferred_for_review(folder):
            return {**base, "queued_for_review": True, "reason_code": "queued_for_review"}
        # The file was downloaded and is still staged: say so (not "nothing
        # was downloaded"), and keep the staging sweep off it for a retry.
        if not recovery_service.mark_staging_folder_kept(folder):
            self.log.append(f"[import] WARN could not mark {folder} as kept; the staging cleanup may remove it.")
        return {**base, "ok": False, "error": "review_handoff_failed_kept"}

    def _queue_deferred_for_review(self, folder: str) -> bool:
        """Queue unverified requested-track files (no recovery carrier) for a
        Review decision. True when the Review row was written."""
        req = self.req
        reason = ("The downloaded file could not be fingerprint-verified as the requested "
                  "MusicBrainz recording; listen and confirm it in Review before importing.")
        # Identity hints only: the store moves mb_albumid to rejected_mb_albumid
        # and sets mb_valid False, so nothing here can be auto-accepted. The
        # album id makes an approved import add the track to that album.
        suggestion = {"albumartist": req.artist, "album": req.album, "year": req.year,
                      "mb_albumid": self.resolved_mbid,
                      "hint_mb_releasegroupid": _s(self.locked_release_group or req.requested_rgid),
                      "missing_track_review": True}
        try:
            queued = bool(_queue_folder_for_manual_review(
                folder, suggestion, reason, self.log, allow_existing=bool(req.existing_album_id),
                existing_album_id=int(req.existing_album_id or 0)))
        except Exception as ex:
            self.log.append(f"  [import] WARN review hand-off raised: {type(ex).__name__}")
            return False
        if queued:
            self.log.append(f"[import] Unverified requested-track file(s) are waiting in Review: {folder}")
        return queued

    def _run_import_job(self, import_dir: str, active_wanted_tracks: List[Dict[str, Any]],
                        undelivered: List[Dict[str, Any]]) -> Dict[str, Any]:
        req, log = self.req, self.log
        log.append(f"[import] Starting Beets import/tag/move for {import_dir}")
        import_job_id = _start_reimport_disk_job_internal(
            import_dir, self.resolved_mbid, albumartist=req.forced_albumartist,
            existing_album_id=req.existing_album_id,
            wanted_tracks=active_wanted_tracks,
            replace_existing_item_ids=req.replace_existing_item_ids)
        log.append(f"[import] Job {import_job_id} started; waiting for completion...")
        self._recovery_note_import_job(import_job_id)
        self.report("awaiting_import_slot", import_job_id=import_job_id,
                    wait_reason="Waiting for the import slot")

        def _import_progress(child_state: Dict[str, Any]) -> None:
            stage = _s(child_state.get("import_stage"))
            if stage in ("awaiting_import_slot", "importing"):
                self.report(stage, import_job_id=import_job_id,
                            wait_reason="Waiting for the import slot" if stage == "awaiting_import_slot" else "")
        try:
            import_result = _wait_for_child_job(import_job_id, log, self.cancel_event,
                                                prefix="import", timeout=1200, progress=_import_progress)
        except ChildJobFailed as ex:
            if ex.reason_code == AUDIO_INSPECTION_INCOMPLETE:
                # The child's own audio check could not inspect a file: keep
                # the staging folder (no discard, no other source).
                raise AudioInspectionIncomplete(str(ex)) from ex
            if ex.reason_code == CHILD_OUTCOME_UNKNOWN:
                # The import job may still be reading or importing the staged
                # files: deleting them or trying another source is unsafe.
                raise ImportStillRunning(
                    f"Import job {import_job_id} was still running when the wait ended ({ex}). "
                    f"The staging folder {import_dir} was kept; check the job in Jobs and retry "
                    "the download later.") from ex
            raise
        log.append("[import] Complete — files imported, tagged, and moved into the music folder")
        if undelivered:
            log.append(
                f"[import] {len(undelivered)} requested track(s) did not fingerprint-verify "
                "and are still missing: "
                + ", ".join(_wanted_track_label(t) for t in undelivered[:8])
            )
        return {
            "imported": True,
            "import_job_id": import_job_id,
            "import_result": import_result,
            "existing_album_id": req.existing_album_id,
            "missing_track_count": len(active_wanted_tracks),
            "undelivered_tracks": undelivered,
        }

    # ── direct sources ───────────────────────────────────────────────────────

    def _direct_dest_dir(self, selection_tracks: Optional[List[Dict[str, Any]]] = None,
                         direct_method: Optional[str] = None) -> str:
        req = self.req
        source_method = _normalise_download_method(direct_method or req.method, "ytdlp")
        active_tracks = (
            _normalise_wanted_tracks(selection_tracks)
            if selection_tracks is not None
            else self.job_wanted_tracks
        )
        if active_tracks:
            # Step-3: a recovery reuses ONE download folder across retries
            # (the deterministic recovery-identity prefix) instead of a fresh
            # per-attempt timestamp family; a non-recovery keeps the unique
            # timestamp. ``_download_dest_under`` still enforces root
            # containment (#268 S-1) on the resulting predictable name.
            suffix = req.recovery_stage_prefix or str(int(time.time() * 1000))
            source_slug = re.sub(r"[^a-z0-9]+", "", source_method) or "download"
            return str(_download_dest_under(
                req.downloads_root, req.safe_artist,
                direct_download_folder_name(f"{req.safe_album}{req.yr_sfx}", source_slug, suffix),
            ))
        return req.dest_dir

    def _download_ytdlp_selection(
        self,
        selection_tracks: Optional[List[Dict[str, Any]]] = None,
        direct_method: Optional[str] = None,
    ) -> Dict[str, Any]:
        req, log = self.req, self.log
        artist, album, year = req.artist, req.album, req.year
        source_method = _normalise_download_method(direct_method or req.method, "ytdlp")
        active_tracks = (
            _normalise_wanted_tracks(selection_tracks)
            if selection_tracks is not None
            else self.job_wanted_tracks
        )
        yt_dir = self._direct_dest_dir(active_tracks, source_method)
        log.append(f"  Downloading via {_download_method_label(source_method)} → {yt_dir}")
        self.report("transferring", wait_reason=f"Downloading via {_download_method_label(source_method)}",
                    transfer={"files_total": None, "files_done": None})
        if active_tracks:
            if source_method == "spotiflac":
                n = _spotiflac_missing_tracks_download(
                    artist, album, year, yt_dir, log, active_tracks)
            else:
                n = _ytdlp_missing_tracks_download(
                    artist, album, year, yt_dir, log, active_tracks,
                    source=source_method)
        else:
            if source_method == "spotiflac":
                n = _spotiflac_album_download(
                    artist, album, year, yt_dir, log,
                    track_count=self.effective_track_count,
                    mb_albumid=self.resolved_mbid)
            else:
                n = _ytdlp_album_download(
                    artist, album, year, yt_dir, log,
                    track_count=self.effective_track_count,
                    source=source_method)
        return {
            "aldir": yt_dir,
            "method": source_method,
            "files": n,
            "mb_albumid": self.resolved_mbid,
        }

    def _try_direct_sources_after_slskd(self, slskd_error: Exception,
                                        selection_tracks: Optional[List[Dict[str, Any]]] = None,
                                        fallback_from: str = "slskd") -> Dict[str, Any]:
        log = self.log
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise RuntimeError("cancelled")
        active_tracks = (
            _normalise_wanted_tracks(selection_tracks)
            if selection_tracks is not None
            else self.job_wanted_tracks
        )
        if not self.req.try_source_fallback:
            slskd_error.fallback = "off"  # type: ignore[attr-defined]  # read by download_failure_summary
            slskd_error.fallback_labels = [  # type: ignore[attr-defined]
                _download_method_label(m) for m in self.req.source_fallback_methods]
            raise slskd_error
        # ACQ-2: the real slskd reason, in the log and first in the final error.
        slskd_reason = _redact_security_text(slskd_error)
        log.append(f"[slskd] Failed: {slskd_reason}")
        fallback_tracks = active_tracks or None
        fallback_scope = (
            f"{len(active_tracks)} missing track(s)"
            if active_tracks
            else "the full album"
        )
        methods = self._available_fallbacks()
        if not methods:
            unavailable = RuntimeError(
                f"SLSKD failed: {slskd_reason}; no direct-source fallback is available")
            unavailable.fallback = "unavailable"  # type: ignore[attr-defined]
            raise unavailable from slskd_error
        failures: List[str] = []
        fallback_errors: List[BaseException] = []
        log.append(
            f"[fallback] SLSKD could not provide a valid candidate for "
            f"{fallback_scope}; trying direct sources: "
            + ", ".join(_download_method_label(method) for method in methods)
        )
        for fallback_source in methods:
            fallback_result = None
            try:
                log.append(
                    f"[fallback] Trying {_download_method_label(fallback_source)} "
                    f"for {fallback_scope}."
                )
                fallback_result = self._download_ytdlp_selection(
                    fallback_tracks, direct_method=fallback_source)
                fallback_result["fallback_from"] = fallback_from
                fallback_result["slskd_error"] = str(slskd_error)
                if self.req.auto_import:
                    fallback_result.update(
                        self._import_downloaded_album(
                            fallback_result["aldir"], fallback_tracks))
                return fallback_result
            except AudioInspectionIncomplete:
                raise  # files kept for retry; do not delete or try another source
            except Exception as direct_ex:
                fallback_errors.append(direct_ex)
                failures.append(
                    f"{_download_method_label(fallback_source)}: {direct_ex}"
                )
                log.append(
                    f"[fallback] {_download_method_label(fallback_source)} failed: "
                    f"{direct_ex}"
                )
                if fallback_result:
                    _delete_staged_import_folder(
                        fallback_result.get("aldir", ""), log
                    )
                reason_code = import_refusal_reason_code(direct_ex)
                if reason_code == EXISTING_ALBUM_MERGE_FAILED:
                    # #432 B2: imported but not merged; another source
                    # would leave another partial album row.
                    raise RuntimeError(
                        f"Direct-source import stopped: {direct_ex}") from direct_ex
                # #571: as the peer loop (#406), a refusal not about this
                # copy fails every other source the same way.
                if reason_code and not IMPORT_REFUSAL_REASONS.get(reason_code, False):
                    log.append(
                        f"[fallback] Not trying other direct sources: import refused "
                        f"for a reason that is not specific to this copy ({reason_code}).")
                    break
        # The joint is _FALLBACK_SPLIT (download_failure_code splits on it).
        tried = RuntimeError(
            f"SLSKD failed: {slskd_reason}; direct-source fallback also failed: "
            + "; ".join(failures))
        tried.fallback = "tried"  # type: ignore[attr-defined]
        tried.fallback_errors = fallback_errors  # type: ignore[attr-defined]
        tried.fallback_labels = [_download_method_label(m) for m in methods]  # type: ignore[attr-defined]
        raise tried from slskd_error

    def _available_fallbacks(self) -> List[str]:
        # ACQ-5: cheap availability checks, once per job.
        if not self.fallbacks_checked:
            self.fallbacks_checked = True
            for candidate in self.req.source_fallback_methods:
                reason = _direct_source_unavailable_reason(candidate)
                if reason:
                    self.log.append(
                        f"[fallback] Skipped {_download_method_label(candidate)}: {reason}")
                else:
                    self.available_fallbacks.append(candidate)
        return self.available_fallbacks

    # ── slskd ────────────────────────────────────────────────────────────────

    @staticmethod
    def _skip_key(username: str, remote_dir: str) -> tuple:
        return (
            _s(username).strip().lower(),
            _s(remote_dir).replace("\\", "/").strip().lower(),
        )

    def _download_slskd_selection(
        self,
        selection_tracks: List[Dict[str, Any]],
        expected_count: int,
    ) -> Dict[str, Any]:
        req, log, cancel_event = self.req, self.log, self.cancel_event
        if self.release_is_live:  # a "(Live)" file may fill this live release's slots
            selection_tracks = [dict(t, release_live=True) for t in selection_tracks]
        last_slskd_error: Optional[Exception] = None
        for attempt in range(1, _SLSKD_MAX_ATTEMPTS + 1):
            username = ""
            remote_dir = ""
            queued: List[str] = []
            try:
                if attempt > 1:
                    log.append(
                        f"  [slskd] Trying another Soulseek candidate "
                        f"({attempt}/{_SLSKD_MAX_ATTEMPTS})..."
                    )
                self.report("searching", wait_reason=f"Searching Soulseek (attempt {attempt}/{_SLSKD_MAX_ATTEMPTS})",
                            transfer={"files_total": None, "files_done": None})
                username, queued, expected, remote_dir = _slskd_search_and_queue(
                    req.artist, req.album, req.year, log, track_count=self.effective_track_count,
                    wanted_tracks=selection_tracks,
                    skip_candidates=self.slskd_skip_candidates, cancel_event=cancel_event,
                    on_state=self.report_transfer)
                self.report("queued_at_peer", wait_reason="Queued with a Soulseek peer",
                            transfer={"files_total": len(queued), "files_done": 0})
                return self._slskd_collect_candidate(
                    username, queued, expected, remote_dir, selection_tracks, expected_count)
            except Exception as ex:
                last_slskd_error = ex
                # #251: a cancel cleans up the queued candidate, then ends the job.
                cancelled = cancel_event is not None and cancel_event.is_set()
                if username or remote_dir:
                    if queued:
                        log.append("  [slskd] Candidate failed after queueing; cancelling it before retrying.")
                        _slskd_cancel_queued_downloads(username, queued, log)
                        _slskd_cleanup_failed_candidate_files(username, queued, log)
                    self.slskd_skip_candidates.add(self._skip_key(username, remote_dir))
                    if attempt < _SLSKD_MAX_ATTEMPTS and not cancelled:
                        log.append(f"  [slskd] Candidate failed: {ex}")
                        log.append(
                            "  [slskd] Skipping that peer/folder and continuing automatically."
                        )
                        continue
                if cancelled:
                    raise
                if self.slskd_skip_candidates:
                    exhausted = RuntimeError(
                        f"SLSKD could not find a usable candidate after "
                        f"{len(self.slskd_skip_candidates)} failed candidate(s): {ex}")
                    exhausted.failed_candidates = len(self.slskd_skip_candidates)  # type: ignore[attr-defined]
                    raise exhausted from ex
                raise
        raise RuntimeError(
            f"SLSKD could not find a usable candidate after {_SLSKD_MAX_ATTEMPTS} attempts"
            + (f": {last_slskd_error}" if last_slskd_error else "")
        )

    def _slskd_collect_candidate(self, username: str, queued: List[str], expected: Any, remote_dir: str,
                                 selection_tracks: List[Dict[str, Any]], expected_count: int) -> Dict[str, Any]:
        """Wait for one queued candidate and check its files; raises to reject it."""
        req, log, cancel_event = self.req, self.log, self.cancel_event
        matched_tracks = _wanted_tracks_satisfied_by_names(
            queued, selection_tracks)
        download_target_tracks = (
            matched_tracks if selection_tracks and matched_tracks
            else _normalise_wanted_tracks(selection_tracks)
        )
        download_expected_count = (
            len(download_target_tracks)
            if selection_tracks and download_target_tracks
            else expected_count
        )
        aldir, transfer_hints = _slskd_wait_downloads(
            username, queued, log, timeout=600, cancel_event=cancel_event, on_state=self.report_transfer)
        if cancel_event is None:
            time.sleep(3)
        elif cancel_event.wait(3):
            raise RuntimeError("cancelled")
        aldir, afiles = _find_slskd_downloaded_files(
            username, queued, expected or aldir, log,
            artist=req.artist, album=req.album, track_count=download_expected_count,
            transfer_hints=transfer_hints,
            wanted_tracks=download_target_tracks,
            cancel_event=cancel_event)
        if not afiles:
            raise RuntimeError(
                f"No queued Soulseek files found at {aldir} after download; "
                "refusing unrelated fallback folders"
            )
        if (
            not selection_tracks
            and download_expected_count
            and len(afiles) != download_expected_count
        ):
            switched_count = self._maybe_switch_release_for_slskd_candidate(
                aldir,
                len(afiles),
            )
            if switched_count:
                download_expected_count = switched_count
        if download_expected_count:
            required_files = max(1, download_expected_count)
            if len(afiles) < required_files:
                raise RuntimeError(
                    f"Downloaded candidate has only {len(afiles)}/{download_expected_count} "
                    "expected files; refusing incomplete import"
                )
        self.report("validating", transfer={"files_total": len(queued), "files_done": len(afiles)})
        log.append(f"  [slskd] OK {len(afiles)} file(s) in {aldir}")
        log.append(
            "  [slskd] Download phase complete for this candidate; "
            "no additional Soulseek sources will be queued unless "
            "import validation fails."
        )
        return {
            "aldir": aldir,
            "files": afiles,
            "queued": queued,
            "username": username,
            "remote_dir": remote_dir,
            "wanted_tracks": download_target_tracks,
        }

    def _slskd_import_candidates(self) -> Dict[str, Any]:
        """Download and import slskd candidates until one imports, then fill any
        tracks it left behind; direct sources take over when none does."""
        req, log = self.req, self.log
        last_import_error: Optional[Exception] = None
        for import_attempt in range(1, _SLSKD_MAX_ATTEMPTS + 1):
            try:
                dl = self._download_slskd_selection(self.job_wanted_tracks, self.expected_download_count)
            except Exception as ex:
                return self._try_direct_sources_after_slskd(ex)
            aldir = dl["aldir"]
            afiles = dl["files"]
            dl_wanted_tracks = _normalise_wanted_tracks(
                dl.get("wanted_tracks") or self.job_wanted_tracks)
            import_dir = _stage_selected_audio_files(
                aldir, afiles, req.artist, req.album, log,
                target_tracks=dl_wanted_tracks or None,
                stage_prefix=req.recovery_stage_prefix,
            )
            try:
                download_result = {
                    "aldir": import_dir,
                    "method": "slskd",
                    "files": len(afiles),
                    "mb_albumid": self.resolved_mbid,
                    "username": dl.get("username", ""),
                    "remote_dir": dl.get("remote_dir", ""),
                }
                download_result.update(
                    self._import_downloaded_album(import_dir, dl_wanted_tracks))
            except AudioInspectionIncomplete as ex:
                # Files kept for retry; do not discard or try another peer, and
                # keep the orphan sweep off the folder (#548).
                if recovery_service.mark_staging_folder_kept(import_dir):
                    days = recovery_service.KEPT_STAGING_RETENTION_S // 86400
                    log.append(f"  [slskd] Kept {import_dir} for a retry; it is removed after "
                               f"{days} days if nothing imports it.")
                    raise
                log.append(f"  [slskd] WARN could not mark {import_dir} as kept for a retry.")
                raise type(ex)(
                    f"{ex} The staged copies in {import_dir} could not be marked for retention, so the "
                    "staging cleanup may remove them; the original Soulseek downloads stay in place "
                    "and a retry stages them again.") from ex
            except Exception as ex:
                last_import_error = ex
                if not self._slskd_discard_failed_import(dl, import_dir, ex):
                    break
                if import_attempt < _SLSKD_MAX_ATTEMPTS:
                    log.append(
                        "  [slskd] Trying the next peer/folder because the "
                        "downloaded files did not validate."
                    )
                    continue
                break
            return self._slskd_fill_remaining_tracks(download_result, dl_wanted_tracks)
        slskd_error = RuntimeError(
            f"SLSKD could not import a valid candidate after "
            f"{len(self.slskd_skip_candidates)} failed candidate(s)"
            + (f": {last_import_error}" if last_import_error else "")
        )
        return self._try_direct_sources_after_slskd(slskd_error)

    def _slskd_discard_failed_import(self, dl: Dict[str, Any], import_dir: str, ex: Exception) -> bool:
        """Clean up a candidate whose import failed. True when another peer's
        copy could still succeed; raises when no further source may be tried."""
        log = self.log
        username = _s(dl.get("username", ""))
        queued = list(dl.get("queued") or [])
        remote_dir = _s(dl.get("remote_dir", ""))
        log.append(
            "  [slskd] Downloaded candidate failed import validation: "
            f"{ex}"
        )
        if queued:
            log.append(
                "  [slskd] Cleaning failed candidate before trying another source."
            )
            _slskd_cancel_queued_downloads(username, queued, log)
            _slskd_cleanup_failed_candidate_files(username, queued, log)
        _delete_staged_import_folder(import_dir, log)
        if username or remote_dir:
            self.slskd_skip_candidates.add(self._skip_key(username, remote_dir))
        # #406: a refusal that is not about this copy (False in
        # IMPORT_REFUSAL_REASONS) fails every peer the same way.
        reason_code = import_refusal_reason_code(ex)
        if reason_code == EXISTING_ALBUM_MERGE_FAILED:
            # #432 B2 (see #428): the files were imported but not
            # merged; another peer or a direct source would import
            # again and leave another partial album row.
            log.append(
                "  [slskd] Not trying other Soulseek peers or direct sources: "
                "the import into the existing album did not complete "
                f"({reason_code}); see the import log for its Review status.")
            raise RuntimeError(
                f"SLSKD import stopped after one candidate: {ex}") from ex
        # An unknown code is not proven candidate-specific: stop.
        if reason_code and not IMPORT_REFUSAL_REASONS.get(reason_code, False):
            log.append(
                f"  [slskd] Not trying other Soulseek peers: import refused "
                f"for a reason that is not specific to this copy "
                f"({reason_code}); every peer's copy would be refused the same way."
            )
            return False
        return True

    def _slskd_fill_remaining_tracks(self, download_result: Dict[str, Any],
                                     dl_wanted_tracks: List[Dict[str, Any]]) -> Dict[str, Any]:
        """The job's result after a candidate imported: direct sources fetch any
        requested track the candidate did not deliver."""
        req, log = self.req, self.log
        if download_result.get("queued_for_review") or download_result.get("staged_for_slot_gate") \
                or download_result.get("ok") is False:
            # The candidate's file is kept for a decision (Review / slot gate)
            # or its hand-off failed: the track is not missing for want of a
            # copy, so fetching a second one would only race the first.
            return download_result
        job_wanted_tracks = self.job_wanted_tracks
        if job_wanted_tracks and dl_wanted_tracks and (
                len(dl_wanted_tracks) < len(job_wanted_tracks)
                or download_result.get("undelivered_tracks")):
            remaining_after_slskd = _wanted_tracks_not_in_album(
                req.existing_album_id, self.resolved_mbid, job_wanted_tracks, log)
            slskd_imported_n = len(dl_wanted_tracks) - len(
                download_result.get("undelivered_tracks") or [])
            if remaining_after_slskd:
                remaining_desc = ", ".join(
                    _wanted_track_label(t) for t in remaining_after_slskd[:8]
                )
                partial = {"imported": slskd_imported_n, "total": len(job_wanted_tracks),
                           "remaining": [_s(t.get("title", "")) for t in remaining_after_slskd]}
                if not req.try_source_fallback:
                    remain = RuntimeError(
                        "SLSKD imported "
                        f"{slskd_imported_n}/{len(job_wanted_tracks)} "
                        "requested missing track(s), but these remain: "
                        f"{remaining_desc}"
                    )
                    remain.partial_import = partial  # type: ignore[attr-defined]  # download_failure_code
                    remain.fallback = "off"  # type: ignore[attr-defined]
                    remain.fallback_labels = [  # type: ignore[attr-defined]
                        _download_method_label(m) for m in req.source_fallback_methods]
                    raise remain
                log.append(
                    "[fallback] SLSKD satisfied "
                    f"{slskd_imported_n}/{len(job_wanted_tracks)} "
                    "requested missing track(s); trying direct sources for remaining: "
                    f"{remaining_desc}"
                )
                try:
                    fallback_result = self._try_direct_sources_after_slskd(
                        RuntimeError(
                            "partial SLSKD candidate left unresolved track(s): "
                            f"{remaining_desc}"
                        ),
                        remaining_after_slskd,
                        fallback_from="partial_slskd",
                    )
                except Exception as direct_ex:
                    remain = RuntimeError(
                        "SLSKD imported "
                        f"{slskd_imported_n}/{len(job_wanted_tracks)} "
                        "requested missing track(s), but direct-source fallback for the "
                        f"remaining track(s) failed: {direct_ex}"
                    )
                    remain.partial_import = partial  # type: ignore[attr-defined]
                    raise remain from direct_ex
                combined = dict(download_result)
                combined["method"] = f"slskd+{fallback_result.get('method') or 'fallback'}"
                combined["files"] = int(download_result.get("files") or 0) + int(fallback_result.get("files") or 0)
                combined["fallback_result"] = fallback_result
                combined["undelivered_tracks"] = list(fallback_result.get("undelivered_tracks") or [])
                return combined
        return download_result

    # ── auto_import=false ────────────────────────────────────────────────────

    def _finish_without_import(self, download_result: Dict[str, Any]) -> Dict[str, Any]:
        req, log = self.req, self.log
        # Spine: bind the folder left in /downloads so the AI-batch scan
        # and pending-review resolve the album identity instead of
        # re-deriving it from the folder name (Phase-1 root cause).
        aldir_na = _s(download_result.get("aldir"))
        self._recovery_bind_folder(aldir_na)
        # F3: a carrier-bound recovery folder is deliberately EXCLUDED from
        # the generic new-album AI batch (ai_service._ai_batch_find_audio_dirs).
        # With auto_import=false nothing else would ever import it, so it
        # would be stranded in /downloads. Hand it to Review WITH its
        # structured carrier identity (existing album + canonical Release
        # Group + wanted/expected tracks) so the operator can complete the
        # recovery, and record the carrier as review_required.
        if not (req.recovery_carrier_id and aldir_na):
            return download_result
        carrier = None
        try:
            carrier = recovery_carrier.get_carrier(req.recovery_carrier_id)
        except Exception:
            carrier = None
        _queued = False
        if carrier:
            reason = ("Downloaded for an existing album with auto-import off; "
                      "confirm the missing-track recovery in Review.")
            try:
                _queued = bool(_queue_folder_for_manual_review(
                    aldir_na, {"album": req.album, "albumartist": req.artist, "reason": reason},
                    reason, log, allow_existing=True, carrier=carrier))
            except Exception as ex:
                log.append(f"  [recovery] WARN review hand-off raised: {type(ex).__name__}")
                _queued = False
        else:
            # F4: the carrier could not be reloaded (None/raised). The
            # folder is carrier-bound and therefore EXCLUDED from the AI
            # batch, so falling through to a bare success here would
            # strand it in /downloads with no Review entry. Without the
            # carrier we cannot hand the structured identity to Review;
            # fail closed via the same path as a failed enqueue below.
            log.append("  [recovery] WARN carrier could not be reloaded for "
                       "review hand-off; failing closed to avoid stranding the folder.")
        if _queued:
            try:
                # Fold the result/per-file provenance onto the same
                # transition (manual-review recovery has no DOWNLOADED
                # leg to carry it).
                recovery_carrier.advance_state(
                    req.recovery_carrier_id, "review_required",
                    payload_extra=self._recovery_provenance_payload(aldir_na))
            except Exception as ex:
                log.append(f"  [recovery] WARN carrier review_required not recorded: {type(ex).__name__}")
            download_result["queued_for_review"] = True
        else:
            # QA-4 / F4: the enqueue failed OR the carrier could not be
            # reloaded. The carrier folder is excluded from the AI batch,
            # so a bare success would strand it in /downloads with no
            # Review entry and no retry. Fail closed: mark the carrier
            # recoverable-failed (so the status UI shows it, not a false
            # success) and return a non-success result the caller can
            # surface/retry. Nothing was imported on this path, so the
            # existing album is untouched.
            try:
                recovery_carrier.advance_state(req.recovery_carrier_id, "failed")
            except Exception as ex:
                log.append(f"  [recovery] WARN carrier failed-state not recorded: {type(ex).__name__}")
            download_result["ok"] = False
            download_result["queued_for_review"] = False
            download_result["error"] = "review_handoff_failed"
            download_result["recovery_carrier_id"] = req.recovery_carrier_id
        return download_result


def _download_identity_deferral(match: Optional[Dict[str, Any]]) -> str:
    """Classify a downloaded file that did NOT fingerprint-accept, for the
    download-time recovery gate (ARCH-030 C1).

    Returns a non-empty reason -- ``"no_result"`` or ``"unavailable"`` -- when
    the file must be DEFERRED (kept staged) to the downstream
    DETERMINISTIC_METADATA_SLOT advancer gate, or ``""`` when it is a CONFLICT /
    wrong-audio that should be deleted now. The slot gate -- not this function --
    remains the sole auto-insert authority; deferring only keeps the file alive
    for it.

      no_result    AcoustID ran and returned no candidate. Answered-but-empty is
                   NOT negative identity evidence, and it is exactly what the
                   slot gate requires (NO_RESULT, never UNAVAILABLE): the file
                   may be the correct intro/outro, so keep it staged.
      unavailable  AcoustID could not be asked (not configured, rejected key,
                   outage, rate limit, timeout, fpcalc missing). Not evidence of
                   anything -- never auto-import, but never delete either; retain
                   staged for manual review.
      review       AcoustID answered, but the canonical verifier returned REVIEW,
                   not REJECT (``candidate``: a different MusicBrainz recording of
                   the same song, e.g. the album twin of a single's recording;
                   ``ambiguous``: the requested song shares the top tier with
                   another). Not proof of wrong audio, and not NO_RESULT, so the
                   slot gate can never auto-insert it: retain it for review.
      ""           AcoustID contradicts the requested recording (``mismatch``,
                   a REJECT verdict): wrong audio, delete as before.
    """
    identity = match.get("identity") if isinstance(match, dict) else None
    if not isinstance(identity, dict):
        return ""
    status = _s(identity.get("acoustid_status")).strip().lower()
    if status == "no_result":
        return "no_result"
    # ARCH-030 B3: an AcoustID lookup that could not be ASKED is UNAVAILABLE, not
    # evidence of wrong audio -- retain it staged for manual review, never delete.
    # Production (acoustid_service._audio_identity_decision -> acoustid_failure_
    # status) emits not_configured/auth_failed/lookup_failed for the real
    # outage/throttle/rejected-key/missing-fpcalc cases; "failed"/"not_attempted"
    # cover the file-access/not-run cases. All of them must DEFER. (The earlier
    # test only mocked "failed", which the provider path never emits -- so the
    # real statuses fell through to "" -> DELETE, which is why the bug shipped.)
    if status in ("failed", "not_attempted",
                  "not_configured", "auth_failed", "lookup_failed"):
        return "unavailable"
    # recording_review.audio_identity_fields maps a REVIEW verdict to these two
    # statuses and a REJECT verdict to "mismatch"; only REJECT may delete.
    if status in ("candidate", "ambiguous"):
        return "review"
    return ""


def _validate_wanted_download_identity_before_import(import_dir: str,
                                                     wanted_tracks: List[Dict[str, Any]],
                                                     log: list,
                                                     fallback_artist: str = "") -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """Require downloaded wanted-track files to fingerprint-match before import.

    Returns ``(verified_tracks, undelivered_tracks, deferred_paths)``, where
    ``deferred_paths`` are the staged absolute paths of NO_RESULT/UNAVAILABLE
    files left in place for the slot gate (ARCH-030 B2: the caller separates
    these out of the inline-import folder so only verified audio reaches Beets).
    A file that AcoustID
    actively contradicts (wrong audio) or that fails format policy is removed
    from the staging folder so only trustworthy audio reaches Beets. A file
    whose AcoustID lookup genuinely answered empty (NO_RESULT) or could not run
    (UNAVAILABLE) is NOT deleted: it is left STAGED so the downstream
    DETERMINISTIC_METADATA_SLOT advancer gate can decide accept-vs-review on it
    (ARCH-030 C1). Undelivered tracks (including deferred ones) are reported as
    still missing. Raises only when no requested track verified AND nothing was
    deferred -- i.e. every file was wrong-audio/format-rejected and deleted.
    """
    wanted = _normalise_wanted_tracks(wanted_tracks)
    if not wanted:
        return [], [], []
    audio_files = sorted(_audio_files_in_dir(import_dir))
    if not audio_files:
        raise RuntimeError(
            "No downloaded audio files found for requested track verification"
        )

    verified: List[Dict[str, Any]] = []
    failures: List[str] = []
    deferred: List[str] = []
    deferred_paths: List[str] = []
    remaining = list(wanted)

    def _identity_log(message: str) -> None:
        line = f"  [identity] {message}"
        if hasattr(log, "append"):
            log.append(line)
        elif callable(log):
            log(line)

    for path_value in _playlist_filter_preview_downloads(audio_files, _identity_log):
        best_idx = -1
        best_ok_score = -1.0
        best_any_match: Optional[Dict[str, Any]] = None
        best_any_idx = -1
        best_any_score = -1.0
        for idx, track in enumerate(remaining):
            title = _s(track.get("title") or "").strip()
            if not title:
                continue
            track_artist = _s(track.get("artist") or fallback_artist or "").strip()
            match = _playlist_download_match(
                path_value,
                track_artist,
                title,
                _s(track.get("mb_trackid") or ""),
                expected_duration_ms=track.get("duration_ms"),
            )
            identity = match.get("identity") if isinstance(match.get("identity"), dict) else {}
            score = (
                float(match.get("title_score") or 0)
                + float(match.get("artist_score") or 0)
                + float(identity.get("acoustid_match_score") or 0)
            )
            if score > best_any_score:
                best_any_score = score
                best_any_match = match
                best_any_idx = idx
            if match.get("ok") and score > best_ok_score:
                best_ok_score = score
                best_idx = idx

        format_ok = _playlist_download_audio_allowed(path_value, _identity_log)
        if format_ok is None:
            # Inspection did not complete (busy host): keep every staged file
            # and stop before importing anything; retrying later re-inspects.
            raise AudioInspectionIncomplete(
                f"Audio inspection did not complete for {Path(path_value).name} (ffprobe could not "
                "finish, often because storage or the host was busy). Downloaded files were kept in "
                f"{import_dir}; retry the download later."
            )
        if best_idx < 0 or not format_ok:
            # ARCH-030 C1: a file that did not fingerprint-accept is NOT always
            # wrong audio. A genuine AcoustID NO_RESULT (lookup answered empty) or
            # an UNAVAILABLE lookup (AcoustID down / not configured) may still be
            # the correct intro/outro, and the DETERMINISTIC_METADATA_SLOT
            # advancer gate -- the sole auto-insert authority -- needs the file
            # STAGED to decide accept-vs-review downstream. Deleting it here (as
            # for wrong-audio) strands that gate and fails the recovery end to
            # end. So defer such a file: keep it staged, leave its track
            # undelivered for now. A REVIEW verdict (a different MB recording of
            # the same song, or an ambiguous top tier) is retained the same way.
            # Only a REJECT (AcoustID names a different song/version) or a
            # format-rejected file is still deleted. A format failure is never deferred -- the slot
            # gate only resolves identity, not format policy.
            deferral = (_download_identity_deferral(best_any_match)
                        if best_idx < 0 and format_ok else "")
            if deferral:
                any_identity = (best_any_match or {}).get("identity") or {}
                if deferral == "review" and isinstance(any_identity.get("equivalence"), dict) and best_any_idx >= 0:
                    # Why the equivalent-recording rule did not accept it, for
                    # a quick decision in Review (lengths, titles, markers).
                    remaining[best_any_idx] = {**remaining[best_any_idx], "identity_equivalence": {
                        **any_identity["equivalence"], "file": Path(path_value).name}}
                deferred.append(Path(path_value).name)
                deferred_paths.append(path_value)
                _identity_log(
                    "kept unverified requested-track download for a decision, not imported "
                    f"(acoustid {deferral}): {Path(path_value).name}"
                )
                continue
            if best_idx >= 0:
                detail = "format rejected"
            else:
                detail = _playlist_identity_log(best_any_match) if best_any_match else "no identity evidence"
            # Wrong-audio / format-rejected audio never reaches Beets: drop it
            # from the staging folder so the verified files in the batch can
            # still import. Fail closed: if it cannot be removed, nothing imports.
            try:
                composite_workflows.delete_file(path_value)
            except Exception as ex:
                raise RuntimeError(
                    "Downloaded audio did not fingerprint-verify and could not be removed "
                    f"from staging ({detail}): {Path(path_value).name}: {ex}"
                ) from ex
            if Path(path_value).exists():
                raise RuntimeError(
                    "Downloaded audio did not fingerprint-verify and is still in staging "
                    f"({detail}): {Path(path_value).name}"
                )
            failures.append(f"{Path(path_value).name} ({detail})")
            _identity_log(
                "rejected unverified requested-track download "
                f"({detail}): {Path(path_value).name}"
            )
            continue

        track = remaining.pop(best_idx)
        title = _s(track.get("title") or "").strip()
        track_artist = _s(track.get("artist") or fallback_artist or "").strip()
        _playlist_stamp_download_tags(path_value, track_artist, title, _identity_log)
        match = _playlist_download_match(
            path_value,
            track_artist,
            title,
            _s(track.get("mb_trackid") or ""),
            expected_duration_ms=track.get("duration_ms"),
        )
        identity = match.get("identity") if isinstance(match.get("identity"), dict) else {}
        if identity.get("reason_code") == "equivalent_recording":
            # Accepted by the equivalent-recording rule: keep the evidence with
            # the track so the stage can record it on the recovery carrier.
            track = {**track, "identity_equivalence": {**identity["equivalence"],
                                                       "file": Path(path_value).name}}
        verified.append(track)
        _identity_log(
            "accepted fingerprint-verified requested-track download "
            f"({_playlist_identity_log(match)}): {Path(path_value).name}"
        )

    missing = ", ".join(_wanted_track_label(track) for track in remaining[:5])
    details = "; ".join(failures[:5])
    if not verified and not deferred:
        # Nothing imported and nothing staged for the slot gate: every file was
        # wrong-audio or format-rejected and was deleted. Fail closed.
        raise RuntimeError(
            "Downloaded audio did not fingerprint-verify as requested MusicBrainz track(s)"
            + (f": {missing}" if missing else "")
            + (f" ({details})" if details else "")
        )
    if verified and remaining:
        _identity_log(
            f"importing {len(verified)}/{len(wanted)} fingerprint-verified requested track(s); "
            f"still missing: {missing}" + (f" ({details})" if details else "")
        )
    elif deferred and not verified:
        # No inline import: the deferred file(s) stay staged for the slot gate.
        _identity_log(
            f"no file fingerprint-accepted inline; {len(deferred)} file(s) left "
            f"staged for the metadata-slot gate; still missing: {missing}"
        )
    return verified, remaining, deferred_paths


def _separate_deferred_slot_files(import_dir: str, deferred_paths: List[str],
                                  log: list) -> Tuple[str, bool]:
    """ARCH-030 B2: move deferred (NO_RESULT/UNAVAILABLE, not-deleted) files OUT
    of the inline-import folder into a sibling slot-gate staged folder, so only
    the fingerprint-verified files import into Beets and the deferred files never
    reach Beets autotag.

    Returns ``(slot_dir, complete)`` where ``slot_dir`` is the slot folder path
    (or "" if nothing moved) and ``complete`` is True only when EVERY deferred
    file was successfully relocated out of ``import_dir``. A deferred path that no
    longer exists is counted as already-separated (it cannot ride into autotag);
    a deferred file whose move RAISED is still physically in ``import_dir``, so
    ``complete`` is False and the caller must fail closed (ARCH-030 F8): not run
    the inline import on the folder, and not delete the retained audio.

    The relocation goes through ``composite_workflows.move_staging_file`` -- the
    SEC-007/#325-hardened staging primitive (both ends validated inside a staging
    root, fd-relative, refuses a symlinked component or an existing target, and
    creates the destination parents safely) -- never a raw ``os.replace``, so it
    introduces no new unhardened filesystem mutation sink."""
    base = Path(import_dir)
    slot_dir = base.parent / f"{base.name}{SLOT_DEFERRED_SUFFIX}"
    # Ownership proof only for a folder this call creates (an existing one may
    # be the user's); move_staging_file validated it before it is marked.
    slot_dir_is_new = not os.path.lexists(slot_dir)
    base_resolved = base.resolve(strict=False)
    moved: List[Tuple[Path, Path]] = []
    failures = 0
    for p_str in deferred_paths:
        src = Path(p_str)
        if not src.is_file():
            continue
        try:
            rel = src.resolve(strict=False).relative_to(base_resolved)
        except Exception:
            rel = Path(src.name)
        dest = slot_dir / rel
        try:
            composite_workflows.move_staging_file(str(src), str(dest))
            moved.append((src, dest))
        except Exception as ex:
            failures += 1
            log.append("  [import] WARN could not separate deferred file to the "
                       f"slot-gate folder: {type(ex).__name__}")
    complete = failures == 0
    if not moved:
        return "", complete
    if slot_dir_is_new:
        mark_app_download_dir(slot_dir)
    # Carry the moved files' ORIGINAL pre-rename names (ARCH-030 B1) into the
    # slot folder so the slot gate still has the genuine download name there and
    # does not fall back to the laundered ``{track:02d} {title}`` staged name.
    try:
        from backend.slskd import (original_download_names_for_folder,
                                   _write_original_names_sidecar)
        names = original_download_names_for_folder(import_dir)
        carried: Dict[str, str] = {}
        for src, dest in moved:
            orig = names.get(str(src)) or names.get(str(src.resolve(strict=False)))
            if orig:
                carried[dest.relative_to(slot_dir).as_posix()] = orig
        if carried:
            _write_original_names_sidecar(slot_dir, carried)
    except Exception:
        pass
    log.append(f"  [import] ARCH-030 B2: separated {len(moved)} deferred file(s) to "
               f"the slot-gate folder {slot_dir}; only verified audio imports inline.")
    return str(slot_dir), complete


# ── Acquisition queue ─────────────────────────────────────────────────────────

def _acq_text_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", _s(value).lower())


def _acq_display_year(value: Any) -> str:
    text = _s(value).strip()
    return text[:4] if text else ""


def _acq_release_text_key(artist: Any, album: Any, year: Any = "") -> str:
    return "|".join([
        _acq_text_key(artist),
        _acq_text_key(album),
        _acq_display_year(year),
    ])


def _acq_release_identity(artist: Any, album: Any, year: Any, mbid: Any, rgid: Any = "") -> str:
    """Queue identity: the release group (canonical) when known, else the
    release, else text. A Lidarr wanted row only ever has a release group."""
    clean_rgid = _s(rgid).strip().lower()
    if clean_rgid:
        return f"rg:{clean_rgid}"
    clean_mbid = _s(mbid).strip().lower()
    if clean_mbid:
        return f"mb:{clean_mbid}"
    return f"title:{_acq_release_text_key(artist, album, year)}"


def _acq_release_group_url(rgid: Any) -> str:
    """A release-group reference the download path resolves to a concrete
    release (``_resolve_album_release_for_import``); never a release ID."""
    clean = _s(rgid).strip().lower()
    return f"https://musicbrainz.org/release-group/{clean}" if clean else ""


def _acq_album_has_no_track_rows(album: Dict[str, Any]) -> bool:
    if album.get("tracks_deferred"):
        return False
    tracks = album.get("tracks")
    if tracks is None:
        return False
    return int(album.get("track_count") or 0) > 0 and not tracks


def _acq_expected_track_count(album: Dict[str, Any]) -> int:
    explicit = int(album.get("expected_track_count") or 0)
    if explicit > 0:
        return explicit
    per_disc: Dict[int, List[int]] = {}
    for track in album.get("tracks") or []:
        try:
            total = int(track.get("tracktotal") or 0)
            disc = int(track.get("disc") or 1)
        except Exception:
            continue
        if total > 0 and total < 300:
            per_disc.setdefault(disc, []).append(total)
    return sum(_representative_tracktotal(values) for values in per_disc.values()) if per_disc else 0


def _acq_absent_discs(album: Dict[str, Any]) -> List[int]:
    """Discs the album's own tags say exist (every item agrees on disctotal)
    but no local item is on: Lidarr-free sight of an absent disc 2. Empty on
    any doubt: no release ID, files on disk not imported (R3: a download could
    duplicate them), or a disctotal that is missing, 1, mixed, above 50 or
    below a disc number. The size of an absent disc is unknown here; the
    download's library gate reads its tracks from MusicBrainz."""
    tracks = album.get("tracks") or []
    if (album.get("tracks_deferred") or int(album.get("not_imported") or 0) > 0
            or not _MB_UUID_RE.match(_s(album.get("mb_albumid") or "").strip().lower())
            or any(track.get("disk_only") for track in tracks)):
        return []
    try:
        totals = {int(track.get("disctotal") or 0) for track in tracks}
        discs = {int(track.get("disc") or 1) for track in tracks}
    except (TypeError, ValueError):
        return []
    total = totals.pop() if len(totals) == 1 else 0
    if not (2 <= total <= 50 and discs and min(discs) >= 1 and max(discs) <= total):
        return []
    return [disc for disc in range(1, total + 1) if disc not in discs]


def _acq_imported_count(album: Dict[str, Any]) -> int:
    if _acq_album_has_no_track_rows(album):
        return 0
    tracks = album.get("tracks") or []
    if tracks:
        # A file Beets stores under another root is still on disk (C7): never download it again.
        return sum(1 for track in tracks if is_file_present(track))
    return max(
        0,
        int(album.get("track_count") or 0)
        - int(album.get("missing") or 0)
        - int(album.get("not_imported") or 0),
    )


def _acq_track_missing_count(album: Dict[str, Any]) -> int:
    if album.get("tracks_deferred"):
        return 0
    return sum(1 for track in album.get("tracks") or [] if track.get("missing"))


def _acq_is_extra_only_complete(album: Dict[str, Any]) -> bool:
    expected = _acq_expected_track_count(album)
    imported = _acq_imported_count(album)
    return (
        int(album.get("extra_track_count") or 0) > 0
        and expected > 0
        and imported >= expected
        and int(album.get("missing") or 0) <= 0
        and _acq_track_missing_count(album) <= 0
        and int(album.get("not_imported") or 0) <= 0
    )


def _acq_is_leftover_only_complete(album: Dict[str, Any]) -> bool:
    expected = _acq_expected_track_count(album)
    imported = _acq_imported_count(album)
    return (
        int(album.get("not_imported") or 0) > 0
        and expected > 0
        and imported >= expected
        and int(album.get("missing") or 0) <= 0
        and _acq_track_missing_count(album) <= 0
    )


def _acq_missing_count(album: Dict[str, Any]) -> int:
    if _acq_album_has_no_track_rows(album):
        return int(album.get("track_count") or 0)
    flagged = int(album.get("missing") or 0)
    track_missing = _acq_track_missing_count(album)
    if _acq_is_extra_only_complete(album) or _acq_is_leftover_only_complete(album):
        return 0
    mb_missing_raw = album.get("mb_missing_count", -1)
    try:
        mb_missing = int(mb_missing_raw)
    except Exception:
        mb_missing = -1
    expected = _acq_expected_track_count(album)
    derived = max(0, expected - _acq_imported_count(album)) if expected > 0 else 0
    return max(
        flagged,
        mb_missing if mb_missing >= 0 else 0,
        track_missing,
        derived,
    )


def _acq_health(album: Dict[str, Any]) -> Dict[str, Any]:
    imported = _acq_imported_count(album)
    missing = _acq_missing_count(album)
    not_imported = int(album.get("not_imported") or 0)
    expected = _acq_expected_track_count(album)
    total = max(expected, int(album.get("track_count") or 0), imported + missing + not_imported, 1)
    track_mb_missing = int(album.get("mb_trackid_missing_count") or 0)
    track_mb_mismatch = int(album.get("mb_trackid_mismatch_count") or 0)
    duplicate_recordings = int(album.get("mb_duplicate_recording_id_count") or 0)
    mb_repairable = int(album.get("mb_repairable_count") or 0)
    extra_tracks = int(album.get("extra_track_count") or 0)
    absent_discs = _acq_absent_discs(album)
    extra_only_complete = not absent_discs and _acq_is_extra_only_complete(album)
    leftover_only_complete = _acq_is_leftover_only_complete(album)
    release_mb_missing = not bool(_s(album.get("mb_albumid") or "").strip())
    label = "Complete"
    color = "success"
    if missing > 0 or absent_discs:
        label, color = "Missing files", "error"
    elif leftover_only_complete:
        label, color = "Leftover files", "warning"
    elif not_imported > 0:
        label, color = "Partial import", "warning"
    elif extra_only_complete:
        label, color = "Extra tracks", "warning"
    elif (
        release_mb_missing
        or track_mb_missing > 0
        or track_mb_mismatch > 0
        or duplicate_recordings > 0
        or mb_repairable > 0
    ):
        label, color = "Needs MB review", "secondary"
    return {
        "imported": imported,
        "missing": missing,
        "not_imported": not_imported,
        "expected": expected,
        "percent": max(0, min(100, round(imported / total * 100))),
        "label": label,
        "color": color,
        "release_mb_missing": release_mb_missing,
        "track_mb_missing": track_mb_missing,
        "track_mb_mismatch": track_mb_mismatch,
        "duplicate_recording_ids": duplicate_recordings,
        "mb_repairable": mb_repairable,
        "extra_tracks": extra_tracks,
        "extra_only_complete": extra_only_complete,
        "leftover_only_complete": leftover_only_complete,
        "absent_discs": absent_discs,
    }


def _acq_needs_acquisition(album: Dict[str, Any],
                           health: Optional[Dict[str, Any]] = None) -> bool:
    health = health or _acq_health(album)
    if health.get("extra_only_complete") or health.get("leftover_only_complete"):
        return False
    return (health["missing"] > 0 or health["not_imported"] > 0 or bool(health.get("absent_discs"))
            or _acq_album_has_no_track_rows(album))


def _acq_locally_satisfies_wanted(album: Dict[str, Any],
                                  health: Optional[Dict[str, Any]] = None) -> bool:
    health = health or _acq_health(album)
    if _acq_album_has_no_track_rows(album):
        return False
    if int(health.get("missing") or 0) > 0 or health.get("absent_discs"):
        return False
    if int(health.get("not_imported") or 0) > 0 and not health.get("leftover_only_complete"):
        return False
    imported = int(health.get("imported") or _acq_imported_count(album))
    expected = int(health.get("expected") or _acq_expected_track_count(album))
    return imported > 0 and (expected <= 0 or imported >= expected)


def _acq_local_issue(album: Dict[str, Any], health: Dict[str, Any]) -> str:
    if _acq_album_has_no_track_rows(album):
        return f"{int(album.get('track_count') or 0) or 'Unknown'} track row(s) need import"
    absent = health.get("absent_discs") or []
    if absent:
        discs = (f"{len(absent)} disc(s) missing: disc {', '.join(map(str, absent))} "
                 f"of {int(album['tracks'][0]['disctotal'])}")  # one agreed disctotal
        return f"{health['missing']} missing track(s); {discs}" if health["missing"] > 0 else discs
    if health["missing"] > 0:
        return f"{health['missing']} missing track(s)"
    if health["not_imported"] > 0:
        return f"{health['not_imported']} file(s) on disk but not imported"
    return _s(health.get("label") or "Needs acquisition")


# Lidarr's wanted/missing costs mostly per request, not per record (production,
# 2026-12: 4-34 s for a 10-record page, about 6.6 s for 250), so large pages
# are what spares Lidarr. includeArtist is not sent: Lidarr then maps the full
# artist into every record; names come from one /api/v1/artist read instead
# (lidarr_artist_index), and only when a record carries no artist.
_LIDARR_WANTED_PAGE_SIZE = 1000
_LIDARR_WANTED_MAX_PAGES = 100  # 100,000 wanted albums; a paging bug must not loop forever
_LIDARR_WANTED_PAGE_TIMEOUT = 60.0  # seconds per page; the lidarr policy retries once
LIDARR_WANTED_CANCELLED = "Lidarr wanted-list fetch was cancelled"
#: F6: the overall budget ran out with Lidarr still answering; not a read timeout.
LIDARR_WANTED_OVER_BUDGET = "Lidarr did not send the whole wanted list within the time limit"
#: The pass was read twice and both times came up short of totalRecords.
LIDARR_WANTED_CHANGED = "Lidarr's wanted list changed while it was being read"
# An unfinished walk is kept on disk (one JSON file, rewritten at most every
# _LIDARR_WALK_SAVE_EVERY seconds and when a fetch stops), so the next fetch,
# also after a restart, resumes at its page instead of starting over.
_LIDARR_WALK_FILE = WEB_MANAGER_DATA_DIR / "lidarr_wanted_walk.json"
_LIDARR_WALK_FORMAT = 2  # 2: the Lidarr URL is kept as its sha256, never verbatim
_LIDARR_WALK_SAVE_EVERY = 30.0
# An unfinished walk older than this (from its start) starts over, so its rows
# are never older than the Find Music snapshot window (ACQ_QUEUE_MAX_AGE).
_LIDARR_WALK_MAX_AGE = LIDARR_WANTED_MAX_AGE
# ponytail: one Find Music build reads at most this many budgets (2 h at the
# 600 s default) before it publishes a partial list; the next build resumes.
_LIDARR_WALK_MAX_ROUNDS = 12
_LIDARR_ARTIST_INDEX_TTL = 600.0
_lidarr_artist_index_lock = threading.Lock()
_lidarr_artist_index_cache: Dict[str, Any] = {"at": 0.0, "url": "", "artists": None}

def _lidarr_wanted_error(exc: BaseException) -> str:
    """A fixed, user-facing reason (IA-08); never the provider's body."""
    block = provider_boundary.outbound_block(exc, "lidarr")
    if block:  # before the ValueError branch: OutboundPolicyError is one
        return block["error"]
    if provider_boundary.unresolved_host(exc):  # DNS failure under secure_urlopen
        return "Could not reach Lidarr"
    err = provider_boundary.classify_exception(exc)
    if err.outcome == provider_boundary.ProviderOutcome.AUTHENTICATION_ERROR:
        return "Lidarr rejected the API key"
    if err.outcome == provider_boundary.ProviderOutcome.RATE_LIMITED:
        return "Lidarr is rate limiting requests"
    if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError)):
        return "Lidarr returned an unexpected response"
    if err.status_code is not None and err.status_code < 500:
        return f"Lidarr refused the request (HTTP {err.status_code})"
    if isinstance(exc, TimeoutError):  # socket.timeout is TimeoutError since 3.10
        # A read timeout: Lidarr accepted the connection but did not answer.
        # A connect timeout arrives wrapped in URLError and stays "Could not reach".
        return "Lidarr did not respond in time (wanted list)"
    return "Could not reach Lidarr"


def _lidarr_wanted_page(page: int, monitored: bool, page_size: int = 0) -> Tuple[List[Any], int]:
    """One wanted/missing page: (records, totalRecords). Raises on any
    transport failure or malformed body."""
    url = (
        f"{LIDARR_URL}/api/v1/wanted/missing?page={page}"
        f"&pageSize={page_size or _LIDARR_WANTED_PAGE_SIZE}&sortKey=releaseDate&sortDirection=descending"
        f"&monitored={'true' if monitored else 'false'}"
    )
    req = _ur.Request(url, headers={"X-Api-Key": LIDARR_KEY})
    with provider_boundary.opened("lidarr", req, timeout=_LIDARR_WANTED_PAGE_TIMEOUT) as r:
        data = json.loads(r.read())
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        raise ValueError("unexpected wanted/missing payload")
    total = data.get("totalRecords")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise ValueError("wanted/missing payload has no totalRecords")
    return data["records"], total


def lidarr_artist_index(*, max_age: float = _LIDARR_ARTIST_INDEX_TTL) -> List[Dict[str, Any]]:
    """Every Lidarr artist as ``{"id", "name", "path", "mbid"}``, read from
    /api/v1/artist at most once per ``max_age`` seconds (the full list takes
    2-23 s on a large library). One reader at a time; a failure raises and is
    not cached."""
    with _lidarr_artist_index_lock:
        cached = _lidarr_artist_index_cache
        if (cached["artists"] is not None and cached["url"] == LIDARR_URL
                and time.monotonic() - cached["at"] < max_age):
            return cached["artists"]
        req = _ur.Request(f"{LIDARR_URL}/api/v1/artist", headers={"X-Api-Key": LIDARR_KEY,
                                                                 "Accept": "application/json"})
        with provider_boundary.opened("lidarr", req, timeout=_LIDARR_WANTED_PAGE_TIMEOUT) as r:
            data = json.loads(r.read())
        if not isinstance(data, list):
            raise ValueError("unexpected artist list")
        artists = [{"id": a["id"], "name": _s(a.get("artistName") or ""), "path": _s(a.get("path") or ""),
                    "mbid": _s(a.get("foreignArtistId") or "").strip().lower()}
                   for a in data if isinstance(a, dict) and type(a.get("id")) is int]
        cached.update(at=time.monotonic(), url=LIDARR_URL, artists=artists)
        return artists


def _lidarr_wanted_row(rec: Any, artist_names: Optional[Dict[int, str]] = None) -> Optional[Dict[str, Any]]:
    """The fields the acquisition queue needs, taken from one record (the
    rest of the record is dropped at once). ``foreignAlbumId`` is a
    MusicBrainz release group, so it is ``mb_releasegroupid`` (IA-07). The
    artist name is the record's own artist, else ``artist_names[artistId]``."""
    if not isinstance(rec, dict):
        return None
    artist_obj = rec.get("artist") if isinstance(rec.get("artist"), dict) else {}
    artist_name = _s(artist_obj.get("artistName") or "")
    if not artist_name and artist_names and type(rec.get("artistId")) is int:
        artist_name = artist_names.get(rec["artistId"], "")
    rgid = _s(rec.get("foreignAlbumId") or "").strip().lower()
    if rgid and not _MB_UUID_RE.match(rgid):
        rgid = ""
    try:
        lidarr_id = int(rec.get("id") or 0)
    except (TypeError, ValueError):
        lidarr_id = 0
    # The selected (monitored) release's size: a local album counts only the
    # discs it has files for, so this is what sees an absent disc.
    releases = rec.get("releases") if isinstance(rec.get("releases"), list) else []
    release = next((r for r in releases if isinstance(r, dict) and r.get("monitored") is True), {})
    stats = rec.get("statistics") if isinstance(rec.get("statistics"), dict) else {}
    track_count = next((v for v in (release.get("trackCount"), stats.get("totalTrackCount"))
                        if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 1000), 0)
    release_id = _s(release.get("foreignReleaseId") or "").strip().lower()
    return {
        "artist": artist_name,
        "album": _s(rec.get("title") or ""),
        "year": _s(rec.get("releaseDate") or "")[:4],
        "type": _s(rec.get("albumType") or ""),
        "lidarr_id": lidarr_id,
        "mb_albumid": "",
        "mb_releasegroupid": rgid,
        "mb_url": _acq_release_group_url(rgid),
        "monitored": rec.get("monitored", True) is not False,
        "track_count": track_count,
        "mb_release_id": release_id if _MB_UUID_RE.match(release_id) else "",
    }


def _acq_widen_to_wanted(item: Dict[str, Any], wanted: Dict[str, Any]) -> Optional[bool]:
    """Lidarr's selected release has more tracks than the local album counts
    (a whole absent disc included): True when it is the album's own release,
    so its count and missing tracks now cover the gap; False when it is
    another release or either ID is unknown (nothing changes: an album is
    never completed against a different edition, identity ruling on #946);
    None when there is no gap. Files on disk but not imported are left to
    Review: a download could duplicate them."""
    local = item.get("local") or {}
    health = local.get("health") or {}
    want = int(wanted.get("track_count") or 0)
    imported = int(health.get("imported") or 0)
    if int(health.get("not_imported") or 0) > 0 or want - imported <= int(health.get("missing") or 0):
        return None
    release = _s(wanted.get("mb_release_id") or "").strip().lower()
    if not (_MB_UUID_RE.match(release) and release == _s(local.get("mb_albumid") or "").strip().lower()):
        return False
    missing = want - imported
    local["expected_track_count"] = want
    local["health"] = dict(health, expected=want, missing=missing, percent=round(imported / want * 100),
                           label="Missing files", color="error",
                           extra_only_complete=False, leftover_only_complete=False)
    item["issue"] = f"{missing} missing track(s)"
    return True


def lidarr_wanted_walk_new(include_unmonitored: bool = False) -> Dict[str, Any]:
    """A fresh wanted-list walk: where the next page read starts, and every
    row read so far. JSON-serialisable, so it can be saved between fetches."""
    now = time.time()
    return {"format": _LIDARR_WALK_FORMAT, "url_sha256": hashlib.sha256(LIDARR_URL.encode("utf-8")).hexdigest(),
            "include_unmonitored": bool(include_unmonitored),
            "page_size": _LIDARR_WANTED_PAGE_SIZE, "started_at": now, "updated_at": now, "done": False,
            "pass": 0, "attempt": 1, "page": 1, "prev_total": None, "total": None, "max_read": 0,
            "reads": 0, "noid": 0, "earlier_total": 0, "pass_start": 0,
            "rows": [], "seen_ids": [], "pass_ids": []}


def _lidarr_walk_load(include_unmonitored: bool) -> Dict[str, Any]:
    """The saved unfinished walk when it is for this Lidarr, these settings
    and recent enough; otherwise a fresh walk."""
    try:
        data = json.loads(_LIDARR_WALK_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return lidarr_wanted_walk_new(include_unmonitored)
    except Exception as exc:
        _app_logger.warning("Lidarr wanted-list checkpoint unreadable (%s); starting over", type(exc).__name__)
        return lidarr_wanted_walk_new(include_unmonitored)
    fresh = lidarr_wanted_walk_new(include_unmonitored)
    ok = (isinstance(data, dict) and not data.get("done")
          and all(data.get(k) == fresh[k] for k in ("format", "url_sha256", "include_unmonitored", "page_size"))
          and all(type(data.get(k)) is type(fresh[k]) for k in fresh if fresh[k] is not None)
          and all(isinstance(r, dict) and type(r.get("lidarr_id")) is int for r in data["rows"])
          and all(type(i) is int for k in ("seen_ids", "pass_ids") for i in data[k])
          and all(data.get(k) is None or type(data.get(k)) is int for k in ("prev_total", "total"))
          # A cursor out of range would read page 0 or index past the passes.
          and data["page"] >= 1 and 0 <= data["pass"] <= (2 if fresh["include_unmonitored"] else 1)
          # started_at, not updated_at: every resume re-saves the walk, so an
          # updated_at age would keep a walk that never finishes alive for good.
          and 0 <= time.time() - data["started_at"] < _LIDARR_WALK_MAX_AGE)
    return data if ok else fresh


def _lidarr_walk_save(walk: Dict[str, Any]) -> None:
    try:
        _LIDARR_WALK_FILE.parent.mkdir(parents=True, exist_ok=True)
        config_layers.replace_private_file(_LIDARR_WALK_FILE, json.dumps(walk, ensure_ascii=False,
                                                                         separators=(",", ":")))
    except Exception as exc:  # the walk still finishes in memory
        _app_logger.warning("Lidarr wanted-list checkpoint not saved: %s", type(exc).__name__)


def _lidarr_walk_clear() -> None:
    with contextlib.suppress(OSError):
        _LIDARR_WALK_FILE.unlink()


def lidarr_wanted_walk_pending() -> bool:
    """An unfinished walk is saved (a stat, never a read: page loads call this)."""
    try:
        return time.time() - _LIDARR_WALK_FILE.stat().st_mtime < _LIDARR_WALK_MAX_AGE
    except OSError:
        return False


def fetch_lidarr_wanted(*, progress: Optional[Callable[[int, int], None]] = None,
                        cancel: Optional[Callable[[], bool]] = None,
                        include_unmonitored: bool = False,
                        walk: Optional[Dict[str, Any]] = None,
                        checkpoint: Optional[Callable[[Dict[str, Any]], None]] = None,
                        ) -> Tuple[List[Dict[str, Any]], str]:
    """Every wanted/missing album as ``(rows, "")``; otherwise ``(rows read
    so far, reason)``. A non-empty reason always means the list is not
    complete (ACQ-8/9/11); callers show such rows as partial, never as the
    whole list.

    Needs no request context, so a background job can call it. Pages of
    ``_LIDARR_WANTED_PAGE_SIZE`` are read in order through provider_boundary
    (one request at a time, 60 s timeout, the lidarr policy retries a timeout
    or 5xx once) under an overall wall-clock budget
    (``LIDARR_WANTED_DEADLINE_SECONDS``).

    ``walk`` (``lidarr_wanted_walk_new``) holds the cursor and the rows read
    so far and is updated in place: pass the same walk again and the fetch
    resumes where it stopped -- after the budget ran out, a failure or a
    cancel. ``checkpoint(walk)`` is called every ``_LIDARR_WALK_SAVE_EVERY``
    seconds and whenever the fetch returns; ``walk["done"]`` is True once the
    whole list was read.

    The list may move while it is read (Lidarr imports and new releases). Rows
    are de-duplicated by Lidarr album id, so a row pushed onto a later page is
    not counted twice. When totalRecords drops, rows from later pages may
    have moved onto pages already read, so the walk steps back that many rows
    (rounded up to pages) and reads them again. A pass that still ends with
    fewer distinct records than its final totalRecords is read once more;
    short twice is ``LIDARR_WANTED_CHANGED``. ponytail: an addition and a
    removal between two reads cancel out in totalRecords, so the one row that
    removal shifted can still be missed; the next walk picks it up.

    ``progress(done, total)`` is called after each page; ``cancel()`` before
    each page (True returns ``([], LIDARR_WANTED_CANCELLED)``).
    ``include_unmonitored`` adds Lidarr's ``monitored=false`` list (a second
    pass). ``reason`` is one of ``_lidarr_wanted_error``'s fixed texts,
    "LIDARR_API_KEY not configured", ``LIDARR_WANTED_CANCELLED``,
    ``LIDARR_WANTED_OVER_BUDGET`` or ``LIDARR_WANTED_CHANGED``."""
    if not LIDARR_KEY:
        return [], "LIDARR_API_KEY not configured"
    walk = walk if walk is not None else lidarr_wanted_walk_new(include_unmonitored)
    passes = (True, False) if walk["include_unmonitored"] else (True,)
    size = int(walk["page_size"])
    rows: List[Dict[str, Any]] = walk["rows"]
    seen_ids, pass_ids = set(walk["seen_ids"]), set(walk["pass_ids"])
    artist_names: Optional[Dict[int, str]] = None
    index_reread = False
    # The budget bounds this call, not the walk: the next call resumes. ponytail:
    # a page already in flight can overshoot by up to one page's timeout+retry.
    deadline_at = time.monotonic() + LIDARR_WANTED_DEADLINE_SECONDS
    saved_at = time.monotonic()

    def _save() -> None:
        walk.update(seen_ids=sorted(seen_ids), pass_ids=sorted(pass_ids), updated_at=time.time())
        if checkpoint is not None:
            checkpoint(walk)

    def _names(rec: Any) -> Optional[Dict[int, str]]:
        # Only a record without its own artist needs the artist index; one
        # read per call, again only when an artist id is not in it (added since).
        nonlocal artist_names, index_reread
        if not isinstance(rec, dict) or (isinstance(rec.get("artist"), dict) and rec["artist"].get("artistName")):
            return artist_names
        aid = rec.get("artistId")
        if type(aid) is int and (artist_names is None or (aid not in artist_names and not index_reread)):
            index_reread = artist_names is not None
            artist_names = {a["id"]: a["name"] for a in lidarr_artist_index(
                max_age=0.0 if index_reread else _LIDARR_ARTIST_INDEX_TTL)}
        return artist_names

    try:
        while walk["pass"] < len(passes):
            if cancel is not None and cancel():
                _save()
                return [], LIDARR_WANTED_CANCELLED
            if time.monotonic() >= deadline_at:
                _app_logger.warning("Lidarr wanted-list fetch used its %.0fs budget at page %d (%d rows so far); "
                                    "the next fetch resumes there", LIDARR_WANTED_DEADLINE_SECONDS, walk["page"],
                                    len(rows))
                _save()
                return list(rows), LIDARR_WANTED_OVER_BUDGET
            page, prev = int(walk["page"]), walk["prev_total"]
            records, total = _lidarr_wanted_page(page, passes[walk["pass"]], size)
            pages = -(-total // size)
            if pages > _LIDARR_WANTED_MAX_PAGES:
                raise ValueError("wanted/missing has too many pages")
            moved = prev is not None and total != prev
            # A short page is only legitimate when the list changed under
            # us (totalRecords moved); otherwise rows would silently go missing.
            if len(records) < min(size, total - (page - 1) * size) and not moved:
                raise ValueError("wanted/missing page is short of totalRecords")
            first_read = page > walk["max_read"]
            # Converting each record stays inside the failure boundary: a
            # pathological field is bad data, so the fetch degrades to a reason
            # instead of hard-failing the Find Music job (IA-08).
            for rec in records:
                names = _names(rec)  # outside the record guard: its failure is Lidarr's, not the record's
                try:
                    row = _lidarr_wanted_row(rec, names)
                except Exception as row_exc:  # any per-record raise is bad data
                    raise ValueError("unexpected wanted/missing record") from row_exc
                if row is not None and row["lidarr_id"]:
                    if row["lidarr_id"] in seen_ids or row["lidarr_id"] in pass_ids:
                        continue  # the list moved between pages, or a page read again
                    pass_ids.add(row["lidarr_id"])
                    rows.append(row)
                elif first_read:  # no id to de-duplicate by: taken from a page's first read only
                    walk["noid"] += 1
                    if row is not None:
                        rows.append(row)
            walk["max_read"] = max(int(walk["max_read"]), page)
            walk["reads"] += 1
            if walk["reads"] > 3 * pages + 10:  # never settles: end the walk so the next one starts over
                _app_logger.warning("Lidarr wanted list kept moving: %d page reads", walk["reads"])
                walk["done"] = True
                _save()
                return list(rows), LIDARR_WANTED_CHANGED
            back = -(-(prev - total) // size) if moved and total < prev else 0
            walk.update(page=max(1, page - back) if back else page + 1, prev_total=total, total=total)
            if progress is not None:
                progress(len(rows), walk["earlier_total"] + total)
            if walk["page"] > pages:  # the pass is read
                if len(pass_ids) + walk["noid"] < total:
                    if walk["attempt"] >= 2:
                        _app_logger.warning("Lidarr wanted list incomplete twice: %d of %d records",
                                            len(pass_ids) + walk["noid"], total)
                        walk["done"] = True  # the next walk starts over
                        _save()
                        return list(rows), LIDARR_WANTED_CHANGED
                    _app_logger.info("Lidarr wanted list changed during the read; reading it again")
                    del rows[walk["pass_start"]:]
                    pass_ids = set()
                    walk.update(attempt=2, page=1, prev_total=None, max_read=0, reads=0, noid=0)
                    continue
                seen_ids |= pass_ids
                pass_ids = set()
                walk.update(earlier_total=walk["earlier_total"] + total, pass_start=len(rows), attempt=1, page=1,
                            prev_total=None, max_read=0, reads=0, noid=0)
                walk["pass"] += 1
            if time.monotonic() - saved_at >= _LIDARR_WALK_SAVE_EVERY:
                _save()
                saved_at = time.monotonic()
    except Exception as exc:
        reason = _lidarr_wanted_error(exc)
        _app_logger.warning("Lidarr wanted-list fetch failed: %s (%s)", reason, type(exc).__name__)
        _save()
        return list(rows), reason
    walk["done"] = True
    _save()
    return list(rows), ""


def _acq_fetch_lidarr_wanted(**kwargs: Any) -> Tuple[List[Dict[str, Any]], str]:
    """fetch_lidarr_wanted with its walk kept on disk: resumes a saved
    unfinished walk, and removes the file once the list is read whole."""
    walk = _lidarr_walk_load(bool(kwargs.get("include_unmonitored")))
    rows, reason = fetch_lidarr_wanted(walk=walk, checkpoint=_lidarr_walk_save, **kwargs)
    if walk.get("done"):
        _lidarr_walk_clear()
    return rows, reason

def _acq_item_mbid(item: Dict[str, Any]) -> str:
    local = item.get("local") or {}
    wanted = item.get("wanted") or {}
    return _s(item.get("mbid") or local.get("mb_albumid")
              or _acq_release_group_url(wanted.get("mb_releasegroupid")) or "")


def _acq_can_download(item: Dict[str, Any]) -> bool:
    if item.get("edition_differs"):  # another edition than the library's: Review, never a download
        return False
    mbid = _acq_item_mbid(item)
    if not mbid:
        return False
    local = item.get("local") or {}
    if not local:
        return True
    health = local.get("health") or {}
    missing = int(health.get("missing") or 0)
    not_imported = int(health.get("not_imported") or 0)
    if missing > 0:
        return True
    if not_imported > 0:
        return False
    return True


def _acq_action_flags(item: Dict[str, Any]) -> Dict[str, Any]:
    local = item.get("local") or {}
    wanted = item.get("wanted") or {}
    mbid = _acq_item_mbid(item)
    # Acquire is a download surface. Disk import/metadata repair rows belong in Review or Library cleanup.
    can_import_disk = False
    can_download = _acq_can_download(item)
    health = local.get("health") or {}
    not_imported = int(health.get("not_imported") or 0)
    missing = int(health.get("missing") or 0)
    if can_download:
        recommended = "slskd"
    elif local and not_imported > 0 and missing <= 0:
        recommended = "review"
    else:
        recommended = "review"
    return {
        "can_download": can_download,
        "can_ytdlp": can_download,
        "can_import_disk": can_import_disk,
        "can_search_lidarr": bool(wanted.get("lidarr_id")),
        "recommended": recommended,
    }


def _acq_queue_counts(items: List[Dict[str, Any]]) -> Dict[str, int]:
    return {
        "all": len(items),
        "beets": sum(1 for row in items if "beets" in row.get("sources", [])),
        "lidarr": sum(
            1 for row in items
            if "lidarr" in row.get("sources", []) and (row.get("wanted") or {}).get("monitored", True)
        ),
        "merged": sum(1 for row in items if len(row.get("sources", [])) > 1),
        "unmonitored": sum(
            1 for row in items
            if "lidarr" in row.get("sources", []) and not (row.get("wanted") or {}).get("monitored", True)
        ),
    }


def _build_acquisition_queue_payload(force: bool = False, *, include_unmonitored: bool = False,
                                     update_state: Optional[Callable[..., None]] = None,
                                     cancel: Optional[Callable[[], bool]] = None,
                                     reuse_library: bool = False) -> Dict[str, Any]:
    """The whole Find Music list. Slow (library walk plus every Lidarr wanted
    page): only the acquisition-queue-build job calls it (F7)."""
    # Acquisition always includes disk-only folders (as GET /api/library did
    # for /api/acquisition requests); `force` is an explicit Refresh.
    phase = update_state or (lambda **_kw: None)
    timings: Dict[str, float] = {}
    started = time.monotonic()
    phase(phase="library", current_task="Reading the library")
    # Acquisition needs the full disk-reconciled tree (disk-only folders
    # included) and already runs inside its own background job, so the default
    # block=True synchronous build here is off the page-load path.
    cached_library = library_cache.snapshot()[0] if reuse_library else None
    # A Lidarr-only retry re-merges against the library side already read,
    # stale or not; only a cold cache walks the library (WB-01 T1.2).
    library_payload = (_library_payload_for_response(cached_library, False, True) if cached_library is not None
                       else get_library_payload(force=force, include_disk_only=True))
    library_error = "" if library_payload.get("ok") else _s(library_payload.get("error") or "")
    timings["library"] = round(time.monotonic() - started, 2)
    started = time.monotonic()
    phase(phase="lidarr", current_task="Reading the Lidarr wanted list")
    try:  # bounded (round 14, T1), after the UI shows the Lidarr phase
        settle_lidarr_search_claims()
    except Exception as exc:  # never blocks the list
        _app_logger.warning("Lidarr search claims not checked: %s", type(exc).__name__)
    fetched = {"pages": 0, "rows": 0, "total": 0}

    def _lidarr_progress(done: int, total: int) -> None:
        # F6: done/total/current_task are the keys the Jobs page renders.
        fetched.update(pages=fetched["pages"] + 1, rows=done, total=total)
        phase(phase="lidarr", lidarr_rows=done, lidarr_total=total, done=done, total=total,
              current_task=f"Reading the Lidarr wanted list: page {fetched['pages']}, "
                           f"{done:,} of {total:,} wanted albums")
    wanted_rows, wanted_error = _acq_fetch_lidarr_wanted(
        progress=_lidarr_progress, cancel=cancel, include_unmonitored=include_unmonitored)
    timings["lidarr"] = round(time.monotonic() - started, 2)
    lidarr_fetched_at = time.time()
    # A slow or failed Lidarr keeps its last good wanted rows on the list (merged with
    # the library read just now) instead of dropping every Lidarr-only album; the
    # status stays "unavailable" with last_good's time, so the UI can say how old they are.
    # An unfinished fetch returns the rows it read (the next fetch resumes the
    # walk): they are listed with the last good rows they do not replace, all
    # marked cached (no bulk or automatic download), so the list is partial, never empty.
    lidarr_rows_cached = False
    lidarr_partial = None
    if wanted_error and wanted_error not in (LIDARR_WANTED_CANCELLED, _LIDARR_NOT_CONFIGURED):
        with _acq_queue_lock:
            _acq_queue_load()
            cached_rows = _acq_cached_lidarr_rows(_acq_queue["snapshot"]) or []
        if wanted_rows:
            lidarr_partial = {"rows": len(wanted_rows), "total": fetched["total"] or None}
            read = {row.get("lidarr_id") for row in wanted_rows if row.get("lidarr_id")}
            cached_rows = wanted_rows + [row for row in cached_rows
                                         if row.get("lidarr_id") and row.get("lidarr_id") not in read]
        if cached_rows:
            wanted_rows, lidarr_rows_cached = cached_rows, True
    started = time.monotonic()
    phase(phase="merge", done=None, total=None, current_task="Merging the wanted list with the library")
    by_identity: Dict[str, Dict[str, Any]] = {}
    by_text: Dict[str, Dict[str, Any]] = {}
    complete_local_by_identity: Dict[str, Dict[str, Any]] = {}
    complete_local_by_text: Dict[str, Dict[str, Any]] = {}

    def _text_key(artist: Any, album: Any) -> str:
        # IA-07: no year. Lidarr's year is the release group's first release;
        # the local year is the edition's. Only used when either side has no
        # release group ID.
        return _acq_release_text_key(artist, album)

    def _text_fallback(table: Dict[str, Dict[str, Any]], key: str, rgid: str) -> Optional[Dict[str, Any]]:
        found = table.get(key)
        if not found:
            return None
        # A Lidarr-only row keeps its release group on its wanted row: without
        # it, every same-titled Lidarr album (an album and its title single)
        # folded into the first one and vanished from the list.
        found_rgid = _s(found.get("mb_releasegroupid")
                        or (found.get("local") or {}).get("mb_releasegroupid")
                        or (found.get("wanted") or {}).get("mb_releasegroupid") or "").strip().lower()
        # Two different release groups that share a title are different albums.
        return None if (rgid and found_rgid and found_rgid != rgid) else found

    def _add(item: Dict[str, Any]) -> None:
        by_identity[item["key"]] = item
        by_text[_text_key(item.get("artist"), item.get("album"))] = item

    for artist in library_payload.get("artists") or []:
        for album in artist.get("albums") or []:
            artist_name = _s(album.get("albumartist") or artist.get("name") or "Unknown artist")
            album_name = _s(album.get("album") or "Untitled album")
            year = _acq_display_year(album.get("year"))
            if album.get("folder_fragment_of"):
                continue  # display-only Library card; its folder's own card stands for it
            if album.get("singles_bucket"):
                continue  # singletons are not an album: never counted in album completeness
            health = _acq_health(album)
            identity_key = _acq_release_identity(artist_name, album_name, year, album.get("mb_albumid") or "",
                                                 album.get("mb_releasegroupid") or "")
            text_key = _text_key(artist_name, album_name)
            complete = not _acq_needs_acquisition(album, health)
            if complete and not _acq_locally_satisfies_wanted(album, health):
                continue
            local = {
                "album_id": int(album.get("album_id") or 0),
                "aldir": _s(album.get("aldir") or ""),
                "track_count": int(album.get("track_count") or 0),
                "expected_track_count": _acq_expected_track_count(album),
                "albumtype": _s(album.get("albumtype") or ""),
                "mb_albumid": _s(album.get("mb_albumid") or ""),
                "mb_releasegroupid": _s(album.get("mb_releasegroupid") or "").strip().lower(),
                "health": health,
            }
            item = {
                "key": identity_key,
                "sort_key": f"{_acq_text_key(artist_name)}|{year}|{_acq_text_key(album_name)}",
                "artist": artist_name,
                "album": album_name,
                "year": year,
                "mbid": _s(album.get("mb_albumid") or ""),
                "issue": _acq_local_issue(album, health),
                "local": local,
                "wanted": None,
                "sources": ["beets"],
            }
            item["actions"] = _acq_action_flags(item)
            if complete:  # hides a wanted row only when it covers it (below)
                complete_local_by_identity[identity_key] = item
                complete_local_by_text[text_key] = item
            else:
                _add(item)

    # Every wanted row is shown or counted here with its reason, so the list
    # reconciles with Lidarr's wanted total.
    placed: List[Dict[str, Any]] = []
    hidden = {"in_library": 0, "awaiting_import": 0, "combined": 0, "no_release_group": 0}
    for wanted in wanted_rows:
        artist_name = _s(wanted.get("artist") or "Unknown artist")
        album_name = _s(wanted.get("album") or "Untitled album")
        year = _acq_display_year(wanted.get("year"))
        rgid = _s(wanted.get("mb_releasegroupid") or "").strip().lower()
        identity = _acq_release_identity(artist_name, album_name, year, "", rgid)
        fallback = _text_key(artist_name, album_name)
        existing = by_identity.get(identity) or _text_fallback(by_text, fallback, rgid)
        other_edition: Optional[Tuple[int, int, str]] = None
        if not existing:
            complete = complete_local_by_identity.get(identity) or _text_fallback(complete_local_by_text, fallback, rgid)
            if complete:
                # A last good (cached) Lidarr row is unconfirmed: it never widens an album into a download.
                widened = None if lidarr_rows_cached else _acq_widen_to_wanted(complete, wanted)
                if widened is None:
                    hidden["in_library"] += 1
                    continue
                if widened:
                    existing = complete
                    _add(existing)
                else:  # its own review-only Lidarr row below, never downloaded
                    held = complete.get("local") or {}
                    other_edition = (int(wanted.get("track_count") or 0),
                                     int((held.get("health") or {}).get("imported") or 0),
                                     "a different" if _MB_UUID_RE.match(_s(held.get("mb_albumid")).strip().lower())
                                     else "an unknown")
        elif existing.get("local") and not lidarr_rows_cached:
            _acq_widen_to_wanted(existing, wanted)
        if existing:
            existing["wanted"] = wanted
            existing["mbid"] = existing.get("mbid") or _acq_release_group_url(rgid)
            if "lidarr" not in existing["sources"]:
                existing["sources"].append("lidarr")
            existing["actions"] = _acq_action_flags(existing)
            placed.append(existing)
            continue
        item = {
            "key": identity,
            "sort_key": f"{_acq_text_key(artist_name)}|{year}|{_acq_text_key(album_name)}",
            "artist": artist_name,
            "album": album_name,
            "year": year,
            "mbid": _acq_release_group_url(rgid),
            "issue": "Wanted in Lidarr" if wanted.get("monitored", True) else "Unmonitored in Lidarr",
            "local": None,
            "wanted": wanted,
            "sources": ["lidarr"],
        }
        if other_edition:
            item["edition_differs"] = True
            item["issue"] = (f"Lidarr's selected edition has {other_edition[0]} tracks; "
                             f"the library holds {other_edition[2]} edition ({other_edition[1]} tracks)")
        if lidarr_rows_cached:
            # From the last good Lidarr list, not a fresh one: Lidarr may have unmonitored
            # or deleted it since, so no bulk or automatic download takes it (one Get still can).
            item["lidarr_cached"] = True
        item["actions"] = _acq_action_flags(item)
        _add(item)
        placed.append(item)

    items = sorted(
        [row for row in by_identity.values()
         if (row.get("actions") or {}).get("can_download") or row.get("edition_differs")],
        key=lambda row: row.get("sort_key") or "",
    )
    shown, seen = {id(row) for row in items}, set()
    for row in placed:
        if id(row) not in shown:
            # _acq_can_download refuses only files on disk not imported, or no ID at all.
            on_disk = int(((row.get("local") or {}).get("health") or {}).get("not_imported") or 0) > 0
            hidden["awaiting_import" if on_disk else "no_release_group"] += 1
        elif id(row) in seen:
            hidden["combined"] += 1
        seen.add(id(row))
    timings["merge"] = round(time.monotonic() - started, 2)
    return {
        "ok": True,
        "items": items,
        "total": len(items),
        "counts": _acq_queue_counts(items),
        "library_error": library_error,
        "wanted_error": wanted_error,
        # WB-01 T1.2: an exact count only for a successful fetch; None is "unknown".
        "wanted_count": None if wanted_error else len(wanted_rows),
        "lidarr_fetched_at": lidarr_fetched_at,
        "lidarr_rows": wanted_rows,
        "lidarr_rows_cached": lidarr_rows_cached,
        "lidarr_partial": lidarr_partial,
        "wanted_hidden": hidden,
        "lidarr_progress": dict(fetched),
        "library_version": library_payload.get("library_version"),
        "include_unmonitored": bool(include_unmonitored),
        "timings": timings,
    }


_SOURCE_PROBE_TTL = 300.0
_source_probe_cache: Dict[str, Any] = {"at": 0.0, "fallbacks": None}


def _download_sources_status() -> Dict[str, Any]:
    """Whether slskd can run and which direct sources a fallback can use
    (ACQ-1/ACQ-5), so the UI can say so before a download starts. The source
    probes run subprocesses (``deno --version``), so they are cached for
    ``_SOURCE_PROBE_TTL`` seconds (QA #379 F6); the cheap config checks are not."""
    fallbacks = _source_probe_cache["fallbacks"]
    if fallbacks is None or time.monotonic() - _source_probe_cache["at"] > _SOURCE_PROBE_TTL:
        fallbacks = {}
        for source in ("ytdlp", "soundcloud", "spotiflac"):
            reason = _direct_source_unavailable_reason(source)
            fallbacks[source] = {"available": not reason, "reason": reason}
        _source_probe_cache.update(at=time.monotonic(), fallbacks=fallbacks)
    return {
        "slskd_configured": slskd_configured(),
        "slskd_error": "" if slskd_configured() else SLSKD_NOT_CONFIGURED,
        "fallback_chain": _slskd_fallback_methods(),
        "fallbacks": copy.deepcopy(fallbacks),
    }


# ── Find Music list snapshot (F7/F8, ACQ-10) ──
#
# The list is built only by the acquisition-queue-build job; requests read the
# last good snapshot. A failed or cancelled build never replaces it.

ACQ_QUEUE_JOB_TYPE = "acquisition-queue-build"
ACQ_QUEUE_MAX_AGE = 6 * 3600.0  # older than this, a read starts a background rebuild
_ACQ_QUEUE_RETRY_AFTER = 300.0  # after a failed build, reads wait this long before retrying
_ACQ_QUEUE_CACHE_FILE = WEB_MANAGER_DATA_DIR / "acquisition_queue_cache.json"
_LIDARR_NOT_CONFIGURED = "LIDARR_API_KEY not configured"

_acq_queue_lock = threading.Lock()
# snapshot: {"items", "counts", "library_error", "wanted_error", "library_version",
# "include_unmonitored", "built_at", "build_seconds"} -- never mutated once published.
_acq_queue: Dict[str, Any] = {"snapshot": None, "loaded": False, "job_id": "",
                              "last_error": "", "last_error_at": 0.0,
                              # F2/ARCH-028: rows our own downloads finished, as
                              # (time, keys, mbid, album_id); a build that started
                              # earlier drops them too. absorb_refresh_until: the next
                              # Refresh before then reuses the patched snapshot.
                              "done": [], "absorb_refresh_until": 0.0}
# A Refresh this soon after a download patched the list reuses the list (F2).
_ACQ_QUEUE_REFRESH_ABSORB = 120.0


def _acq_queue_load() -> None:
    """Read the persisted snapshot once per process (so a restart serves the
    last list at once). Caller holds ``_acq_queue_lock``."""
    if _acq_queue["loaded"]:
        return
    _acq_queue["loaded"] = True
    try:
        data = json.loads(_ACQ_QUEUE_CACHE_FILE.read_text(encoding="utf-8"))
        built_at = data.get("built_at") if isinstance(data, dict) else None
        # QA #385 N1: a valid-JSON file with a bad field must read as absent, not 500 every GET.
        if (isinstance(built_at, (int, float)) and not isinstance(built_at, bool)
                and math.isfinite(built_at) and built_at > 0
                and isinstance(data.get("items"), list) and all(isinstance(r, dict) for r in data["items"])):
            _acq_queue["snapshot"] = data
        else:
            _app_logger.warning("Find Music snapshot ignored: unexpected content")
    except FileNotFoundError:
        pass
    except Exception as exc:
        _app_logger.warning("Find Music snapshot could not be read: %s", type(exc).__name__)


def _acq_queue_save(snapshot: Dict[str, Any]) -> None:
    try:
        _ACQ_QUEUE_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        config_layers.replace_private_file(  # mkstemp (O_EXCL, 0600) + os.replace
            _ACQ_QUEUE_CACHE_FILE, json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")))
    except Exception as exc:  # the in-memory snapshot still serves
        _app_logger.warning("Find Music snapshot could not be saved: %s", type(exc).__name__)


_acq_queue_save_lock = threading.Lock()


def _acq_queue_persist() -> None:
    """Write the current snapshot. Writers are serialised and each writes the
    latest, so the file never ends on an older list; readers never wait on it."""
    with _acq_queue_save_lock:
        with _acq_queue_lock:
            snap = _acq_queue["snapshot"]
        if snap is not None:
            _acq_queue_save(snap)


def acquisition_queue_snapshot() -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """``(snapshot or None, cache status)``. Never builds anything."""
    with _acq_queue_lock:
        _acq_queue_load()
        snap, job_id = _acq_queue["snapshot"], _acq_queue["job_id"]
        last_error, last_error_at = _acq_queue["last_error"], _acq_queue["last_error_at"]
    job = jobs.get(job_id) if job_id else None
    refreshing = bool(job is not None and job.status == "running")
    built_at = float(snap["built_at"]) if snap else None
    age = max(0.0, time.time() - built_at) if built_at else None
    if snap is None:
        state = "building" if refreshing else ("failed" if last_error else "empty")
    elif last_error and last_error_at >= (built_at or 0):
        state = "failed"
    else:
        state = "stale" if age > ACQ_QUEUE_MAX_AGE else "ready"
    return snap, {
        "state": state,
        "built_at": built_at,
        "age_seconds": int(age) if age is not None else None,
        "build_seconds": snap.get("build_seconds") if snap else None,
        "max_age_seconds": int(ACQ_QUEUE_MAX_AGE),
        "job_id": job_id or None,
        "refreshing": refreshing,
        "last_error": last_error,
        "last_error_at": last_error_at or None,
        "include_unmonitored": bool(snap.get("include_unmonitored")) if snap else False,
    }


def _acq_queue_build_job(force: bool, include_unmonitored: bool,
                         reuse_library: bool = False) -> Callable[..., Dict[str, Any]]:
    def _do(log, cancel_event, update_state):
        # A Lidarr wanted list too long for one budget is read in rounds: each
        # round resumes the saved walk, then publishes the list with every row
        # read so far, so Find Music fills in while the walk goes on.
        started = time.time()
        reuse = reuse_library
        for round_no in range(1, _LIDARR_WALK_MAX_ROUNDS + 1):
            result = _round(log, cancel_event, update_state, started, force and round_no == 1, reuse)
            if result.get("wanted_error") != LIDARR_WANTED_OVER_BUDGET or not result.get("lidarr_pages"):
                return result  # complete, failed, or no page read this round: stop
            if round_no < _LIDARR_WALK_MAX_ROUNDS:
                log.append(f"Lidarr wanted list: {result.get('lidarr_rows') or 0:,} of "
                           f"{result.get('lidarr_total') or 0:,} read so far; continuing")
            reuse = True  # later rounds re-merge against the library side already read
        return result

    def _round(log, cancel_event, update_state, started, force_now, reuse):
        log.append(f"Building the Find Music list (library refresh: {'yes' if force_now else 'no'}, "
                   f"unmonitored: {'yes' if include_unmonitored else 'no'})")
        try:
            payload = _build_acquisition_queue_payload(force_now, include_unmonitored=include_unmonitored,
                                                       update_state=update_state, cancel=cancel_event.is_set,
                                                       reuse_library=reuse)
        except Exception:
            with _acq_queue_lock:
                _acq_queue.update(last_error="The Find Music list could not be built", last_error_at=time.time())
            raise
        for name, seconds in (payload.get("timings") or {}).items():
            log.append(f"  {name}: {seconds:.1f} s")
        if payload.get("wanted_error") == LIDARR_WANTED_CANCELLED or cancel_event.is_set():
            raise RuntimeError("cancelled")  # the previous snapshot stays
        wanted_error = _s(payload.get("wanted_error") or "")
        # A Lidarr failure degrades to the library side: the list is built from
        # the Beets rows and the Lidarr part is marked unavailable (carried on
        # the snapshot as wanted_error, which the Find Music tab shows). One
        # optional provider being slow or down must not discard the completed
        # library work or fail the whole job. Only a library error -- which
        # leaves nothing to show -- is a hard failure. "Lidarr not configured"
        # is a setup state, shown without the error styling.
        library_error = _s(payload.get("library_error") or "")
        if library_error:
            with _acq_queue_lock:
                _acq_queue.update(last_error=library_error, last_error_at=time.time())
            return {"ok": False, "error": f"Find Music list not updated: {library_error}"}
        if wanted_error and wanted_error != _LIDARR_NOT_CONFIGURED:
            if payload.get("lidarr_rows_cached"):
                _app_logger.warning("Find Music kept earlier Lidarr wanted rows: %s", wanted_error)
                with _acq_queue_lock:
                    good = _acq_lidarr_snapshot_fields(payload, _acq_queue["snapshot"])["lidarr_last_good"]
                kept = ("keeping the last good Lidarr list" if good
                        else "listing the albums read so far or from an earlier, incomplete read")
                log.append(f"Lidarr wanted list unavailable ({wanted_error}); {kept} "
                           f"({len(payload.get('lidarr_rows') or [])} album(s))")
            else:
                _app_logger.warning("Find Music built from the library side only: %s", wanted_error)
                log.append(f"Lidarr wanted list unavailable ({wanted_error}); showing the library side only")
        # A download that finished while this build ran may predate its library
        # read, so its row may be stale. But the read may also be newer than the
        # completion (a track deleted since): a row leaves only when the
        # library, read again now, shows it complete (#889 review round 8).
        # The last check that finds nothing unchecked and the publish are one
        # critical section, so a marker cannot slip in between (round 9). A
        # read covers only the markers seen before it; a row with a newer
        # marker is read again (round 10).
        covered: Dict[str, frozenset] = {}
        checked: Dict[str, bool] = {}
        while True:
            with _acq_queue_lock:
                done = [d for d in _acq_queue["done"] if d[0] >= started]
                stale = []
                for row in payload["items"]:
                    marks = frozenset(d for d in done if _acq_done_matches(row, d))
                    if marks and not marks <= covered.get(row["key"], frozenset()):
                        stale.append((row, marks))
                if not stale:
                    snapshot = _acq_publish_build(payload, done, checked, wanted_error, include_unmonitored,
                                                  started)
                    break
            for row, marks in stale:  # library reads, outside the lock
                checked[row["key"]] = _acq_row_complete_now(row)
                covered[row["key"]] = marks
        _acq_queue_persist()
        degraded = bool(wanted_error and wanted_error != _LIDARR_NOT_CONFIGURED)
        suffix = " (Lidarr wanted list unavailable)" if degraded else ""
        log.append(f"Find Music list ready: {len(snapshot['items'])} row(s) in "
                   f"{snapshot['build_seconds']} s{suffix}")
        result = {"ok": True, "total": len(snapshot["items"]), "build_seconds": snapshot["build_seconds"],
                  "wanted_error": wanted_error, "degraded": degraded}
        if degraded:  # F6: the Jobs page shows "Partial", never a plain success
            result.update(_acq_partial_outcome(payload, snapshot, wanted_error))
            log.append(f"Partial: {result['partial_summary']}")
        return result
    return _do


def _acq_partial_outcome(payload: Dict[str, Any], snapshot: Dict[str, Any], wanted_error: str) -> Dict[str, Any]:
    """The result fields of a build whose Lidarr side failed (F6): scalars
    the job list keeps (result_summary), and a plain summary for the log."""
    got = payload.get("lidarr_progress") or {}
    pages, rows, total = int(got.get("pages") or 0), int(got.get("rows") or 0), int(got.get("total") or 0)
    good_at = (snapshot.get("lidarr_last_good") or {}).get("fetched_at")
    over_budget = wanted_error == LIDARR_WANTED_OVER_BUDGET
    text = (f"the Lidarr wanted list stopped at the {LIDARR_WANTED_DEADLINE_SECONDS // 60}-minute limit after "
            f"{pages} page(s) ({rows:,} of {total:,} wanted albums)" if over_budget
            else f"the Lidarr wanted list could not be read ({wanted_error})")
    kept = "kept from the last good list" if snapshot.get("lidarr_last_good") else "from an earlier, incomplete read"
    text += (f"; Find Music lists library albums and the Lidarr albums read so far or {kept}"
             if payload.get("lidarr_rows_cached") else "; Find Music lists library albums only")
    if good_at:
        text += "; the last complete Lidarr list is from " + time.strftime("%Y-%m-%d %H:%M", time.localtime(good_at))
    return {"outcome": "partial", "reason_code": "lidarr_over_budget" if over_budget else "lidarr_wanted_failed",
            "lidarr_pages": pages, "lidarr_rows": rows, "lidarr_total": total,
            "lidarr_deadline_seconds": LIDARR_WANTED_DEADLINE_SECONDS if over_budget else None,
            "lidarr_last_good_at": good_at, "lidarr_rows_shown": len(payload.get("lidarr_rows") or []),
            "partial_summary": text}


def _acq_publish_build(payload: Dict[str, Any], done: List[Any], checked: Dict[str, bool], wanted_error: str,
                       include_unmonitored: bool, started: float) -> Dict[str, Any]:
    """Publish a finished build. Caller holds ``_acq_queue_lock`` and has
    re-read every row a completion marker in ``done`` would remove; only
    rows the library showed complete leave (#889 review rounds 8-9)."""
    items = [row for row in payload["items"]
             if not (checked.get(row["key"]) and any(_acq_done_matches(row, d) for d in done))]
    snapshot = {
        **_acq_lidarr_snapshot_fields(payload, _acq_queue["snapshot"]),
        "items": items,
        "counts": _acq_queue_counts(items),
        # ponytail: the raw rows roughly double the snapshot file; keep only ids if it grows too large.
        "lidarr_rows": list(payload.get("lidarr_rows") or []),
        "lidarr_rows_cached": bool(payload.get("lidarr_rows_cached")),
        "lidarr_partial": payload.get("lidarr_partial"),
        "wanted_hidden": payload.get("wanted_hidden"),
        "library_error": "",
        "wanted_error": wanted_error,
        "library_version": payload.get("library_version"),
        "include_unmonitored": bool(include_unmonitored),
        "built_at": time.time(),
        "build_seconds": round(time.time() - started, 1),
    }
    _acq_queue.update(snapshot=snapshot, loaded=True, last_error="", last_error_at=0.0, done=done)
    return snapshot


def _acq_lidarr_snapshot_fields(payload: Dict[str, Any], previous: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The Lidarr fields a snapshot stores (WB-01 T1.2): this fetch's count
    and time, and the last successful fetch, carried over a failed one."""
    count = payload.get("wanted_count")
    fetched_at = payload.get("lidarr_fetched_at")
    if not payload.get("wanted_error") and isinstance(count, int):
        last_good = {"wanted_count": count, "fetched_at": fetched_at}
    else:
        prev = previous or {}
        last_good = prev.get("lidarr_last_good")
        if not prev.get("wanted_error") and isinstance(prev.get("wanted_count"), int):
            last_good = {"wanted_count": prev["wanted_count"], "fetched_at": prev.get("lidarr_fetched_at")}
    return {"wanted_count": count, "lidarr_fetched_at": fetched_at, "lidarr_last_good": last_good}


def _acq_cached_lidarr_rows(snap: Optional[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    """The last good Lidarr wanted rows a snapshot holds, or None when it has none.

    Snapshots written before ``lidarr_rows`` existed give the Lidarr rows of
    their list instead (each item's ``wanted``), so the first build after an
    upgrade still has something to fall back on."""
    if not snap:
        return None
    rows = snap.get("lidarr_rows")
    if isinstance(rows, list):
        rows = [row for row in rows if isinstance(row, dict)]
    elif snap.get("lidarr_last_good") or isinstance(snap.get("wanted_count"), int):
        rows = [item["wanted"] for item in snap.get("items") or []
                if isinstance(item, dict) and isinstance(item.get("wanted"), dict)]
    else:
        return None
    if not rows and snap.get("wanted_error") and not snap.get("lidarr_last_good"):
        return None  # never fetched successfully: unknown, not "nothing wanted"
    return rows


def lidarr_wanted_from_snapshot() -> Tuple[Optional[List[Dict[str, Any]]], str, Dict[str, Any]]:
    """``(rows or None, latest fetch error, lidarr status)`` from the Find Music
    snapshot. Never contacts Lidarr: a request thread must not wait on a paged
    fetch that may take minutes. A missing or stale snapshot starts the
    background build (the same job Find Music uses)."""
    ensure_acquisition_queue_fresh()
    snap, cache = acquisition_queue_snapshot()
    status = acquisition_lidarr_status(snap)
    # A snapshot from before lidarr_rows existed only has its list's Lidarr rows: a subset.
    status["rows_reconstructed"] = bool(snap) and not isinstance(snap.get("lidarr_rows"), list)
    status["job_id"] = cache.get("job_id")
    status["refreshing"] = bool(cache.get("refreshing"))
    return _acq_cached_lidarr_rows(snap), _s((snap or {}).get("wanted_error")), status


def acquisition_lidarr_status(snap: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """lidarr_wanted_status for the snapshot GET /api/acquisition/queue serves."""
    snap = snap or {}
    if "wanted_count" not in snap:  # no list yet, or one built before this status existed
        return lidarr_wanted_status(error=_s(snap.get("wanted_error")) or (
            "The Lidarr wanted list has not been fetched yet" if not snap else
            "This list was built before Lidarr status was recorded; refresh it"),
            wanted_count=None, fetched_at=None)
    good = snap.get("lidarr_last_good") or {}
    status = lidarr_wanted_status(error=_s(snap.get("wanted_error")), wanted_count=snap.get("wanted_count"),
                                  fetched_at=snap.get("lidarr_fetched_at"),
                                  last_good_count=good.get("wanted_count"), last_good_at=good.get("fetched_at"))
    # True when the list's Lidarr rows are last_good's, kept because this fetch failed.
    status["rows_from_last_good"] = bool(snap.get("lidarr_rows_cached"))
    # The fetch stopped part-way (the next one resumes): {"rows": read so far, "total": Lidarr's count}.
    partial = snap.get("lidarr_partial")
    status["partial"] = partial if snap.get("wanted_error") and isinstance(partial, dict) else None
    return status


def retry_lidarr_wanted() -> Tuple[str, bool]:
    """Fetch the Lidarr wanted list again and re-merge it with the library
    side the last build read (``force=False``: the cached library payload,
    no new library walk). Joins a build already running."""
    with _acq_queue_lock:
        _acq_queue_load()
        snap = _acq_queue["snapshot"]
    return start_acquisition_queue_build(force=False, reuse_library=True,
                                         include_unmonitored=bool((snap or {}).get("include_unmonitored")))


def start_acquisition_queue_build(*, force: bool = False, include_unmonitored: bool = False,
                                  reuse_library: bool = False) -> Tuple[str, bool]:
    """Start the snapshot job; ``(job_id, already_running)``. A build already
    running is returned, never duplicated (dedupe_key)."""
    try:
        job = jobs.start_python(
            _acq_queue_build_job(force, include_unmonitored, reuse_library),
            label="Find Music: retry Lidarr" if reuse_library else "Find Music: build list",
            metadata={"type": ACQ_QUEUE_JOB_TYPE, "category": "acquisition", "mutating": False,
                      "dedupe_key": ACQ_QUEUE_JOB_TYPE, "include_unmonitored": bool(include_unmonitored),
                      "force": bool(force), "lidarr_retry": bool(reuse_library)},
        )
        job_id, running = job.job_id, False
    except DuplicateJobError as exc:
        job_id, running = exc.job.job_id, True
    with _acq_queue_lock:
        _acq_queue["job_id"] = job_id
    return job_id, running


def _acq_row_complete_now(row: Dict[str, Any]) -> bool:
    """A fresh library read: is this Find Music row's album complete now?
    Anything uncertain (unreadable library, no identity) is "no", so the row
    stays listed until a later read shows it complete (#889 review round 8)."""
    local = row.get("local") or {}
    try:
        album_id = int(local.get("album_id") or 0)
        mbid = _s(local.get("mb_albumid") or row.get("mbid"))
        if album_id:
            check = _acq_verify_in_library(album_id, mbid)
            return check["check"] == "verified" and not check["missing"]
        rgid = _s(local.get("mb_releasegroupid") or (row.get("wanted") or {}).get("mb_releasegroupid"))
        return acq_retry_library_state(mbid, rgid)["reason"] == "already_present"
    except Exception:
        return False


def _acq_done_matches(row: Dict[str, Any], done: Tuple[float, frozenset, str, int]) -> bool:
    _, keys, mbid, album_id = done
    return (_s(row.get("key")) in keys
            or bool(mbid and _s(row.get("mbid")).strip().lower() == mbid)
            or bool(album_id and int((row.get("local") or {}).get("album_id") or 0) == album_id))


def acquisition_queue_mark_done(*, keys: Any = (), mbid: Any = "", album_id: Any = 0) -> int:
    """A download+import finished: drop its rows from the snapshot now, instead
    of a full rebuild (F2, ARCH-028), and let the Refresh the UI sends next reuse
    the patched list. Returns the number of rows removed."""
    try:
        album_id = int(album_id or 0)
    except (TypeError, ValueError):
        album_id = 0
    entry = (time.time(), frozenset(_s(k) for k in keys if _s(k)), _s(mbid).strip().lower(), album_id)
    if not (entry[1] or entry[2] or entry[3]):
        return 0
    with _acq_queue_lock:
        _acq_queue_load()
        _acq_queue["done"] = _acq_queue["done"][-499:] + [entry]
        snap = _acq_queue["snapshot"]
        if snap is None:
            return 0
        items = [row for row in snap.get("items") or [] if not _acq_done_matches(row, entry)]
        removed = len(snap.get("items") or []) - len(items)
        if removed or entry[1]:
            _acq_queue["absorb_refresh_until"] = time.time() + _ACQ_QUEUE_REFRESH_ABSORB
        if removed:
            # A new dict: published snapshots are never mutated.
            _acq_queue["snapshot"] = dict(snap, items=items, counts=_acq_queue_counts(items))
    if removed:
        _acq_queue_persist()
    return removed


def download_entered_library(result: Any) -> bool:
    """True only when a download job's child import put an album into the
    library: the reimport job returns ``album_ids`` only on that path, while a
    Pending Review outcome raises, and an in-place repair, an already-complete
    album or "no useful missing tracks" returns none (QA #398 N6)."""
    if not isinstance(result, dict) or not result.get("imported"):
        return False
    inner = result.get("import_result")
    return isinstance(inner, dict) and bool(inner.get("album_ids"))


def _mark_queue_done_after(fn: Callable[..., Any], *, mbid: str, album_id: int) -> Callable[..., Any]:
    """Wrap a download job: once it has put the album into the library, its
    Find Music row is done (F2)."""
    def _job(log, cancel_event=None, update_state=None):
        result = _call_job_fn(fn, log, cancel_event, update_state)
        if _download_completed_album(result, mbid):
            acquisition_queue_mark_done(mbid=mbid, album_id=album_id)
        return result
    return _job


def _download_completed_album(result: Any, mbid: str) -> bool:
    """True only when the download put an album into the library AND reading
    it back shows every track of the release (#889 review round 3): a partial
    import keeps its Find Music row, it still needs tracks."""
    if not download_entered_library(result):
        return False
    inner = result["import_result"]
    ids = [int(a) for a in inner.get("album_ids") or [] if _s(a).isdigit()]
    if not ids:
        return False
    check = _acq_verify_in_library(ids[0], _s(inner.get("mb_albumid") or mbid))
    return check["check"] == "verified" and not check["missing"]


def refresh_acquisition_queue(*, include_unmonitored: bool = False,
                               after_download: bool = False) -> Tuple[Optional[str], bool, bool]:
    """POST Refresh: ``(job_id, already_running, reused)``. The first
    ``after_download`` Refresh within _ACQ_QUEUE_REFRESH_ABSORB of a download
    patch reuses the patched snapshot (the UI refreshes after every finished
    download, F2); any other Refresh, a user's click included, starts (or
    joins) a full build (QA #398 N5)."""
    with _acq_queue_lock:
        _acq_queue_load()
        snap = _acq_queue["snapshot"]
        reuse = (after_download and snap is not None and time.time() < _acq_queue["absorb_refresh_until"]
                 and time.time() - float(snap.get("built_at") or 0) <= ACQ_QUEUE_MAX_AGE
                 and (bool(snap.get("include_unmonitored")) or not include_unmonitored))
        _acq_queue["absorb_refresh_until"] = 0.0
    if reuse:
        return None, False, True
    job_id, running = start_acquisition_queue_build(force=True, include_unmonitored=include_unmonitored)
    return job_id, running, False


def ensure_acquisition_queue_fresh(*, include_unmonitored: bool = False) -> None:
    """Stale-while-revalidate: start a background build when the snapshot is
    missing, older than ACQ_QUEUE_MAX_AGE or lacks the unmonitored rows asked
    for -- unless one is running or a build failed under _ACQ_QUEUE_RETRY_AFTER ago."""
    snap, cache = acquisition_queue_snapshot()
    if cache["refreshing"]:
        return
    if cache["last_error_at"] and time.time() - cache["last_error_at"] < _ACQ_QUEUE_RETRY_AFTER:
        return
    had_unmonitored = cache["include_unmonitored"]
    if snap is None or cache["state"] == "stale" or (include_unmonitored and not had_unmonitored):
        start_acquisition_queue_build(include_unmonitored=include_unmonitored or had_unmonitored)
    elif (lidarr_wanted_walk_pending() and (cache["age_seconds"] or 0) >= _ACQ_QUEUE_RETRY_AFTER):
        # An unfinished Lidarr walk (a build stopped or the app restarted): resume
        # it against the library side already read. Never a new walk, never a library scan.
        start_acquisition_queue_build(reuse_library=True, include_unmonitored=had_unmonitored)


_ACQ_QUEUE_SOURCES = ("all", "beets", "lidarr", "merged", "unmonitored")


def _acq_row_album_type(row: Dict[str, Any]) -> str:
    """Lidarr's albumType, else Beets' albumtype, lower case; "unknown" if neither."""
    wanted = row.get("wanted") or {}
    local = row.get("local") or {}
    return _s(wanted.get("type") or local.get("albumtype") or "").strip().lower() or "unknown"


def _acq_row_unmonitored(row: Dict[str, Any]) -> bool:
    wanted = row.get("wanted") or {}
    return bool(wanted) and wanted.get("monitored", True) is False


def acquisition_queue_page(items: List[Dict[str, Any]], *, search: str = "", source: str = "all",
                           album_types: Optional[set] = None, include_unmonitored: bool = False,
                           sort: str = "sort_key") -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Filter and sort snapshot rows: ``(rows, album_type_counts)``. The
    album-type counts are over the rows every other filter keeps."""
    needle = search.casefold()
    show_unmonitored = include_unmonitored or source == "unmonitored"
    kept: List[Dict[str, Any]] = []
    type_counts: Dict[str, int] = {}
    for row in items:
        sources = row.get("sources") or []
        if not show_unmonitored and _acq_row_unmonitored(row) and not row.get("local"):
            continue
        if source == "merged" and len(sources) < 2:
            continue
        if source == "unmonitored" and not ("lidarr" in sources and _acq_row_unmonitored(row)):
            continue
        if source in ("beets", "lidarr") and source not in sources:
            continue
        if needle and not any(needle in _s(row.get(field) or "").casefold()
                              for field in ("artist", "album", "year", "mbid")):
            continue
        kind = _acq_row_album_type(row)
        type_counts[kind] = type_counts.get(kind, 0) + 1
        if album_types and kind not in album_types:
            continue
        kept.append(row)
    if sort == "year_desc":  # stable: equal years keep the snapshot's sort_key order
        kept.sort(key=lambda row: _s(row.get("year") or "0000"), reverse=True)
    return kept, type_counts


_ACQ_DOWNLOAD_ALL_LAST_FILE = Path("/config/acquisition_download_all_last.json")


def _acq_download_payload(item: Dict[str, Any], method: str,
                          try_source_fallback: bool) -> Dict[str, Any]:
    local = item.get("local") or {}
    mbid = _s(item.get("mbid") or local.get("mb_albumid") or "")
    existing_album_id = int(local.get("album_id") or 0)
    payload: Dict[str, Any] = {
        "artist": _s(item.get("artist") or ""),
        "albumartist": _s(item.get("artist") or ""),
        "album": _s(item.get("album") or ""),
        "year": _s(item.get("year") or ""),
        "mb_albumid": mbid,
        "existing_album_id": existing_album_id,
        "method": method,
        "auto_import": True,
    }
    track_count = int(local.get("expected_track_count") or local.get("track_count") or 0)
    if track_count:
        payload["track_count"] = track_count
    if method == "slskd" and try_source_fallback:
        payload["try_ytdlp_fallback"] = True
        payload["try_source_fallback"] = True
    return payload


def _acq_start_download_job(payload: Dict[str, Any]) -> str:
    resp = start_album_download(payload)
    data = _json_from_flask_response(resp)
    if not data.get("ok") or not data.get("job_id"):
        raise RuntimeError(data.get("error") or "failed to start download job")
    return _s(data["job_id"])


def _acq_trim_batch_log(log: List[str], keep: int = 1200) -> None:
    if len(log) <= keep:
        return
    marker = f"[older acquisition batch log trimmed: kept last {keep} line(s)]"
    del log[:-keep]
    if not log or log[0] != marker:
        log.insert(0, marker)


def _acq_download_all_record(label: str,
                             metadata: Dict[str, Any],
                             result: Dict[str, Any],
                             log: List[str],
                             *,
                             status: str,
                             job_id: str = "",
                             error: str = "") -> Dict[str, Any]:
    record = {
        "job_id": job_id,
        "label": label,
        "status": status,
        "created_at": time.time(),
        "finished_at": time.time(),
        "metadata": dict(metadata or {}),
        "result": copy.deepcopy(result or {}),
        "log": list(log[-200:]),
        "log_lines": len(log),
        "returncode": 0 if status == "success" else 1,
    }
    if error:
        record["error"] = error
    return record


def _save_acq_download_all_last(record: Dict[str, Any]) -> None:
    try:
        _ACQ_DOWNLOAD_ALL_LAST_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _ACQ_DOWNLOAD_ALL_LAST_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_ACQ_DOWNLOAD_ALL_LAST_FILE)
    except Exception:
        pass


def _load_acq_download_all_last() -> Optional[Dict[str, Any]]:
    try:
        if not _ACQ_DOWNLOAD_ALL_LAST_FILE.exists():
            return None
        data = json.loads(_ACQ_DOWNLOAD_ALL_LAST_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ── Download All batch (WB-01 T1.1) ─────────────────────────────────────────
# One batch job owns one structured state (acquisition_batch); every row names
# its own child download job and import job, and "imported" is read back from
# the library, never inferred from a child job's success.

ACQ_BATCH_JOB_TYPE = "acquisition-download-all"


def _acq_parent_job_id(payload: Dict[str, Any]) -> str:
    value = _s((payload or {}).get("parent_job_id")).strip().lower()
    return value if re.fullmatch(r"[0-9a-f]{32}", value) else ""


def acq_batch_entry(item: Dict[str, Any], method: str, try_source_fallback: bool) -> Dict[str, Any]:
    """A Find Music row as a batch entry: its identity and the exact child request."""
    local = item.get("local") or {}
    wanted = item.get("wanted") or {}
    return {
        "key": _s(item.get("key") or ""),
        "artist": _s(item.get("artist") or ""),
        "album": _s(item.get("album") or ""),
        "year": _s(item.get("year") or ""),
        "mbid": _acq_item_mbid(item),
        "release_group_id": _s(local.get("mb_releasegroupid") or wanted.get("mb_releasegroupid") or ""),
        # A wanted-only row has nothing local yet.
        "local_track_count": int(local.get("track_count") or 0) if local else 0,
        "expected_track_count": int(local.get("expected_track_count") or 0) or None,
        "payload": _acq_download_payload(item, method, try_source_fallback),
    }


def _acq_verify_in_library(album_id: int, mbid: str) -> Dict[str, Any]:
    """Read the album back from the library: ``check`` is ``verified`` (tracks
    compared with the selected release's tracklist), ``album_only`` (album is
    there, tracklist unavailable), ``missing`` or ``unavailable``."""
    try:
        comp = _album_mb_completeness(album_id, mbid if _MB_UUID_RE.match(_s(mbid).lower()) else "", None)
        missing = [{"disc": int(t.get("disc") or 1), "track": int(t.get("track") or 0),
                    "title": _s(t.get("title")), "mb_trackid": _s(t.get("mb_trackid"))}
                   for t in comp.get("missing") or []]
        return {"check": "verified", "expected": int(comp.get("expected_count") or 0),
                "in_library": int(comp.get("in_library") or 0), "missing": missing, "error": ""}
    except Exception as ex:
        error = _redact_security_text(str(ex))[:300]
    try:
        # Only Beets' explicit "not found" is "missing"; a malformed or
        # unreadable answer is "unavailable" (#889 review round 5).
        present = beets_adapter.get_album_strict(int(album_id)) is not None
    except Exception as ex:
        return {"check": "unavailable", "error": f"{error}; {_redact_security_text(str(ex))[:200]}"}
    return {"check": "album_only" if present else "missing", "error": error}


def _acq_positive_album_id(album: Any) -> int:
    """The album row's id, or ValueError: a row without a positive integer id
    cannot rule the album out, so the whole lookup is unusable (#889 review)."""
    raw = album.get("id") if isinstance(album, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, (int, str)) or not _s(raw).strip().isdigit() or int(raw) <= 0:
        raise ValueError("album row without a valid id")
    return int(raw)


def acq_retry_library_state(mbid: str, rgid: str, recorded_album_id: int = 0) -> Dict[str, Any]:
    """The album's state in the library *now*, before a batch row is retried:
    ``{"action": "queue"|"skip", "album_id", "reason", "local", "expected"}``.

    A row recorded as failed or interrupted may have been imported since;
    downloading it again would import a duplicate. The album is found by its
    release group (the canonical identity; a strict lookup, so a malformed
    answer is an error, not "no album") and read back with the batch's own
    check. ``local``/``expected`` are the fresh track counts the retried row
    starts from. Fails closed (#889 review): no valid release group, an
    unreadable library, several albums or an unverifiable tracklist skip the
    row with a reason; nothing uncertain is downloaded again. A recorded album
    id is used only while that album still exists in the same release group."""
    mbid, rgid = _s(mbid).strip().lower(), _s(rgid).strip().lower()

    def skip(reason: str, album_id: int = 0) -> Dict[str, Any]:
        return {"action": "skip", "album_id": album_id, "reason": reason, "local": None, "expected": None}

    if not _MB_UUID_RE.match(rgid):
        return skip("identity_missing")
    try:
        found = beets_adapter.find_albums_by_releasegroupid_strict(rgid)
        ids = {_acq_positive_album_id(a) for a in found}
        if recorded_album_id and int(recorded_album_id) not in ids:
            # A stale id: the album is gone, or the id now names another album.
            record = beets_adapter.get_album_strict(int(recorded_album_id))
            if isinstance(record, dict) and _s(record.get("mb_releasegroupid")).strip().lower() == rgid:
                ids.add(int(recorded_album_id))
    except Exception:
        return skip("library_unavailable")
    if not ids:
        return {"action": "queue", "album_id": 0, "reason": "", "local": 0, "expected": None}
    if len(ids) > 1:
        return skip("library_ambiguous")
    album_id = next(iter(ids))
    check = _acq_verify_in_library(album_id, mbid)
    if check["check"] == "missing":
        return {"action": "queue", "album_id": 0, "reason": "", "local": 0, "expected": None}
    if check["check"] == "album_only":
        # The album is there but its tracklist cannot be read right now: a
        # verification outage, not a final answer, so the skip stays
        # retryable (#889 review round 6).
        return skip("tracks_unreadable", album_id)
    if check["check"] != "verified":
        return skip("library_unavailable", album_id)
    if not check["missing"]:
        return dict(skip("already_present", album_id), local=check["in_library"], expected=check["expected"])
    return {"action": "queue", "album_id": album_id, "reason": "",
            "local": check["in_library"], "expected": check["expected"]}


def _acq_finish_pre_start_skip(item: Dict[str, Any], now: Dict[str, Any], log: List[str]) -> None:
    """Finish a row that a pre-start check kept from downloading (the retry
    route's read, or the batch's own read right before the row): no child job
    is started. ``now`` is acq_retry_library_state's answer (or its shape)."""
    reason = _s(now.get("reason"))
    item["library"]["album_id"] = int(now.get("album_id") or 0)
    if now.get("local") is not None:
        item["tracks"].update(local_before=now["local"], local_after=now["local"],
                              expected=now.get("expected"), verified=True)
    if reason == "already_present":
        acquisition_batch.finish(item, "already_present", reason_code="already_present",
                                 stage="verified_in_library")
    else:
        if reason not in acquisition_batch.ACQUISITION_REASON_CODES:
            reason = "library_unavailable"  # an unknown answer is no safe answer
        acquisition_batch.finish(item, "skipped", reason_code=reason, error=acquisition_batch.failure_reason(reason))
    log.append(f"  SKIPPED before download ({reason}): {item['artist']} - {item['album']}")


def _acq_recheck_retry_row(item: Dict[str, Any], log: List[str]) -> bool:
    """Read the library again immediately before a retried row's child job
    starts (#889 review): an earlier row of this batch, another job or the
    user may have imported the album meanwhile. True when the row should
    still download; its payload and starting track counts are then fresh."""
    payload = item["payload"]
    try:
        recorded = int(payload.get("existing_album_id") or 0)
    except (TypeError, ValueError):
        recorded = 0
    now = acq_retry_library_state(item.get("mbid") or payload.get("mb_albumid"),
                                  item.get("release_group_id"), recorded)
    item["library"]["album_id"] = now["album_id"]
    if now["action"] != "queue":
        _acq_finish_pre_start_skip(item, now, log)
        return False
    payload.pop("existing_album_id", None)
    if now["album_id"]:
        payload["existing_album_id"] = now["album_id"]
    item["tracks"].update(local_before=now["local"])
    if now["expected"] is not None:
        item["tracks"]["expected"] = now["expected"]
    return True


def _acq_pending_review_for(item: Dict[str, Any], since: float) -> Optional[Dict[str, Any]]:
    """The Review row this album's download queued, if any (state, not log text)."""
    mbid = _s(item.get("mbid")).strip().lower()
    album_id = int((item.get("payload") or {}).get("existing_album_id") or 0)
    text = (_s(item.get("artist")).casefold(), _s(item.get("album")).casefold())
    try:
        rows = _load_pending_reviews(prune_resolved=False)
    except Exception:
        return None
    for row in rows:
        sug = row.get("suggestion") if isinstance(row, dict) else None
        if not isinstance(sug, dict):
            continue
        try:
            if float(row.get("added_at") or 0) + 1 < since:
                continue
        except (TypeError, ValueError):
            continue
        ids = {int(_s(v)) for v in [*(sug.get("existing_album_ids") or []), sug.get("recovery_existing_album_id")]
               if _s(v).isdigit()}
        if ((mbid and mbid in {_s(sug.get("rejected_mb_albumid")).lower(), _s(sug.get("mb_albumid")).lower()})
                or (album_id and album_id in ids)
                or (_s(sug.get("albumartist") or sug.get("artist")).casefold(),
                    _s(sug.get("album")).casefold()) == text):
            return {"id": _s(row.get("id") or ""), "added_at": row.get("added_at"),
                    "reason": _s(sug.get("reason"))[:300]}
    return None


_LIBRARY_SKIP_CODES = {"library_unavailable": "library_unavailable", "library_ambiguous": "group_conflict",
                       "identity_missing": "identity_unproven", "tracks_unreadable": "tracks_unreadable"}


def _acq_child_failure(child_id: str, exc: BaseException, cancelled: bool) -> Tuple[str, str]:
    """(reason_code, plain sentence) for a row whose child download failed:
    the child's own recorded code when it has one (#889 review round 11)."""
    child = jobs.get(child_id) if child_id else None
    state = (getattr(child, "state", None) or {}) if child is not None else {}
    code = _s(state.get("error_code"))
    if code in CHILD_SENTENCE_CODES:
        # The child's own sentence names the missing track(s).
        return code, _s(state.get("error_summary")) or acquisition_batch.failure_reason(code)
    if code in acquisition_batch.ACQUISITION_REASON_CODES:
        return code, acquisition_batch.failure_reason(code)
    code = _s(getattr(exc, "reason_code", ""))
    if code not in acquisition_batch.ACQUISITION_REASON_CODES and code != CHILD_OUTCOME_UNKNOWN:
        code = download_failure_code(exc, cancelled)
    return code, acquisition_batch.failure_reason(code)


def lidarr_album_search(album_ids: List[int], fetch_album: Callable[[int], Any],
                        send: Callable[[List[int]], Any]) -> Tuple[Dict[str, Any], int]:
    """Search Lidarr for albums (#889 review round 11, invariant I): under
    each album's release-group download lock, the library is read first. A
    complete album is not searched; an unreadable library, an unproven
    group or an album partly in the library is refused with a plain reason.
    Only the remaining albums go to Lidarr, in one command, and their groups
    are claimed while Lidarr grabs them (round 12, N8).

    Per album (security S4): a group another download holds, or an album
    Lidarr cannot return, skips only that album."""
    album_ids = list(dict.fromkeys(album_ids))
    groups: Dict[int, str] = {}
    results: List[Dict[str, Any]] = []

    def refuse(album_id: int, code: str) -> None:
        results.append({"album_id": album_id, "reason_code": code,
                        "reason": acquisition_batch.failure_reason(code)})
    for album_id in album_ids:
        try:
            record = fetch_album(album_id)
        except Exception as exc:
            _app_logger.warning("Search Lidarr: album %s could not be read: %s (HTTP %s)", album_id,
                                type(exc).__name__, getattr(exc, "code", None))
            refuse(album_id, "lidarr_unavailable")
            continue
        group = _s(record.get("foreignAlbumId") if isinstance(record, dict) else "").strip().lower()
        if _MB_UUID_RE.match(group):
            groups[album_id] = group
        else:
            refuse(album_id, "identity_unproven")
    allowed: List[int] = []
    sent: Any = None
    registry = job_contract.resource_locks()
    with contextlib.ExitStack() as stack:
        # One holder for every free group, no waiting: a busy group is dropped
        # and the rest tried again, so it skips only its own album.
        key_of = {job_contract.workflow_key(DOWNLOAD_RG_WORKFLOW + g): g for g in set(groups.values())}
        free = sorted(key_of)
        while free:
            try:
                stack.enter_context(job_contract.held("lidarr-album-search", keys=free, wait_seconds=0.0,
                                                      fail_fast_in_process=True))
                break
            except job_contract.WorkflowBusyError as exc:
                busy = getattr(exc.__cause__, "key", None)
                if busy not in free:
                    raise
                free.remove(busy)
        locked = {key_of[k] for k in free}
        for album_id, group in groups.items():
            # A group another download holds, or one any search (this one
            # included) already claimed, is not searched again (K2). No
            # Lidarr call under the locks (round 14, T1): a finished
            # search's claim is freed by the Find Music settle pass or a
            # download's gate, else at its expiry.
            if group not in locked or release_group_claim(group, check=False):
                refuse(album_id, "already_downloading")
                continue
            local = local_acquisition_refusal(group)
            if local:
                refuse(album_id, local[0])
                continue
            now = acq_retry_library_state("", group)
            if now["reason"] == "already_present":
                refuse(album_id, "already_complete")
            elif now["action"] != "queue":
                refuse(album_id, _LIBRARY_SKIP_CODES.get(now["reason"], "library_unavailable"))
            elif now["album_id"]:
                refuse(album_id, "partly_present")
            else:
                allowed.append(album_id)
        owner = f"{LIDARR_SEARCH_CLAIM_OWNER}:{uuid.uuid4().hex}"
        created: List[str] = []  # exactly the claims this call made (K1)
        sending = False

        def albums_of(group: str) -> List[int]:
            return [a for a in allowed if groups[a] == group]
        try:
            for group in sorted({groups[a] for a in allowed}):  # under the lock, before Lidarr starts
                key = release_group_claim_key(group)
                rec = registry.claim(key, owner, ttl=LIDARR_SEARCH_CLAIM_SECONDS, reason="lidarr_search_pending",
                                     data={"lidarr_album_ids": albums_of(group)})
                if rec.get("owner") != owner:
                    for album_id in albums_of(group):
                        allowed.remove(album_id)
                        refuse(album_id, "already_downloading")
                    continue
                created.append(key)
            if allowed:
                sending = True
                sent = send(allowed)
        except BaseException as exc:
            # Release only when Lidarr certainly did not take the command; a
            # timeout or unknown answer keeps the claims until they expire.
            if not sending or _lidarr_send_not_accepted(exc):
                for key in created:
                    registry.release_claim(key, owner)
            raise
        command_id = sent.get("id") if isinstance(sent, dict) else None
        if isinstance(command_id, int) and not isinstance(command_id, bool):
            for key in created:  # the command id lets Lidarr's state end the claim early (K4)
                group = key.split(":", 1)[1]
                registry.claim(key, owner, ttl=LIDARR_SEARCH_CLAIM_SECONDS, reason="lidarr_search_pending",
                               data={"lidarr_album_ids": albums_of(group), "command_id": command_id})
    body: Dict[str, Any] = {"ok": bool(allowed) or all(r["reason_code"] == "already_complete" for r in results),
                            "searched": allowed, "skipped": results}
    if allowed:
        # Only well-formed fields of Lidarr's answer reach the client (S4).
        command_id = sent.get("id") if isinstance(sent, dict) else None
        status = sent.get("status") if isinstance(sent, dict) else None
        body.update(command_id=command_id if isinstance(command_id, int) and not isinstance(command_id, bool)
                    else None,
                    status=status if isinstance(status, str) and 0 < len(status) <= 32 and status.isalnum()
                    else "queued")
    elif results:
        body.update(reason_code=results[0]["reason_code"], reason=results[0]["reason"],
                    error=results[0]["reason"])
    return body, 200 if body["ok"] else 409


def _acq_classify_result(item: Dict[str, Any], result: Any) -> None:
    """Set the row's outcome from what the child returned and what the library says."""
    payload = item.get("payload") or {}
    tracks = item["tracks"]
    if not isinstance(result, dict):
        acquisition_batch.finish(item, "failed", reason_code="download_failed",
                                 error=acquisition_batch.failure_reason("download_failed"))
        return
    if result.get("queued_for_review"):
        # Waiting for a decision in Review, not complete and not failed
        # (round 12, N2/N4).
        acquisition_batch.finish(item, "review", reason_code="queued_for_review",
                                 error=acquisition_batch.failure_reason("queued_for_review"), stage="awaiting_review")
        return
    if result.get("already_complete"):
        acquisition_batch.finish(item, "already_present", reason_code="already_complete")
        return
    if result.get("staged_for_slot_gate") or not result.get("imported"):
        item["wait_reason"] = ("Downloaded and staged for the metadata-slot verification gate"
                               if result.get("staged_for_slot_gate") else "Downloaded; not imported")
        acquisition_batch.finish(item, "transferred",
                                 reason_code="staged_for_slot_gate" if result.get("staged_for_slot_gate")
                                 else "not_imported")
        return
    inner = result.get("import_result") if isinstance(result.get("import_result"), dict) else {}
    album_ids = [int(a) for a in (inner.get("album_ids") or []) if _s(a).isdigit()]
    album_id = album_ids[0] if album_ids else int(result.get("existing_album_id") or payload.get("existing_album_id") or 0)
    if not album_id:
        acquisition_batch.finish(item, "failed", reason_code="not_imported",
                                 error=acquisition_batch.failure_reason("not_imported"))
        return
    check = _acq_verify_in_library(album_id, _s(inner.get("mb_albumid") or result.get("mb_albumid") or item.get("mbid")))
    # A fixed sentence, never the read's exception text (security S2).
    item["library"] = {"album_id": album_id, "verified": check["check"] in ("verified", "album_only"),
                       "check": check["check"],
                       "error": "" if check["check"] == "verified" else acquisition_batch.failure_reason(
                           "tracks_unverified" if check["check"] == "album_only" else "not_verified_in_library")}
    if check["check"] == "verified":
        tracks.update(expected=check["expected"], local_after=check["in_library"],
                      missing=check["missing"], verified=True)
    before = tracks.get("local_before") or 0
    if check["check"] in ("missing", "unavailable"):
        acquisition_batch.finish(item, "failed", reason_code="not_verified_in_library",
                                 error=acquisition_batch.failure_reason("not_verified_in_library"))
    elif check["check"] == "album_only":
        # The album row is there but its tracks could not be read back: it may
        # be partial, so it stays a retry_failed candidate (#889 review round 5).
        acquisition_batch.finish(item, "partial", reason_code="tracks_unverified",
                                 error=acquisition_batch.failure_reason("tracks_unverified"))
    elif check["missing"]:
        if check["in_library"] > before:
            acquisition_batch.finish(item, "partial", reason_code="tracks_missing", stage="verified_in_library")
        else:
            acquisition_batch.finish(item, "failed", reason_code="no_tracks_added",
                                     error=acquisition_batch.failure_reason("no_tracks_added"))
    elif check["in_library"] > before:
        acquisition_batch.finish(item, "imported", stage="verified_in_library")
    else:
        acquisition_batch.finish(item, "already_present", reason_code="nothing_to_add", stage="verified_in_library")


def run_download_batch(entries: List[Dict[str, Any]], *, method: str, skipped: int, label: str,
                       job_metadata: Dict[str, Any], job_ref: Dict[str, str], log: List[str],
                       cancel_event: Any = None, update_state: Optional[Callable[..., None]] = None,
                       retry_of: str = "", mode: str = "start") -> Dict[str, Any]:
    """Body of the Download All job: one child download job per album, in order.
    Publishes ``state["batch"]`` (acquisition_batch) after every change and
    returns the legacy totals plus that batch."""
    batch = acquisition_batch.new_batch(entries, method=method, skipped=skipped, retry_of=retry_of, mode=mode)
    items = batch["items"]
    # Rows a pre-start check already settled (the retry route's library read)
    # are rows of this batch, finished without a child job.
    pre_skips = [(item, entry["pre_skip"]) for item, entry in zip(items, entries)
                 if isinstance(entry.get("pre_skip"), dict)]
    # Legacy counters, kept for old clients: ``success`` counts child jobs that
    # succeeded (NOT albums imported -- see batch.summary.albums.imported).
    # Every selected row is counted once: total == success + failed + skipped,
    # where ``skipped`` is every row that never started a child job (#889
    # review round 3). ``skipped`` (the argument) counts the selected rows
    # skipped before the batch; those in ``pre_skips`` are also items.
    totals: Dict[str, Any] = {"total": len(items) + max(0, int(skipped or 0) - len(pre_skips)),
                              "success": 0, "failed": 0, "skipped": int(skipped or 0),
                              "ytdlp_fallback_disabled": False, "failures": []}
    lock = threading.Lock()

    def publish() -> None:
        with lock:
            acquisition_batch.bump(batch)
            snapshot = copy.deepcopy(batch)
        if update_state is not None:
            update_state(batch=snapshot)

    def persist(status: str, *, error: str = "") -> None:
        result = dict(totals, batch=copy.deepcopy(batch))
        _save_acq_download_all_last(_acq_download_all_record(
            label, job_metadata, result, log, status=status, job_id=job_ref.get("job_id", ""), error=error))

    contract = job_contract.enter(
        ACQ_BATCH_JOB_TYPE, log=log, cancel_event=cancel_event, update_state=update_state,
        progress=lambda: dict(batch["summary"]["albums"]))
    try:
        log.append(f"Acquire Download All starting: {len(items)} item(s), method={method}")
        for item, now in pre_skips:
            log.append(f"[{item['index']}/{len(items)}] {item['artist']} - {item['album']} {item['year']}".strip())
            _acq_finish_pre_start_skip(item, now, log)
        publish()
        # Saved at once, not at the next throttled save, so a crash in the
        # first seconds keeps the rows (#889 review round 11, QA F7).
        if job_ref.get("job_id"):
            jobs.save_now(job_ref["job_id"])
        def run_item(item: Dict[str, Any], recheck: bool) -> None:
            idx = item["index"]
            log.append(f"[{idx}/{len(items)}] {item['artist']} - {item['album']} {item['year']}".strip())
            batch["current_index"] = idx
            item["started_at"] = time.time()
            child_id = ""
            if recheck and not _acq_recheck_retry_row(item, log):
                totals["skipped"] += 1
                publish()
                return
            acquisition_batch.set_stage(item, "searching")
            try:
                payload = dict(item["payload"], parent_job_id=job_ref.get("job_id", ""))
                child_id = _acq_start_download_job(payload)
                item["child_job_id"] = child_id
                log.append(f"  child job: {child_id}")
                publish()

                def on_child(child_state: Dict[str, Any], _item=item) -> None:
                    if acquisition_batch.apply_child_state(_item, child_state):
                        publish()
                result = _wait_for_child_job(child_id, log, cancel_event, prefix=f"download {idx}/{len(items)}",
                                             progress=on_child, **ALBUM_DOWNLOAD_WAIT)
                _acq_classify_result(item, result)
                totals["success"] += 1  # after classification: a raise counts as failed only (#889 review)
                if (download_entered_library(result) and item["outcome"] == "imported"
                        and item["library"]["check"] == "verified" and not item["tracks"]["missing"]):
                    # Verified complete (a partial row stays): drop it from the
                    # list now, against the snapshot current at this moment. A
                    # patch delayed to the batch end would also hit a list rebuilt
                    # since, where the album may be incomplete again (#889 review
                    # round 7).
                    try:
                        acquisition_queue_mark_done(keys=[item["key"]])
                    except Exception as exc:
                        log.append(f"  Find Music list not patched ({type(exc).__name__}); the next refresh rebuilds it")
                log.append(f"  {item['outcome'].upper()}: {item['artist']} - {item['album']}")
            except Exception as exc:
                totals["failed"] += 1
                cancelled = cancel_event is not None and cancel_event.is_set()
                # A code and a plain sentence for the row; the raw detail only
                # in the (redacted) job log (#889 review round 11).
                code, err = _acq_child_failure(child_id, exc, cancelled)
                log.append(f"  detail: {_redact_security_text(_s(exc))[:500]}")
                totals["failures"].append({"key": item["key"], "artist": item["artist"],
                                           "album": item["album"], "error": err, "reason_code": code})
                if cancelled:
                    child = jobs.get(child_id) if child_id else None
                    item["library_effect"] = (
                        "unknown" if code == CHILD_OUTCOME_UNKNOWN or (child_id and child is None)
                        else "may_have_changed" if child is not None and (child.state or {}).get("mutation_started")
                        else "none")
                    acquisition_batch.finish(item, "cancelled",
                                             reason_code=code if code == CHILD_OUTCOME_UNKNOWN else "cancelled",
                                             error=acquisition_batch.failure_reason("cancelled"))
                else:
                    review = _acq_pending_review_for(item, item["started_at"])
                    if review:
                        item["review"] = review
                        # The Review sentence, not the child's failure text (round 12, N3).
                        err = acquisition_batch.failure_reason("queued_for_review")
                        totals["failures"][-1].update(error=err, reason_code="queued_for_review")
                        acquisition_batch.finish(item, "review", reason_code="queued_for_review", error=err,
                                                 stage="awaiting_review")
                    elif code in COORDINATION_SKIP_CODES:
                        # Someone else has or is getting it: the row is a skip, not a
                        # failure (ACQ-COORD PR2). The legacy totals count child jobs.
                        acquisition_batch.finish(item, "skipped", reason_code=code, error=err)
                    else:
                        acquisition_batch.finish(item, "failed", reason_code=code, error=err)
                log.append(f"  {item['outcome'].upper()}: {err}")
            publish()
            _acq_trim_batch_log(log)

        def stopped() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        def hold_unasked(item: Dict[str, Any]) -> None:
            # Circuit breaker: Lidarr just did not answer another row, so this
            # one is held without asking (and waiting on) Lidarr again.
            log.append(f"[{item['index']}/{len(items)}] {item['artist']} - {item['album']}: held, Lidarr is "
                       "not answering")
            totals["skipped"] += 1
            acquisition_batch.finish(item, "skipped", reason_code="lidarr_check_failed",
                                     error=acquisition_batch.failure_reason("lidarr_check_failed"))
            publish()

        def run_pass(rows: List[Dict[str, Any]], recheck: bool) -> None:
            lidarr_down = False
            for item in rows:
                if stopped():
                    break
                if lidarr_down:
                    hold_unasked(item)
                    continue
                run_item(item, recheck)
                lidarr_down = item["reason_code"] == "lidarr_check_failed"

        run_pass([i for i in items if not i["outcome"]], mode != "start")  # rows settled before start are done
        # Rows Lidarr could not be asked about are held, never downloaded
        # unchecked: tried again after a wait, a bounded number of rounds.
        # One still unanswered stays a skip that "Retry failed" takes.
        for _round in range(LIDARR_HOLD_ROUNDS):
            held = [i for i in items if i["outcome"] == "skipped" and i["reason_code"] == "lidarr_check_failed"]
            if not held or stopped():
                break
            retry_at = time.time() + LIDARR_HOLD_WAIT_SECONDS
            for item in held:
                item.update(wait_reason="Waiting for Lidarr to answer", next_retry_at=retry_at)
            log.append(f"Waiting {int(LIDARR_HOLD_WAIT_SECONDS)} s for Lidarr, then trying {len(held)} held "
                       "album(s) again")
            publish()
            if cancel_event is not None and cancel_event.wait(LIDARR_HOLD_WAIT_SECONDS):
                break
            if cancel_event is None:
                time.sleep(LIDARR_HOLD_WAIT_SECONDS)
            for item in held:
                # Back to pending, uncounted: a held row is counted once, by its last try.
                if item["child_job_id"]:
                    totals["failed"] -= 1
                    totals["failures"] = [f for f in totals["failures"] if f["key"] != item["key"]]
                else:
                    totals["skipped"] -= 1
                item.update(outcome=None, reason_code="", error="", wait_reason="", next_retry_at=None,
                            child_job_id="", child_seq=0, finished_at=None)
                acquisition_batch.set_stage(item, "pending")
            run_pass(held, False)
            for item in held:  # cancelled mid-round: rows not tried again keep their held state
                if not item["outcome"]:
                    hold_unasked(item)
        cancelled = stopped()
        for item in items:
            if not item["outcome"]:
                item["library_effect"] = "none"
                acquisition_batch.finish(item, "cancelled", reason_code="batch_cancelled_before_start")
                totals["skipped"] += 1  # never started a child job
        batch["current_index"] = None
        batch["status"] = "cancelled" if cancelled else "success"
        batch["finished_at"] = time.time()
        publish()
        albums = batch["summary"]["albums"]
        log.append("Done: " + ", ".join(f"{albums[o]} {o}" for o in acquisition_batch.OUTCOMES if albums[o]) + ".")
        persist(batch["status"])
        _invalidate_lib_cache()
        if cancelled:
            raise RuntimeError("cancelled")
        return dict(totals, batch=copy.deepcopy(batch))
    except Exception as exc:
        if batch["status"] == "running":
            batch["status"] = "failed"
            batch["finished_at"] = time.time()
            publish()
            # A plain sentence on the record; the detail only in the job log
            # (round 12, N6 / security S2).
            log.append(f"Batch stopped: {_redact_security_text(_s(exc))[:500]}")
            persist("failed", error=acquisition_batch.failure_reason(download_failure_code(exc)))
        raise
    finally:
        contract.close()


def present_download_batch(job: Any) -> Optional[Dict[str, Any]]:
    """The API view of one batch job's state, bound to that job's id."""
    state = getattr(job, "state", None) or {}
    batch = state.get("batch")
    if not isinstance(batch, dict):
        result = getattr(job, "result", None)
        batch = result.get("batch") if isinstance(result, dict) else None
    if not isinstance(batch, dict):
        return None
    return acquisition_batch.present(batch, job_id=job.job_id, job_status=job.status)


def _qbit_status_payload() -> Dict[str, Any]:
    return {
        "ok": True,
        "configured": bool(QBIT_URL),
        "url": config_layers.redact_url_userinfo(QBIT_URL) if QBIT_URL else "",
        "username_configured": bool(QBIT_USERNAME),
        "password_configured": bool(QBIT_PASSWORD),
        "category": QBIT_CATEGORY,
        "filter": QBIT_FILTER,
        "path_aliases": QBIT_PATH_ALIASES,
        "repair_allowed_roots": [str(p) for p in QBIT_REPAIR_ALLOWED_ROOTS],
        "torrent_source_roots": [str(p) for p in TORRENT_SOURCE_ROOTS],
        # Last classified outcome, incl. a refused login (#252 NF-3); redacted.
        "health": provider_boundary.provider_health().get("qbittorrent"),
    }


def _qbit_login_cookie() -> str:
    if not QBIT_URL:
        raise RuntimeError(
            "qBittorrent is not configured. Set QBITTORRENT_URL or QBIT_URL "
            "in the Web Manager container."
        )
    if not QBIT_URL.startswith(("http://", "https://")):
        raise RuntimeError(f"qBittorrent URL must include http:// or https://: {QBIT_URL}")
    if not (QBIT_USERNAME and QBIT_PASSWORD):
        return ""
    data = urllib.parse.urlencode({
        "username": QBIT_USERNAME,
        "password": QBIT_PASSWORD,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{QBIT_URL}/api/v2/auth/login",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with provider_boundary.opened("qbittorrent", req, timeout=20) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        body = resp.read().decode("utf-8", errors="replace").strip()
        cookie = resp.headers.get("Set-Cookie", "")
        if body != "Ok." and not (status == 204 and cookie):
            # #252 NF-3: a ProviderError inside the block is recorded in
            # provider health as an auth failure; the text is fixed, never
            # qBittorrent's body.
            raise provider_boundary.ProviderError(
                provider_boundary.ProviderOutcome.AUTHENTICATION_ERROR,
                "qBittorrent rejected the login; check QBITTORRENT_USERNAME and QBITTORRENT_PASSWORD",
                status_code=status, provider="qbittorrent",
            )
    return cookie.split(";", 1)[0].strip()


def _qbit_request_json(api_path: str, params: Optional[Dict[str, Any]] = None,
                       cookie: str = "") -> Any:
    query = urllib.parse.urlencode(params or {})
    url = f"{QBIT_URL}{api_path}" + (f"?{query}" if query else "")
    headers = {"Cookie": cookie} if cookie else {}
    req = urllib.request.Request(url, headers=headers)
    with provider_boundary.opened("qbittorrent", req, timeout=30) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return json.loads(body) if body.strip() else None


def _qbit_post(api_path: str, data: Dict[str, Any], cookie: str = "") -> str:
    encoded = urllib.parse.urlencode(data).encode("utf-8")
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(f"{QBIT_URL}{api_path}", data=encoded, headers=headers)
    with provider_boundary.opened("qbittorrent", req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _qbit_path_alias_pairs() -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    for token in QBIT_PATH_ALIASES.split(","):
        if "=" not in token:
            continue
        src, dst = token.split("=", 1)
        src = src.strip().replace("\\", "/").rstrip("/")
        dst = dst.strip().replace("\\", "/").rstrip("/")
        if src and dst:
            pairs.append((src, dst))
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def _qbit_map_path(path_value: str) -> Optional[Path]:
    """Map a qBittorrent-reported path through configured aliases.

    Returns None for blank, NUL-containing, or otherwise unmappable input --
    never Path(""), which stringifies to "." and would silently resolve to
    the process's current working directory in any downstream containment
    check or filesystem call.
    """
    # Never strip: a torrent named " Album " lives in a folder named exactly that.
    text = _s(path_value).replace("\\", "/")
    if not text.strip() or "\x00" in text:
        return None
    for src, dst in _qbit_path_alias_pairs():
        if text == src or text.startswith(src + "/"):
            text = dst + text[len(src):]
            break
    return Path(text) if text else None


def _qbit_allowed_repair_path(path: Path) -> bool:
    if not QBIT_REPAIR_ALLOWED_ROOTS:
        return False
    # Uses _path_under() (not the older _path_is_under()) deliberately: this
    # gate authorizes where a qBittorrent-derived path may be written, so it
    # must use the hardened containment check, not the pattern CodeQL flags
    # as an unrecognized path-injection sanitizer (see #253/#254).
    return any(_path_under(path, root) for root in QBIT_REPAIR_ALLOWED_ROOTS)


def _qbit_candidate_target_paths(torrent: Dict[str, Any],
                                 file_row: Dict[str, Any]) -> List[Path]:
    rel_name = _s(file_row.get("name")).replace("\\", "/").lstrip("/")
    if not rel_name.strip():
        return []
    rel = Path(rel_name)
    content = _qbit_map_path(torrent.get("content_path"))
    save = _qbit_map_path(torrent.get("save_path"))
    candidates: List[Path] = []

    if content:
        if content.suffix.lower() in AUDIO_EXT:
            candidates.append(content)
        elif rel.parts and content.name.casefold() == rel.parts[0].casefold():
            if save:
                candidates.append(save / rel)
            candidates.append(content.parent / rel)
        else:
            candidates.append(content / rel)
    if save:
        candidates.append(save / rel)
    if content and content.suffix.lower() in AUDIO_EXT:
        candidates.append(content)

    out: List[Path] = []
    seen: set = set()
    for candidate in candidates:
        text = str(candidate)
        if text in seen:
            continue
        seen.add(text)
        out.append(candidate)
    return out


# Completed states, seeding included (progress can trail 1.0 briefly after a recheck).
_QBIT_COMPLETED_STATES = frozenset({
    "uploading", "stalledUP", "pausedUP", "stoppedUP", "queuedUP", "forcedUP", "checkingUP"})


def qbit_import_filter() -> Dict[str, str]:
    """The optional category/tag an Import batch's qBittorrent inventory is
    limited to (``QBITTORRENT_IMPORT_CATEGORY`` / ``QBITTORRENT_IMPORT_TAG``),
    as qBittorrent ``torrents/info`` parameters; empty means every torrent."""
    return {k: v for k, v in (("category", QBIT_IMPORT_CATEGORY), ("tag", QBIT_IMPORT_TAG)) if v}


def qbit_import_inventory(cancel_event=None, qbit_filter: Optional[Dict[str, str]] = None):
    """Read-only qBittorrent inventory for an Import batch (qBittorrent source).

    ``qbit_filter`` (default ``qbit_import_filter()``) is passed to
    qBittorrent's own ``torrents/info`` so only matching torrents are listed.
    Yields ``(torrent, files)`` per torrent, sorted by hash so a rerun sees
    the same order. ``files`` is None for an incomplete torrent (no files call
    is made for it); otherwise one dict per file row with ``name``, ``size``,
    ``progress``, ``priority`` and ``paths`` (the alias-mapped candidate
    paths, empty when the torrent-relative name is unsafe). Login, transport
    or a malformed response raises: the caller fails closed and never falls
    back to walking the filesystem. Never writes to qBittorrent."""
    cookie = _qbit_login_cookie()
    params = dict(qbit_import_filter() if qbit_filter is None else qbit_filter)
    torrents = _qbit_request_json("/api/v2/torrents/info", params, cookie)
    if not isinstance(torrents, list) or not all(isinstance(t, dict) for t in torrents):
        raise ValueError("qBittorrent returned a malformed torrent list")
    keep = ("hash", "name", "progress", "state", "save_path", "content_path")
    slim = sorted(({k: t.get(k) for k in keep} for t in torrents), key=lambda t: _s(t.get("hash")))
    del torrents
    for torrent in slim:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        thash = _s(torrent.get("hash")).strip()
        try:
            progress = float(torrent.get("progress") or 0)
        except (TypeError, ValueError):
            progress = 0.0
        if not thash or not (progress >= 1 or _s(torrent.get("state")) in _QBIT_COMPLETED_STATES):
            yield torrent, None
            continue
        rows = _qbit_request_json("/api/v2/torrents/files", {"hash": thash}, cookie)
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError(f"qBittorrent returned a malformed file list for torrent {thash}")
        files = []
        for row in rows:
            name = _s(row.get("name"))
            paths = [] if _qbit_rel_name_unsafe(name) else [str(p) for p in _qbit_candidate_target_paths(torrent, row)]
            files.append({"name": name, "size": row.get("size"), "progress": row.get("progress"),
                          "priority": row.get("priority"), "paths": paths})
        yield torrent, files


def _library_file_candidates_for_qbit(file_name: str, size: int) -> List[Dict[str, Any]]:
    basename = Path(file_name).name
    if not basename or size <= 0:
        return []
    rows: List[Dict[str, Any]] = []
    try:
        rows = composite_workflows.find_files_for_hardlink(filename=basename, limit=100)
    except Exception:
        return []

    matches: List[Dict[str, Any]] = []
    seen_paths: set = set()
    for row in rows:
        raw = _s(row.get("path") if isinstance(row, dict) else row["path"]).strip()
        if not raw:
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = MUSIC_ROOT / raw
        try:
            # The qBittorrent hardlink-repair source becomes the file the
            # engine links from; a DB row is normally library-authored, but
            # this must not be assumed -- require the resolved path to
            # actually be inside MUSIC_ROOT before it is ever eligible as a
            # hardlink source.
            if not _path_under(path, MUSIC_ROOT):
                continue
            if not path.exists() or not path.is_file():
                continue
            if path.stat().st_size != size:
                continue
            resolved = str(path.resolve(strict=False))
        except Exception:
            continue
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        matches.append({
            "id": int(row["id"]),
            "path": str(path),
            "title": _s(row["title"]),
            "artist": _s(row["artist"]),
            "album": _s(row["album"]),
            "size": size,
            "match_strategy": "filename_size",
        })
    return matches


_QBIT_SCENE_META_TOKENS = {
    "16BIT", "24BIT", "320", "CD", "CDS", "DIGITAL", "FLAC", "MP3", "M4A",
    "PROPER", "REPACK", "REMASTERED", "RETAIL", "VINYL", "WEB",
}


def _qbit_scene_text(value: str) -> str:
    text = _s(value).strip()
    text = text.replace("_", " ").replace(".", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _qbit_torrent_scene_artist_slug(torrent_name: str) -> str:
    first = _s(torrent_name).split("-", 1)[0]
    return re.sub(r"[^a-z0-9]+", "_", first.casefold()).strip("_")


def _qbit_torrent_album_guess(torrent_name: str) -> str:
    parts = [_s(p).strip() for p in _s(torrent_name).split("-") if _s(p).strip()]
    if len(parts) < 2:
        return ""
    album_parts: List[str] = []
    for part in parts[1:]:
        token = re.sub(r"[^A-Za-z0-9]+", "", part).upper()
        if token in _QBIT_SCENE_META_TOKENS or re.fullmatch(r"(?:19|20)\d{2}", token or ""):
            break
        album_parts.append(part)
    return _qbit_scene_text(" ".join(album_parts))


def _qbit_track_guess_from_scene_file(file_name: str, torrent_name: str) -> Dict[str, Any]:
    stem = Path(_s(file_name).replace("\\", "/")).stem
    match = re.match(r"^\s*(?:cd\d+[-_. ]*)?0*(\d{1,3})[-_. ]+(.+)$", stem, re.I)
    if not match:
        return {"track": 0, "title": ""}
    try:
        track_no = int(match.group(1))
    except Exception:
        track_no = 0
    remainder = match.group(2).strip("-_ .")
    artist_slug = _qbit_torrent_scene_artist_slug(torrent_name)
    rem_slug = re.sub(r"[^a-z0-9]+", "_", remainder.casefold()).strip("_")
    if artist_slug and rem_slug.startswith(artist_slug + "_"):
        remainder = remainder[len(artist_slug):].lstrip("-_ .")
    elif "-" in remainder:
        # Scene files commonly use NN-artist-title.ext. If the artist slug did
        # not match exactly, the first hyphen chunk is still usually artist text.
        first, rest = remainder.split("-", 1)
        first_key = re.sub(r"[^a-z0-9]+", "", first.casefold())
        artist_key = re.sub(r"[^a-z0-9]+", "", artist_slug)
        if first_key and artist_key and (first_key in artist_key or artist_key in first_key):
            remainder = rest
    return {"track": track_no, "title": _qbit_scene_text(remainder)}


def _library_file_candidates_for_qbit_metadata(file_name: str, size: int,
                                               torrent: Dict[str, Any], *,
                                               require_size: bool = True) -> List[Dict[str, Any]]:
    if size <= 0:
        return []
    torrent_name = _s(torrent.get("name"))
    album_guess = _qbit_torrent_album_guess(torrent_name)
    track_guess = _qbit_track_guess_from_scene_file(file_name, torrent_name)
    track_no = int(track_guess.get("track") or 0)
    title_guess = _s(track_guess.get("title"))
    album_norm = _normalize_album(album_guess)
    album_key = _album_key(album_guess)
    title_norm = _album_track_norm(title_guess)
    if not album_norm and not album_key:
        return []
    if not track_no and not title_norm:
        return []

    meta: Dict[str, Any] = {}
    if album_guess:
        meta["album"] = album_guess
    if title_guess:
        meta["title"] = title_guess
    if track_no:
        meta["track"] = track_no
    rows: List[Dict[str, Any]] = []
    try:
        rows = composite_workflows.find_files_for_hardlink(metadata=meta, limit=100)
    except Exception:
        return []

    matches: List[Dict[str, Any]] = []
    seen_paths: set = set()
    for row in rows:
        raw = _s(row.get("path") if isinstance(row, dict) else row["path"]).strip()
        if not raw:
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = MUSIC_ROOT / raw
        try:
            if not _path_under(path, MUSIC_ROOT):
                continue
            if not path.exists() or not path.is_file():
                continue
            actual_size = int(path.stat().st_size)
            if require_size and actual_size != size:
                continue
            resolved = str(path.resolve(strict=False))
        except Exception:
            continue

        row_album = _s(row["album"])
        row_album_norm = _normalize_album(row_album)
        row_album_key = _album_key(row_album)
        album_match = bool(
            (album_norm and album_norm == row_album_norm)
            or (album_key and album_key == row_album_key)
        )
        if not album_match:
            continue

        row_title_norm = _album_track_norm(_s(row["title"]))
        title_match = bool(title_norm and row_title_norm and (
            title_norm == row_title_norm
            or difflib.SequenceMatcher(None, title_norm, row_title_norm).ratio() >= 0.92
        ))
        if not track_no and not title_match:
            continue

        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        matches.append({
            "id": int(row["id"]),
            "path": str(path),
            "title": _s(row["title"]),
            "artist": _s(row["artist"]),
            "album": row_album,
            "albumartist": _s(row["albumartist"]),
            "track": int(row["track"] or 0),
            "disc": int(row["disc"] or 0),
            "size": size,
            "actual_size": actual_size,
            "size_delta": actual_size - size,
            "match_strategy": "album_track_size" if not title_match else "album_track_title_size",
            "torrent_album_guess": album_guess,
            "torrent_title_guess": title_guess,
        })
    return matches


_QBIT_HARDLINK_SAFE_ENGINE_ERRORS = frozenset({
    "Access denied for path outside allowed roots",
    "Source path must be a regular non-symlink file",
    "Source file size does not match expected size",
    "Target path exists and is a symlink",
    "Target path exists and is a different file",
    "Target path exists",
    "Cross-device hardlink not supported",
    "Failed to create hardlink",
    "Post-link verification failed",
    "Post-link identity mismatch",
    "Invalid expected_size value",
})


def _qbit_hardlink_public_error(res: Any) -> str:
    """Return a message safe to surface in job logs/status.

    The control agent's error strings are all fixed, enumerable, non-secret
    messages today, but this boundary must not assume every future engine
    error is equally safe to forward verbatim -- only a known-safe string
    passes through; anything else (or a malformed response) collapses to
    the generic fallback.
    """
    if not isinstance(res, dict):
        return "Could not create this hardlink."
    err = res.get("error")
    if isinstance(err, str) and err in _QBIT_HARDLINK_SAFE_ENGINE_ERRORS:
        return err
    return "Could not create this hardlink."


def _qbit_hardlink_missing_impl(*, dry_run: bool, category: str,
                                qbit_filter: str,
                                search: str,
                                hashes: List[str], limit: int,
                                recheck: bool, log: list,
                                cancel_event=None) -> Dict[str, Any]:
    cookie = _qbit_login_cookie()
    params: Dict[str, Any] = {}
    category = _s(category).strip()
    if category and category.lower() not in {"*", "all", "any"}:
        params["category"] = category
    qbit_filter = _s(qbit_filter).strip()
    if qbit_filter and qbit_filter.lower() not in {"*", "all", "any"}:
        params["filter"] = qbit_filter
    torrents = _qbit_request_json("/api/v2/torrents/info", params, cookie) or []
    wanted_hashes = {h.strip().lower() for h in hashes if h and h.strip()}
    if wanted_hashes:
        torrents = [
            t for t in torrents
            if _s(t.get("hash")).strip().lower() in wanted_hashes
        ]
    search_norm = _s(search).strip().casefold()
    if search_norm:
        torrents = [
            t for t in torrents
            if search_norm in _s(t.get("name")).casefold()
        ]
    log.append(
        f"qBittorrent scan: {len(torrents)} torrent(s), "
        f"category={category or 'all'}, filter={qbit_filter or 'all'}, "
        f"search={search or 'all'}, dry_run={dry_run}"
    )

    summary = {
        "dry_run": dry_run,
        "torrents": len(torrents),
        "category": category or "",
        "filter": qbit_filter or "",
        "search": search or "",
        "checked": 0,
        "already_present": 0,
        "linked": 0,
        "would_link": 0,
        "size_mismatch": 0,
        "skipped": 0,
        "errors": 0,
        "rechecked_hashes": 0,
        "actions": [],
    }
    touched_hashes: set = set()
    max_actions = 200

    def add_action(action: Dict[str, Any]) -> None:
        if len(summary["actions"]) < max_actions:
            summary["actions"].append(action)

    for torrent in torrents:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")
        thash = _s(torrent.get("hash")).strip()
        if not thash:
            continue
        try:
            files = _qbit_request_json(
                "/api/v2/torrents/files",
                {"hash": thash},
                cookie,
            ) or []
        except Exception as ex:
            summary["errors"] += 1
            log.append(f"  ERROR reading files for {torrent.get('name')}: {ex}")
            continue
        for file_row in files:
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("cancelled")
            if limit and summary["checked"] >= limit:
                break
            name = _s(file_row.get("name")).strip()
            if Path(name).suffix.lower() not in AUDIO_EXT:
                continue
            progress = float(file_row.get("progress") or 0)
            size = int(file_row.get("size") or 0)
            if size <= 0:
                summary["skipped"] += 1
                add_action({
                    "status": "skipped",
                    "reason": "missing file size",
                    "torrent": _s(torrent.get("name")),
                    "file": name,
                    "progress": round(progress, 3),
                    "size": size,
                })
                continue
            summary["checked"] += 1
            target_candidates = _qbit_candidate_target_paths(torrent, file_row)
            existing_target = next((p for p in target_candidates if p.exists() and p.is_file()), None)
            if existing_target:
                summary["already_present"] += 1
                add_action({
                    "status": "already_present",
                    "reason": "qBittorrent target file exists",
                    "torrent": _s(torrent.get("name")),
                    "file": name,
                    "target": str(existing_target),
                    "progress": round(progress, 3),
                    "size": size,
                })
                continue
            target = next((p for p in target_candidates if _qbit_allowed_repair_path(p)), None)
            if not target:
                summary["skipped"] += 1
                add_action({
                    "status": "skipped",
                    "reason": "no allowed qBittorrent target path",
                    "torrent": _s(torrent.get("name")),
                    "file": name,
                    "progress": round(progress, 3),
                    "size": size,
                })
                continue
            lib_matches = _library_file_candidates_for_qbit(name, size)
            if len(lib_matches) != 1:
                meta_matches = _library_file_candidates_for_qbit_metadata(name, size, torrent)
                if len(meta_matches) == 1 or not lib_matches:
                    lib_matches = meta_matches
            if len(lib_matches) != 1:
                size_mismatch_matches: List[Dict[str, Any]] = []
                if not lib_matches:
                    size_mismatch_matches = [
                        m for m in _library_file_candidates_for_qbit_metadata(
                            name, size, torrent, require_size=False)
                        if int(m.get("actual_size") or 0) != size
                    ]
                if len(size_mismatch_matches) == 1:
                    src = Path(size_mismatch_matches[0]["path"])
                    summary["skipped"] += 1
                    summary["size_mismatch"] += 1
                    add_action({
                        "status": "size_mismatch",
                        "reason": (
                            "library track matched by metadata, but size differs; "
                            "qBittorrent recheck would fail"
                        ),
                        "torrent": _s(torrent.get("name")),
                        "file": name,
                        "source": str(src),
                        "target": str(target),
                        "progress": round(progress, 3),
                        "expected_size": size,
                        "actual_size": int(size_mismatch_matches[0].get("actual_size") or 0),
                        "size_delta": int(size_mismatch_matches[0].get("size_delta") or 0),
                        "match_strategy": size_mismatch_matches[0].get("match_strategy", ""),
                    })
                    continue
                summary["skipped"] += 1
                add_action({
                    "status": "skipped",
                    "reason": "no unique library file match" if not lib_matches else "ambiguous library matches",
                    "torrent": _s(torrent.get("name")),
                    "file": name,
                    "target": str(target),
                    "progress": round(progress, 3),
                    "size": size,
                    "match_count": len(lib_matches),
                })
                continue
            src = Path(lib_matches[0]["path"])
            action = {
                "status": "would_link" if dry_run else "linked",
                "torrent": _s(torrent.get("name")),
                "file": name,
                "source": str(src),
                "target": str(target),
                "progress": round(progress, 3),
                "reason": (
                    "unique library file matched by filename and size"
                    if lib_matches[0].get("match_strategy") == "filename_size"
                    else "unique library file matched by album/track metadata and size"
                ),
                "size": size,
                "match_strategy": lib_matches[0].get("match_strategy", ""),
            }
            if dry_run:
                summary["would_link"] += 1
                add_action(action)
                log.append(f"  would link: {target.name}")
                continue
            try:
                res = composite_workflows.create_hardlink(str(src), str(target), expected_size=size)
                if res and res.get("ok"):
                    touched_hashes.add(thash)
                    if res.get("already_present"):
                        # Report truthfully: this call did not create a new
                        # hardlink, so it must not inflate the "linked" count.
                        summary["already_present"] += 1
                        action["status"] = "already_present"
                        action["reason"] = "qBittorrent target file is already hardlinked"
                        log.append(f"  already present: {target}")
                    else:
                        summary["linked"] += 1
                        log.append(f"  linked: {target}")
                    add_action(action)
                else:
                    summary["errors"] += 1
                    action["status"] = "error"
                    action["error"] = _qbit_hardlink_public_error(res)
                    add_action(action)
                    log.append(f"  ERROR linking {target}: {action['error']}")
            except Exception as ex:
                summary["errors"] += 1
                action["status"] = "error"
                action["error"] = "Could not create this hardlink."
                add_action(action)
                log.append(f"  ERROR linking {target}: {type(ex).__name__}")
        if limit and summary["checked"] >= limit:
            break

    if touched_hashes and recheck:
        try:
            _qbit_post(
                "/api/v2/torrents/recheck",
                {"hashes": "|".join(sorted(touched_hashes))},
                cookie,
            )
            summary["rechecked_hashes"] = len(touched_hashes)
            log.append(f"Triggered qBittorrent recheck for {len(touched_hashes)} torrent(s).")
        except Exception as ex:
            summary["errors"] += 1
            log.append(f"  WARN: qBittorrent recheck failed: {ex}")

    log.append(
        "qBittorrent hardlink repair complete: "
        f"{summary['linked']} linked, {summary['would_link']} would link, "
        f"{summary['already_present']} already present, {summary['skipped']} skipped, "
        f"{summary['errors']} error(s)."
    )
    return summary
