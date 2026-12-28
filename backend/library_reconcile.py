"""Lidarr and Plex reconciliation after artist-folder consolidation moves.

Called by the consolidation workflow (Clean All) after each batch of moves:

1. before the batch: ``lidarr_snapshot(artists)`` and ``plex_snapshot(folders)``;
2. the batch moves files (not here: the transaction workflow does that);
3. after the batch: ``rescan_artists(artists, before=...)`` and
   ``plex_rescan_folders(moves, before=...)``.

Every function returns a plain dict and never raises a provider failure:
``ok`` is True only for a complete, read-back-verified answer; otherwise
``outcome`` is a ``provider_boundary.ProviderOutcome`` value and ``error``
a fixed sentence (no exception text, no URL, no key). All HTTP goes through
``provider_boundary.opened`` (ARCH-006). The only provider writes are a
Lidarr ``RescanFolders`` command and Plex partial-scan requests; no
setting of either service is changed. The contract is in
docs/ARCHITECTURE.md ("Lidarr and Plex reconciliation").

Paths: Web Manager sees the library at ``MUSIC_ROOT``; Lidarr at
``LIDARR_MUSIC_ROOT`` (blank: Lidarr's only root folder); Plex at the root
``plex_service`` already maps to (``PLEX_MUSIC_ROOTS``, else the section's
location). A path that does not map is reported, never guessed.
"""

from __future__ import annotations

import json
import os
import posixpath
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import backend.app_runtime as app_runtime
import backend.plex_service as plex_service
import backend.provider_boundary as provider_boundary
from backend.app_runtime import _s, _ur
from backend.lidarr_rgid_resolver import _lidarr_base

PO = provider_boundary.ProviderOutcome

LIDARR_RESCAN_TIMEOUT = 900.0  # a large artist folder on a slow NAS takes minutes
LIDARR_POLL_SECONDS = 3.0
PLEX_RESCAN_TIMEOUT = 900.0
PLEX_POLL_SECONDS = 5.0
PLEX_READ_SECONDS = 600.0  # one whole paged track read
PLEX_MAX_PAGES = 1000      # x PLEX_INDEX_PAGE_SIZE (500 by default) = 500k tracks
#: Lidarr command states (CommandStatus) that end a command.
_LIDARR_DONE = {"completed"}
_LIDARR_FAILED = {"failed", "aborted", "cancelled", "orphaned"}

_MESSAGES = {
    PO.NOT_CONFIGURED: "{name} is not configured",
    PO.AUTHENTICATION_ERROR: "{name} rejected the credentials",
    PO.RATE_LIMITED: "{name} is rate limiting requests; try again later",
    PO.UNAVAILABLE: "{name} is unavailable; try again later",
    PO.REJECTED: "{name} refused the request",
    PO.TRANSIENT_ERROR: "{name} did not answer usably (timeout or unexpected response)",
}


def _failure(provider: str, exc: BaseException) -> Dict[str, Any]:
    err = provider_boundary.classify_exception(exc)
    name = provider_boundary.PROVIDER_DISPLAY_NAMES.get(provider, provider)
    return {"ok": False, "outcome": err.outcome.value,
            "error": _MESSAGES.get(err.outcome, "{name} request failed").format(name=name)}


def _malformed(provider: str) -> provider_boundary.ProviderError:
    return provider_boundary.ProviderError(PO.TRANSIENT_ERROR, "malformed response", provider=provider)


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _malformed("lidarr")
    return value


# ── path translation ────────────────────────────────────────────────────────

def _norm(path: Any) -> str:
    """A POSIX path, normalized. Backslashes and surrounding spaces are kept:
    every path here is a Linux path (Web Manager, Lidarr and Plex run in
    Linux containers), where both are legal in a file name."""
    raw = _s(path)
    if not raw.strip():
        return ""
    out = posixpath.normpath(raw)
    return "/" if out in ("/", "//") else out.rstrip("/")


def rebase(path: Any, src_root: Any, dst_root: Any) -> str:
    """``path`` under ``src_root`` moved onto ``dst_root``; "" when it is not
    under ``src_root`` (case-sensitive: these are Linux paths)."""
    p, s, d = _norm(path), _norm(src_root), _norm(dst_root)
    if not (p and s and d):
        return ""
    if p == s:
        return d
    prefix = s if s.endswith("/") else s + "/"
    if not p.startswith(prefix):
        return ""
    return posixpath.join(d, p[len(prefix):])


