"""Lidarr wanted-list status for Find Music (WB-01 T1.2), and the read-only
Lidarr lookups acquisition coordination builds on (bottom of this module).

The wanted-list client (``fetch_lidarr_wanted``) returns ``(rows, "")`` for
the whole list, or ``(rows read so far, reason)`` when it is not complete
(cancelled returns no rows). Neither the row count nor an empty list says on
its own whether the list is whole: "Lidarr has nothing wanted" and "Lidarr
timed out" can both have zero rows. This status keeps them apart, so a count
is only ever shown for a real, complete answer and never stands in for
"unknown".
"""

from __future__ import annotations

import json as _json
import math
import time
import urllib.parse as _up
import urllib.request as _ureq
from typing import Any, Callable, Dict, List, Optional

import backend.app_runtime as _rt
import backend.provider_boundary as provider_boundary
from backend.provider_boundary import ProviderOutcome, ProviderResult

LIDARR_NOT_CONFIGURED = "LIDARR_API_KEY not configured"
#: Same window as the Find Music snapshot (ACQ_QUEUE_MAX_AGE).
LIDARR_WANTED_MAX_AGE = 6 * 3600.0


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def _count(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def lidarr_wanted_status(*, error: str, wanted_count: Optional[int], fetched_at: Optional[float],
                         last_good_count: Optional[int] = None, last_good_at: Optional[float] = None,
                         now: Optional[float] = None,
                         max_age: float = LIDARR_WANTED_MAX_AGE) -> Dict[str, Any]:
    """The Lidarr side of the Find Music list as JSON.

    ``error``/``wanted_count``/``fetched_at``: the latest fetch (its fixed
    reason or "", ``len(rows)``, and when it ran). ``last_good_*``: the most
    recent successful fetch, when the caller kept one; an unavailable status
    carries it as ``last_good`` with its age so the UI can label old rows.

    ``state``:
      * ``available``      -- fetched, not older than ``max_age``; ``wanted_count`` is exact (0 is a real 0)
      * ``stale``          -- fetched successfully, but longer ago than ``max_age``
      * ``unavailable``    -- the fetch failed (timeout, down, auth, rate limit, bad data, cancelled);
                              ``wanted_count`` is None, ``error`` says why, ``retryable`` is True
      * ``not_configured`` -- no API key; ``wanted_count`` is None
    """
    now = time.time() if now is None else now
    error = str(error or "").strip()
    fetched_at = _epoch(fetched_at)
    age = int(max(0.0, now - fetched_at)) if fetched_at else None
    out: Dict[str, Any] = {"state": "available", "wanted_count": None, "error": None,
                           "fetched_at": fetched_at, "age_seconds": age, "retryable": False,
                           "last_good": None}
    if error == LIDARR_NOT_CONFIGURED:
        out.update(state="not_configured", error=error)
        return out
    if error or _count(wanted_count) is None:
        out.update(state="unavailable", error=error or "Lidarr returned an unexpected response", retryable=True)
        good_at, good_count = _epoch(last_good_at), _count(last_good_count)
        if good_at and good_count is not None:
            out["last_good"] = {"wanted_count": good_count, "fetched_at": good_at,
                                "age_seconds": int(max(0.0, now - good_at))}
        return out
    out["wanted_count"] = wanted_count
    if age is None or age > max_age:
        out["state"] = "stale"
    return out


# ── Coordination reads (ACQ-COORD PR1) ──────────────────────────────────────
# Read-only Lidarr lookups that the acquisition gate, the import sync and
# upgrade discovery build on: one album by its release group (the canonical
# album identity), its queue rows, its track files, a command's status, and
# Lidarr's indexer candidates for an album. All go through provider_boundary;
# none writes to Lidarr.
#
# Every helper returns a ProviderResult and never raises. Only CONFIRMED and
# NO_RESULT are answers. Anything else (not configured, timeout, unavailable,
# authentication, rate limit, malformed data) means "could not ask", and a
# caller that gates an acquisition on it must fail closed.

LIDARR_READ_TIMEOUT = 10.0
#: An interactive search asks every indexer; Lidarr answers once they are done.
LIDARR_RELEASE_SEARCH_TIMEOUT = 120.0
LIDARR_QUEUE_PAGE_SIZE = 200
LIDARR_QUEUE_MAX_PAGES = 10


class _Malformed(ValueError):
    """Lidarr answered, but not with the shape this client relies on."""


def _fail(outcome: ProviderOutcome, message: str, status_code: Optional[int] = None) -> ProviderResult:
    return ProviderResult("lidarr", outcome, message=message, status_code=status_code)


def lidarr_read(path: str, params: Optional[Dict[str, Any]] = None, *, timeout: float = LIDARR_READ_TIMEOUT,
                max_attempts: Optional[int] = None,
                shape: Callable[[Any], Any] = lambda data: data) -> ProviderResult:
    """One GET to Lidarr, shaped by ``shape`` (which raises ``_Malformed``)."""
    if not _rt.LIDARR_KEY:
        return _fail(ProviderOutcome.NOT_CONFIGURED, LIDARR_NOT_CONFIGURED)
    if not _rt.LIDARR_URL:
        return _fail(ProviderOutcome.NOT_CONFIGURED, "LIDARR_URL not configured")
    query = _up.urlencode(params or {}, doseq=True)
    req = _ureq.Request(f"{_rt.LIDARR_URL.rstrip('/')}{path}{'?' + query if query else ''}",
                        headers={"X-Api-Key": _rt.LIDARR_KEY, "Accept": "application/json"}, method="GET")
    try:
        with provider_boundary.opened("lidarr", req, timeout=timeout, max_attempts=max_attempts) as resp:
            raw = resp.read()
        data = shape(_json.loads(raw or b"null"))
    except _Malformed as exc:
        return _fail(ProviderOutcome.TRANSIENT_ERROR, f"malformed response: {exc}")
    except Exception as exc:  # classified, never re-raised: callers read the outcome
        err = provider_boundary.classify_exception(exc)
        return _fail(err.outcome, str(err), err.status_code)
    if data is None:
        return ProviderResult("lidarr", ProviderOutcome.NO_RESULT)
    return ProviderResult("lidarr", ProviderOutcome.CONFIRMED, data=data)


def _int_id(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _Malformed(f"{what} is not a positive id")
    return value


def _flag(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        raise _Malformed(f"{what} is not true/false")
    return value


def _list(value: Any, what: str) -> List[Any]:
    if not isinstance(value, list):
        raise _Malformed(f"{what} is not a list")
    return value


def _obj(value: Any, what: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise _Malformed(f"{what} is not an object")
    return value


def _album(raw: Any, rgid: str = "") -> Dict[str, Any]:
    rec = _obj(raw, "album")
    foreign = str(rec.get("foreignAlbumId") or "").strip().lower()
    if rgid and foreign != rgid:
        raise _Malformed("album belongs to another release group")
    artist = rec.get("artist") if isinstance(rec.get("artist"), dict) else {}
    stats = rec.get("statistics") if isinstance(rec.get("statistics"), dict) else {}
    releases = []
    for rel in _list(rec.get("releases") or [], "releases"):
        rel = _obj(rel, "release")
        releases.append({"id": _int_id(rel.get("id"), "release id"),
                         "foreign_release_id": str(rel.get("foreignReleaseId") or "").strip().lower(),
                         "monitored": _flag(rel.get("monitored"), "release monitored")})
    return {"id": _int_id(rec.get("id"), "album id"), "foreign_album_id": foreign,
            "title": str(rec.get("title") or ""),
            "monitored": _flag(rec.get("monitored"), "monitored"),
            "any_release_ok": _flag(rec.get("anyReleaseOk"), "anyReleaseOk"),
            "artist_id": _int_id(rec.get("artistId"), "artist id"),
            "artist_path": str(artist.get("path") or ""),
            "releases": releases,
            "track_file_count": stats.get("trackFileCount") if isinstance(stats.get("trackFileCount"), int) else None,
            "track_count": stats.get("trackCount") if isinstance(stats.get("trackCount"), int) else None}


#: release group -> Lidarr album id, learned from earlier lookups. Lidarr's
#: list form of /album computes statistics for every artist (a cache that
#: every Lidarr import clears), so a known id is read through /album/{id},
#: whose statistics are per artist. Re-checked by foreignAlbumId every time.
_album_ids: Dict[str, int] = {}


def album_for_release_group(rgid: str) -> ProviderResult:
    """Lidarr's album for release group ``rgid``: CONFIRMED with the album,
    NO_RESULT when Lidarr has none, AMBIGUOUS when it has several."""
    rgid = str(rgid or "").strip().lower()
    if not _rt._MB_UUID_RE.match(rgid):
        return _fail(ProviderOutcome.REJECTED, "not a release group id")
    known = _album_ids.get(rgid)
    if known:
        def one(data: Any) -> Any:
            rec = _obj(data, "album")
            return _album(rec, rgid) if str(rec.get("foreignAlbumId") or "").strip().lower() == rgid else None

        result = lidarr_read(f"/api/v1/album/{known}", shape=one)
        if result.outcome is ProviderOutcome.CONFIRMED:
            return result
        if result.outcome is not ProviderOutcome.NO_RESULT and result.status_code not in (404, 410):
            return result
        _album_ids.pop(rgid, None)  # gone or now another album: look it up again

    def shape(data: Any) -> Any:
        albums = [_album(a, rgid) for a in _list(data, "albums")]
        return albums or None

    result = lidarr_read("/api/v1/album", {"foreignAlbumId": rgid, "includeAllArtistAlbums": "false"}, shape=shape)
    if result.outcome is ProviderOutcome.CONFIRMED:
        if len(result.data) > 1:
            return ProviderResult("lidarr", ProviderOutcome.AMBIGUOUS, data=result.data,
                                  message="several Lidarr albums share this release group")
        result.data = result.data[0]
        _album_ids[rgid] = result.data["id"]
    return result


def _queue_row(raw: Any) -> Dict[str, Any]:
    rec = _obj(raw, "queue row")
    album_id = rec.get("albumId")
    return {"id": _int_id(rec.get("id"), "queue id"),
            "album_id": album_id if isinstance(album_id, int) and not isinstance(album_id, bool) else None,
            "title": str(rec.get("title") or ""), "status": str(rec.get("status") or ""),
            "tracked_state": str(rec.get("trackedDownloadState") or ""),
            "protocol": str(rec.get("protocol") or "")}


def queue_for_album(album_id: int, artist_id: int) -> ProviderResult:
    """Lidarr's queue rows for ``album_id`` (read through the artist's
    queue, every page). CONFIRMED with a list, possibly empty. A queue that
    changes size between pages, or is longer than the page budget, is not a
    complete answer."""
    try:
        album_id, artist_id = _int_id(album_id, "album id"), _int_id(artist_id, "artist id")
    except _Malformed as exc:
        return _fail(ProviderOutcome.REJECTED, str(exc))
    rows: List[Dict[str, Any]] = []
    total: Optional[int] = None
    for page in range(1, LIDARR_QUEUE_MAX_PAGES + 1):
        def shape(data: Any) -> Any:
            rec = _obj(data, "queue page")
            count = rec.get("totalRecords")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise _Malformed("totalRecords is not a count")
            return {"total": count, "rows": [_queue_row(r) for r in _list(rec.get("records"), "records")]}

        result = lidarr_read("/api/v1/queue", {"page": page, "pageSize": LIDARR_QUEUE_PAGE_SIZE,
                                               "artistIds": artist_id, "includeUnknownArtistItems": "false"},
                             shape=shape)
        if result.outcome is not ProviderOutcome.CONFIRMED:
            return result
        if total is not None and result.data["total"] != total:
            return _fail(ProviderOutcome.TRANSIENT_ERROR, "the queue changed while it was read")
        total = result.data["total"]
        rows.extend(result.data["rows"])
        if len(rows) >= total or not result.data["rows"]:
            break
    else:
        return _fail(ProviderOutcome.TRANSIENT_ERROR, "the queue is longer than this read covers")
    if len(rows) < (total or 0):
        return _fail(ProviderOutcome.TRANSIENT_ERROR, "the queue shrank while it was read")
    return ProviderResult("lidarr", ProviderOutcome.CONFIRMED, data=[r for r in rows if r["album_id"] == album_id])


def track_files_for_album(album_id: int) -> ProviderResult:
    """The album's track files as Lidarr knows them: CONFIRMED with a list
    of ``{"id", "path", "quality"}`` (possibly empty)."""
    try:
        album_id = _int_id(album_id, "album id")
    except _Malformed as exc:
        return _fail(ProviderOutcome.REJECTED, str(exc))

    def shape(data: Any) -> Any:
        out = []
        for raw in _list(data, "track files"):
            rec = _obj(raw, "track file")
            path = rec.get("path")
            if not isinstance(path, str) or not path:
                raise _Malformed("track file has no path")
            quality = (((rec.get("quality") or {}).get("quality") or {}).get("name")
                       if isinstance(rec.get("quality"), dict) else None)
            out.append({"id": _int_id(rec.get("id"), "track file id"), "path": path, "quality": str(quality or "")})
        return out

    result = lidarr_read("/api/v1/trackfile", {"albumId": album_id}, shape=shape)
    if result.outcome is ProviderOutcome.NO_RESULT:  # JSON null is not a list
        return _fail(ProviderOutcome.TRANSIENT_ERROR, "malformed response: track files is not a list")
    return result


def tracks_for_album(album_id: int) -> ProviderResult:
    """The tracks of the album's monitored release, as Lidarr knows them
    (``GET /api/v1/track?albumId=``): CONFIRMED with a list of
    ``{"recording_id", "has_file", "title", "duration_ms"}`` (possibly empty).
    A track without a valid recording id has ``recording_id`` "": it matches
    nothing. ``duration_ms`` is 0 when Lidarr gives no length."""
    try:
        album_id = _int_id(album_id, "album id")
    except _Malformed as exc:
        return _fail(ProviderOutcome.REJECTED, str(exc))

    def shape(data: Any) -> Any:
        out = []
        for raw in _list(data, "tracks"):
            rec = _obj(raw, "track")
            recording = str(rec.get("foreignRecordingId") or "").strip().lower()
            duration = rec.get("duration")
            out.append({"recording_id": recording if _rt._MB_UUID_RE.match(recording) else "",
                        "has_file": _flag(rec.get("hasFile"), "hasFile"), "title": str(rec.get("title") or ""),
                        "duration_ms": duration if type(duration) is int and duration > 0 else 0})
        return out

    result = lidarr_read("/api/v1/track", {"albumId": album_id}, shape=shape)
    if result.outcome is ProviderOutcome.NO_RESULT:  # JSON null is not a list
        return _fail(ProviderOutcome.TRANSIENT_ERROR, "malformed response: tracks is not a list")
    return result


def command_status(command_id: int) -> ProviderResult:
    """A Lidarr command's ``{"id", "name", "status", "message"}``; NO_RESULT
    when Lidarr no longer has the command (HTTP 404)."""
    try:
        command_id = _int_id(command_id, "command id")
    except _Malformed as exc:
        return _fail(ProviderOutcome.REJECTED, str(exc))

    def shape(data: Any) -> Any:
        rec = _obj(data, "command")
        status = rec.get("status")
        if not isinstance(status, str) or not status:
            raise _Malformed("command has no status")
        return {"id": _int_id(rec.get("id"), "command id"), "name": str(rec.get("name") or ""),
                "status": status.lower(), "message": str(rec.get("message") or "")}

    result = lidarr_read(f"/api/v1/command/{command_id}", shape=shape)
    if result.status_code in (404, 410):
        return ProviderResult("lidarr", ProviderOutcome.NO_RESULT, status_code=result.status_code)
    return result


def release_candidates(album_id: int) -> ProviderResult:
    """Lidarr's indexer candidates for ``album_id`` (its interactive search,
    ``GET /api/v1/release?albumId=``): nothing is grabbed. CONFIRMED with
    ``{"guid", "indexer_id", "title", "quality", "size", "protocol",
    "approved", "rejections", "custom_format_score"}`` rows. One attempt:
    a retry would search every indexer again."""
    try:
        album_id = _int_id(album_id, "album id")
    except _Malformed as exc:
        return _fail(ProviderOutcome.REJECTED, str(exc))

    def shape(data: Any) -> Any:
        out = []
        for raw in _list(data, "releases"):
            rec = _obj(raw, "release")
            guid = rec.get("guid")
            if not isinstance(guid, str) or not guid:
                raise _Malformed("release has no guid")
            quality = (((rec.get("quality") or {}).get("quality") or {}).get("name")
                       if isinstance(rec.get("quality"), dict) else None)
            rejections = rec.get("rejections") or []
            out.append({"guid": guid, "indexer_id": rec.get("indexerId") if isinstance(rec.get("indexerId"), int)
                        else None,
                        "title": str(rec.get("title") or ""), "quality": str(quality or ""),
                        "size": rec.get("size") if isinstance(rec.get("size"), int) else None,
                        "protocol": str(rec.get("protocol") or ""),
                        "approved": _flag(rec.get("approved"), "approved"),
                        "rejections": [str(r) for r in _list(rejections, "rejections")],
                        "custom_format_score": rec.get("customFormatScore")
                        if isinstance(rec.get("customFormatScore"), int) else 0})
        return out

    result = lidarr_read("/api/v1/release", {"albumId": album_id}, timeout=LIDARR_RELEASE_SEARCH_TIMEOUT,
                         max_attempts=1, shape=shape)
    if result.outcome is ProviderOutcome.NO_RESULT:
        return _fail(ProviderOutcome.TRANSIENT_ERROR, "malformed response: releases is not a list")
    return result