def web_manager_root() -> str:
    return _norm(app_runtime.MUSIC_ROOT)


def lidarr_music_root(*, timeout: float = 20.0) -> Tuple[str, str]:
    """(root, source): ``LIDARR_MUSIC_ROOT``, else Lidarr's only root folder.
    ("", reason) when it cannot be known; raises ProviderError when Lidarr
    cannot be asked."""
    configured = _norm(os.environ.get("LIDARR_MUSIC_ROOT", "").strip())
    if configured:
        if not configured.startswith("/"):
            return "", "LIDARR_MUSIC_ROOT must be an absolute path"
        return configured, "LIDARR_MUSIC_ROOT"
    folders = _lidarr_json("/api/v1/rootfolder", timeout=timeout)
    if not isinstance(folders, list):
        raise _malformed("lidarr")
    paths = sorted({_norm(f.get("path")) for f in folders if isinstance(f, dict) and _norm(f.get("path"))})
    if len(paths) == 1:
        return paths[0], "lidarr_root_folder"
    return "", "set LIDARR_MUSIC_ROOT: Lidarr has %d root folders" % len(paths)


def to_lidarr_path(wm_path: Any, lidarr_root: str) -> str:
    return rebase(wm_path, web_manager_root(), lidarr_root)


def from_lidarr_path(lidarr_path: Any, lidarr_root: str) -> str:
    return rebase(lidarr_path, lidarr_root, web_manager_root())


def plex_path_map(section_key: Any = None) -> Dict[str, str]:
    """{"beets_root", "plex_root"} as plex_service maps paths (PLEX_MUSIC_ROOTS,
    else the music section's location, else identity)."""
    settings = plex_service._plex_settings()
    locations = plex_service._plex_section_locations(section_key) if section_key else []
    return plex_service._plex_selected_path_map(settings, locations)


# ── Lidarr ──────────────────────────────────────────────────────────────────

def _lidarr_json(path: str, *, method: str = "GET", body: Any = None, timeout: float = 30.0) -> Any:
    url, key = _lidarr_base()
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept": "application/json", "X-Api-Key": key}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = _ur.Request(f"{url.rstrip('/')}{path}", data=data, headers=headers, method=method)
    # A POST is never re-sent by the boundary (a second RescanFolders would
    # only queue a duplicate scan, but the rule is uniform).
    with provider_boundary.opened("lidarr", req, timeout=timeout) as resp:
        raw = resp.read()
    try:
        return json.loads(raw or b"null")
    except ValueError as exc:
        raise _malformed("lidarr") from exc


def _artist_row(artist: Dict[str, Any]) -> Dict[str, Any]:
    aid = artist.get("id")
    if isinstance(aid, bool) or not isinstance(aid, int):
        raise _malformed("lidarr")
    stats = artist.get("statistics")
    if not isinstance(stats, dict):
        raise _malformed("lidarr")
    files, tracks = _count(stats.get("trackFileCount")), _count(stats.get("trackCount"))
    return {"lidarr_id": aid, "mbid": _s(artist.get("foreignArtistId")).strip().lower(),
            "name": _s(artist.get("artistName")), "path": _norm(artist.get("path")),
            "track_file_count": files, "track_count": tracks,
            "missing_count": max(0, tracks - files),
            "size_on_disk": stats.get("sizeOnDisk") if isinstance(stats.get("sizeOnDisk"), int) else None}


def lidarr_snapshot(artists: Iterable[Any], *, timeout: float = 60.0, all_artists: bool = False) -> Dict[str, Any]:
    """Track-file and missing counts for the given artists (Artist MBIDs or
    Lidarr artist ids), from one ``GET /api/v1/artist``.

    -> {"ok", "outcome", "error", "taken_at",
        "artists": {str(lidarr_id): {"lidarr_id", "mbid", "name", "path",
                                "track_file_count", "track_count",
                                "missing_count", "size_on_disk"}},
        "not_in_lidarr": [requested keys Lidarr does not have]}
    ``missing_count`` = Lidarr's ``trackCount - trackFileCount`` (monitored
    tracks without a file: what Lidarr would search for). Keys are strings
    so the snapshot survives a JSON checkpoint unchanged. ``all_artists``
    returns every Lidarr artist from the same GET (to see which folders
    Lidarr owns under any MBID); ``not_in_lidarr`` still covers ``artists``."""
    wanted = [a for a in artists or ()]
    ids = {a for a in wanted if isinstance(a, int) and not isinstance(a, bool)}
    mbids = {_s(a).strip().lower() for a in wanted if isinstance(a, str) and _s(a).strip()}
    base = {"ok": False, "outcome": "", "error": "", "taken_at": time.time(), "artists": {}, "not_in_lidarr": []}
    try:
        rows = _lidarr_json("/api/v1/artist", timeout=timeout)
        if not isinstance(rows, list):
            raise _malformed("lidarr")
        found: Dict[str, Dict[str, Any]] = {}
        for artist in rows:
            if not isinstance(artist, dict):
                raise _malformed("lidarr")
            mbid = _s(artist.get("foreignArtistId")).strip().lower()
            if all_artists or artist.get("id") in ids or mbid in mbids:
                row = _artist_row(artist)
                found[str(row["lidarr_id"])] = row
    except Exception as exc:
        base.update(_failure("lidarr", exc))
        return base
    seen_ids = {r["lidarr_id"] for r in found.values()}
    seen_mbids = {r["mbid"] for r in found.values()}
    base.update(ok=True, outcome=PO.CONFIRMED.value if found else PO.NO_RESULT.value, artists=found,
                not_in_lidarr=sorted((ids - seen_ids), key=str) + sorted(mbids - seen_mbids))
    return base


def _wait_command(command_id: int, *, timeout: float, poll: float,
                  sleep: Callable[[float], None], clock: Callable[[], float]) -> Dict[str, Any]:
    deadline = clock() + timeout
    while True:
        cmd = _lidarr_json(f"/api/v1/command/{int(command_id)}", timeout=30)
        if not isinstance(cmd, dict):
            raise _malformed("lidarr")
        status = _s(cmd.get("status")).strip().lower()
        if status in _LIDARR_DONE or status in _LIDARR_FAILED:
            return {"id": command_id, "status": status, "result": _s(cmd.get("result")).lower()}
        if status not in {"queued", "started"}:
            raise _malformed("lidarr")
        if clock() >= deadline:
            return {"id": command_id, "status": "timeout", "result": ""}
        sleep(poll)


def rescan_artists(artists: Iterable[Any], *, before: Optional[Dict[str, Any]] = None,
                   extra_folders: Iterable[str] = (), timeout: float = LIDARR_RESCAN_TIMEOUT,
                   poll_interval: float = LIDARR_POLL_SECONDS,
                   sleep: Callable[[float], None] = time.sleep,
                   clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Rescan the affected artists' folders in Lidarr and verify the result.

    ``artists``: Artist MBIDs and/or Lidarr artist ids. ``before``: the
    ``lidarr_snapshot`` taken before the batch (taken now when omitted, which
    proves nothing about the batch: pass it). ``extra_folders``: Web Manager
    paths of emptied source folders inside a Lidarr root, so Lidarr drops
    track files it had there.

    Sends one ``RescanFolders`` command (disk only: unlike ``RefreshArtist``
    it does not re-read metadata, so album and track counts cannot change
    for unrelated reasons), polls it to the end, then reads the counts back.

    -> {"ok", "outcome", "error", "command": {"id", "status", "result"},
        "folders": [Lidarr paths scanned], "unmapped_folders": [...],
        "artists": [{"lidarr_id", "mbid", "name", "path", "before", "after",
                     "track_file_delta", "missing_delta", "regressed"}],
        "regressions": [lidarr_id...], "not_in_lidarr": [...]}
    ``ok`` only when the command completed and no artist regressed (fewer
    track files or more missing tracks than before)."""
    artists = list(artists or ())
    out: Dict[str, Any] = {"ok": False, "outcome": "", "error": "", "command": None, "folders": [],
                           "unmapped_folders": [], "artists": [], "regressions": [], "not_in_lidarr": []}
    before = before if before is not None else lidarr_snapshot(artists)
    if not before.get("ok"):
        out.update(outcome=before.get("outcome"), error=before.get("error"))
        return out
    out["not_in_lidarr"] = list(before.get("not_in_lidarr") or [])
    # Keyed by int id; accepts str keys (the JSON form) and int keys alike.
    try:
        prior: Dict[int, Dict[str, Any]] = {int(k): v for k, v in dict(before.get("artists") or {}).items()}
    except (TypeError, ValueError):
        out.update(outcome=PO.REJECTED.value, error="The Lidarr snapshot from before the batch is not usable")
        return out
    if not prior:
        out.update(ok=True, outcome=PO.NO_RESULT.value)
        return out
    try:
        extra = [f for f in extra_folders or () if _s(f).strip()]
        root = ""
        if extra:
            root, why = lidarr_music_root()
            if not root:
                out.update(outcome=PO.REJECTED.value, error=why)
                return out
        folders = sorted({r["path"] for r in prior.values() if r["path"]})
        for folder in extra:
            mapped = to_lidarr_path(folder, root)
            if mapped:
                folders.append(mapped)
            else:
                out["unmapped_folders"].append(_s(folder))
        folders = sorted(set(folders))
        out["folders"] = folders
        ids = sorted(prior)
        cmd = _lidarr_json("/api/v1/command", method="POST", timeout=30, body={
            "name": "RescanFolders", "folders": folders, "artistIds": ids,
            "filter": "known", "addNewArtists": False})
        cid = cmd.get("id") if isinstance(cmd, dict) else None
        if isinstance(cid, bool) or not isinstance(cid, int):
            raise _malformed("lidarr")
        out["command"] = _wait_command(cid, timeout=timeout, poll=poll_interval, sleep=sleep, clock=clock)
    except Exception as exc:
        out.update(_failure("lidarr", exc))
        return out
    status = out["command"]["status"]
    if status == "completed" and out["command"]["result"] == "unsuccessful":
        status = "unsuccessful"  # Lidarr finished the command but reports it failed
    if status != "completed":
        out.update(outcome=PO.TRANSIENT_ERROR.value if status == "timeout" else PO.UNAVAILABLE.value,
                   error=("Lidarr's rescan did not finish in time" if status == "timeout"
                          else f"Lidarr's rescan ended {status}"))
        return out
    after = lidarr_snapshot(ids)
    if not after.get("ok"):
        out.update(outcome=after.get("outcome"), error=after.get("error"))
        return out
    now = after.get("artists") or {}
    for aid in ids:
        b, a = prior[aid], now.get(str(aid))
        if a is None:  # the artist vanished from Lidarr during the batch
            row = {**_identity(b), "before": _counts(b), "after": None,
                   "track_file_delta": None, "missing_delta": None, "regressed": True}
        else:
            fd = a["track_file_count"] - b["track_file_count"]
            md = a["missing_count"] - b["missing_count"]
            row = {**_identity(a), "before": _counts(b), "after": _counts(a),
                   "track_file_delta": fd, "missing_delta": md, "regressed": fd < 0 or md > 0}
        out["artists"].append(row)
        if row["regressed"]:
            out["regressions"].append(aid)
    if out["regressions"]:
        out.update(outcome=PO.CONFLICT.value,
                   error="Lidarr lost track files or gained missing tracks for %d artist(s)" % len(out["regressions"]))
    else:
        out.update(ok=True, outcome=PO.CONFIRMED.value)
    return out


def _identity(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: row[k] for k in ("lidarr_id", "mbid", "name", "path")}


def _counts(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: row[k] for k in ("track_file_count", "track_count", "missing_count", "size_on_disk")}


# ── Plex ────────────────────────────────────────────────────────────────────

def _plex_section() -> Any:
    # Read the section list once ourselves: plex_service's lookup reads a
    # malformed answer as "no music section", which is bad data, not config.
    _plex_container(plex_service._plex_request("/library/sections", timeout=10))
    _, key, _ = plex_service._plex_find_music_section()
    if not key:
        raise provider_boundary.ProviderError(PO.NOT_CONFIGURED, "no music section", provider="plex")
    if not _section_key_ok(key):
        raise provider_boundary.ProviderError(PO.REJECTED, "unexpected section key", provider="plex")
    return str(key)


def _section_key_ok(key: Any) -> bool:
    """Plex section keys are numeric; anything else would go into a URL path."""
    return isinstance(key, (str, int)) and not isinstance(key, bool) and str(key).isdigit()


def _plex_container(answer: Any) -> Dict[str, Any]:
    mc = answer.get("MediaContainer") if isinstance(answer, dict) else None
    if not isinstance(mc, dict):
        raise _malformed("plex")
    return mc


def _under_any(path: str, prefixes: List[str]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def _plex_tracks_under(section_key: Any, plex_folders: List[str], path_map: Dict[str, str]) -> Dict[str, Any]:
    """{web manager path: track row} for every Plex track part under the folders."""
    tracks: Dict[str, Any] = {}
    start, size = 0, int(app_runtime.PLEX_INDEX_PAGE_SIZE)
    deadline = time.time() + PLEX_READ_SECONDS  # _plex_request takes a time.time() deadline
    for _page in range(PLEX_MAX_PAGES):
        mc = _plex_container(plex_service._plex_request(
            f"/library/sections/{section_key}/all",
            {"type": 10, "X-Plex-Container-Start": start, "X-Plex-Container-Size": size}, attempts=2,
            deadline=deadline))
        page = mc.get("Metadata") or []
        if not isinstance(page, list):
            raise _malformed("plex")
        for track in page:
            if not isinstance(track, dict):
                continue
            for part in plex_service._plex_track_part_paths(track):
                ppath = _norm(part)
                if not _under_any(ppath, plex_folders):
                    continue
                wm = rebase(ppath, path_map["plex_root"], path_map["beets_root"]) or ppath
                tracks[wm] = {"rating_key": _s(track.get("ratingKey")), "plex_path": ppath,
                              "user_rating": track.get("userRating"), "view_count": track.get("viewCount", 0),
                              "skip_count": track.get("skipCount", 0), "last_viewed_at": track.get("lastViewedAt")}
        start += len(page)
        total = mc.get("totalSize")
        if not page or (isinstance(total, int) and start >= total) or len(page) < size:
            return tracks
    raise provider_boundary.ProviderError(PO.TRANSIENT_ERROR, "too many pages", provider="plex")


def _plex_folders(folders: Iterable[str], path_map: Dict[str, str]) -> Tuple[List[str], List[str]]:
    mapped, unmapped = [], []
    for folder in folders or ():
        p = rebase(folder, path_map["beets_root"], path_map["plex_root"])
        (mapped if p else unmapped).append(p or _s(folder))
    return sorted(set(mapped)), unmapped


def plex_snapshot(folders: Iterable[str]) -> Dict[str, Any]:
    """Plex's tracks under the given Web Manager folders.

    -> {"ok", "outcome", "error", "taken_at", "section_key", "path_map",
        "folders": [the requested folders, normalized], "unmapped_folders": [...],
        "tracks": {web manager path: {"rating_key", "plex_path", "user_rating",
                                      "view_count", "skip_count", "last_viewed_at"}}}
    One paged read of the music section's tracks (filtered locally: Plex
    has no folder filter for tracks)."""
    folders = sorted({_norm(f) for f in folders or () if _norm(f)})
    out: Dict[str, Any] = {"ok": False, "outcome": "", "error": "", "taken_at": time.time(),
                           "section_key": None, "path_map": {}, "folders": folders,
                           "unmapped_folders": [], "tracks": {}}
    if not plex_service._plex_configured():
        out.update(outcome=PO.NOT_CONFIGURED.value, error="Plex is not configured")
        return out
    try:
        key = _plex_section()
        path_map = plex_path_map(key)
        plex_folders, unmapped = _plex_folders(folders, path_map)
        tracks = _plex_tracks_under(key, plex_folders, path_map) if plex_folders else {}
    except Exception as exc:
        out.update(_failure("plex", exc))
        return out
    out.update(ok=True, outcome=PO.CONFIRMED.value if tracks else PO.NO_RESULT.value, section_key=key,
               path_map=path_map, unmapped_folders=unmapped, tracks=tracks)
    return out


def _plex_refreshing(section_key: Any) -> bool:
    mc = _plex_container(plex_service._plex_request("/library/sections", timeout=10))
    for sec in mc.get("Directory") or []:
        if isinstance(sec, dict) and _s(sec.get("key")) == _s(section_key):
            return bool(sec.get("refreshing"))
    raise _malformed("plex")


def _plex_scan(section_key: Any, plex_folders: List[str], *, deadline: float, poll: float,
               sleep: Callable[[float], None], clock: Callable[[], float]) -> bool:
    """Partial-scan each folder, then wait until the section stops refreshing.
    False when the deadline passed first."""
    for folder in plex_folders:
        plex_service._plex_request(f"/library/sections/{section_key}/refresh", {"path": folder},
                                   timeout=15, attempts=2)
    sleep(poll)  # Plex may report "not refreshing" for a moment before the scan starts
    while _plex_refreshing(section_key):
        if clock() >= deadline:
            return False
        sleep(poll)
    return True


def plex_rescan_folders(moves: Mapping[str, str], *, before: Dict[str, Any],
                        timeout: float = PLEX_RESCAN_TIMEOUT, poll_interval: float = PLEX_POLL_SECONDS,
                        sleep: Callable[[float], None] = time.sleep,
                        clock: Callable[[], float] = time.monotonic) -> Dict[str, Any]:
    """Partial-scan the folders a batch touched, then verify Plex has the moved tracks.

    ``moves``: {old Web Manager file path: new Web Manager file path}.
    ``before``: the ``plex_snapshot`` of the old folders taken before the batch.
    Destination folders are scanned first, then the emptied sources, so Plex
    sees the new file before it notices the old one is gone.

    -> {"ok", "outcome", "error", "scanned": [Plex folders], "unmapped_folders",
        "expected", "matched", "missing": [new paths Plex does not list],
        "rating_key_kept", "user_data_checked", "user_data_changed": [
            {"path", "before", "after"}], "stale_old_paths": [old paths Plex still lists]}
    ``ok`` when every moved file is in Plex and every track Plex had before
    kept its ratingKey (playlist membership), rating and play counts."""
    out: Dict[str, Any] = {"ok": False, "outcome": "", "error": "", "scanned": [], "unmapped_folders": [],
                           "expected": len(moves), "matched": 0, "missing": [], "rating_key_kept": 0,
                           "user_data_checked": 0, "user_data_changed": [], "stale_old_paths": []}
    if not before or not before.get("ok"):
        out.update(outcome=(before or {}).get("outcome") or PO.REJECTED.value,
                   error="No usable Plex snapshot from before the batch")
        return out
    covered = [f for f in before.get("folders") or () if isinstance(f, str) and f]
    if not all(_under_any(_norm(old), covered) for old in moves):
        # Without the old paths in the snapshot a changed ratingKey or lost
        # play count could not be seen, and the check would pass vacuously.
        out.update(outcome=PO.REJECTED.value,
                   error="The Plex snapshot from before the batch does not cover every moved file")
        return out
    if not _section_key_ok(before.get("section_key")):
        out.update(outcome=PO.REJECTED.value, error="The Plex snapshot from before the batch is not usable")
        return out
    try:
        key = str(before["section_key"])
        path_map = before["path_map"]
        dest, d_unmapped = _plex_folders({posixpath.dirname(_norm(n)) for n in moves.values()}, path_map)
        src, s_unmapped = _plex_folders({posixpath.dirname(_norm(o)) for o in moves}, path_map)
        src = [f for f in src if f not in dest]
        out.update(scanned=dest + src, unmapped_folders=d_unmapped + s_unmapped)
        deadline = clock() + timeout
        done = True
        for group in (dest, src):
            if group:
                done = _plex_scan(key, group, deadline=deadline, poll=poll_interval,
                                  sleep=sleep, clock=clock) and done
        after = _plex_tracks_under(key, dest + src, path_map)
    except Exception as exc:
        out.update(_failure("plex", exc))
        return out
    prior = before.get("tracks") or {}
    for old, new in moves.items():
        old, new = _norm(old), _norm(new)
        now = after.get(new)
        if now is None:
            out["missing"].append(new)
            continue
        out["matched"] += 1
        if old in after:
            out["stale_old_paths"].append(old)
        was = prior.get(old)
        if was is None:
            continue
        out["user_data_checked"] += 1
        if was["rating_key"] == now["rating_key"]:
            out["rating_key_kept"] += 1
        keep = ("rating_key", "user_rating", "view_count", "skip_count")
        if any(was.get(k) != now.get(k) for k in keep):
            out["user_data_changed"].append({"path": new, "before": {k: was.get(k) for k in keep},
                                             "after": {k: now.get(k) for k in keep}})
    if not done:
        out.update(outcome=PO.TRANSIENT_ERROR.value, error="Plex's scan did not finish in time")
    elif out["missing"] or out["user_data_changed"] or out["unmapped_folders"]:
        out.update(outcome=PO.CONFLICT.value,
                   error="Plex does not show every moved track with its play history "
                         "(%d missing, %d changed)" % (len(out["missing"]), len(out["user_data_changed"])))
    else:
        out.update(ok=True, outcome=PO.CONFIRMED.value)
    return out


__all__ = ["rebase", "web_manager_root", "lidarr_music_root", "to_lidarr_path", "from_lidarr_path",
           "plex_path_map", "lidarr_snapshot", "rescan_artists", "plex_snapshot", "plex_rescan_folders"]
