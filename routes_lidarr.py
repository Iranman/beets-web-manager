"""Lidarr integration routes.

Registered after app.py initializes. Keeps Lidarr HTTP glue out of the large app
module while reusing the existing acquisition helpers and outbound URL policy.
"""
import backend.app_runtime as app_runtime
import backend.provider_boundary as provider_boundary
import json
import re
import urllib.error
import urllib.parse
from typing import Any, Dict, List, Tuple

from flask import jsonify, request

from backend.acquisition_batch import failure_reason
from backend.acquisition_service import (
    LIDARR_WANTED_CHANGED,
    LIDARR_WANTED_OVER_BUDGET,
    lidarr_artist_index,
    lidarr_wanted_from_snapshot,
)
from backend.job_contract import WorkflowBusyError

from app import (  # noqa: E402
    LIDARR_KEY,
    LIDARR_URL,
    LIDARR_SEARCH_MAX_ALBUMS,
    lidarr_album_search,
    _s,
    _ur,
    app,
)


# The Lidarr endpoint the outbound policy trusts for Lidarr's own calls is
# exactly the one the resolver uses (backend.app_runtime.LIDARR_URL: env, then
# the LIDARR_URL_FILE fallback and default, resolved at boot). Read live so an
# operator's private LAN URL is trusted without an allowlist entry, like Plex.
provider_boundary.register_configured_url("lidarr", lambda: _s(getattr(app_runtime, "LIDARR_URL", "")))


def _lidarr_config_error() -> str:
    if not LIDARR_KEY:
        return "LIDARR_API_KEY not configured"
    if not LIDARR_URL:
        return "LIDARR_URL not configured"
    return ""


def _lidarr_headers() -> Dict[str, str]:
    return {"Accept": "application/json", "Content-Type": "application/json", "X-Api-Key": LIDARR_KEY}


def _lidarr_url(path: str, params: Dict[str, Any] | None = None) -> str:
    base = LIDARR_URL.rstrip("/")
    suffix = path if path.startswith("/") else f"/{path}"
    query = urllib.parse.urlencode(params or {}, doseq=True)
    return f"{base}{suffix}{'?' + query if query else ''}"


def _lidarr_request_json(path: str, *, params: Dict[str, Any] | None = None,
                         method: str = "GET", body: Dict[str, Any] | None = None, timeout: float = 20) -> Any:
    error = _lidarr_config_error()
    if error:
        raise RuntimeError(error)
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = _ur.Request(_lidarr_url(path, params), data=data, headers=_lidarr_headers(), method=method)
    with provider_boundary.opened("lidarr", req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw or b"{}")


def _http_error_message(exc: Exception) -> Tuple[str, int]:
    block = provider_boundary.outbound_block(exc, "lidarr")
    if block:  # before the ValueError branch: OutboundPolicyError is one
        return block["error"], 502
    if provider_boundary.unresolved_host(exc):  # DNS failure under secure_urlopen
        return "Could not reach Lidarr", 502
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (401, 403):
            return "Lidarr rejected the API key", 502
        return f"Lidarr returned HTTP {exc.code}", 502
    if isinstance(exc, ValueError):  # json.JSONDecodeError: not a reachability problem
        return "Lidarr returned an unexpected response", 502
    if isinstance(exc, WorkflowBusyError):
        return failure_reason("already_downloading"), 409
    if isinstance(exc, RuntimeError):
        # Only the known configuration message is shown; any other
        # RuntimeError text stays in the log (QA K6).
        config_error = _lidarr_config_error()
        if config_error and str(exc) == config_error:
            return config_error, 503
        return "The Lidarr request failed", 502
    if isinstance(exc, TimeoutError):  # read timeout; a connect timeout is wrapped in URLError
        return "Lidarr did not respond in time", 504
    return "Could not reach Lidarr", 502


def _norm(value: str) -> str:
    return "".join(ch.lower() for ch in _s(value) if ch.isalnum())


def _artist_name(artist: Dict[str, Any]) -> str:
    return _s(artist.get("artistName") or artist.get("name") or artist.get("title") or "")


def _album_year(album: Dict[str, Any]) -> str:
    for key in ("releaseDate", "release_date", "firstReleaseDate"):
        value = _s(album.get(key) or "")
        if len(value) >= 4:
            return value[:4]
    year = album.get("year")
    return _s(year or "")


def _cover_url(album: Dict[str, Any]) -> str:
    for image in album.get("images") or []:
        if not isinstance(image, dict):
            continue
        if _s(image.get("coverType") or "").lower() in {"cover", "poster"}:
            return _s(image.get("remoteUrl") or image.get("url") or "")
    return ""


def _album_path(album: Dict[str, Any], artist_path: str) -> str:
    return _s(album.get("path") or album.get("folder") or album.get("albumFolder") or artist_path)


def _album_payload(album: Dict[str, Any], artist_path: str) -> Dict[str, Any]:
    stats = album.get("statistics") or {}
    track_count = int(stats.get("trackCount") or album.get("trackCount") or 0)
    track_file_count = int(stats.get("trackFileCount") or album.get("trackFileCount") or 0)
    percent = stats.get("percentOfTracks", album.get("percent", 0))
    try:
        percent_value = float(percent or 0)
    except (TypeError, ValueError):
        percent_value = 0.0
    disk_path = _album_path(album, artist_path)
    return {
        "lidarr_id": int(album.get("id") or 0),
        "title": _s(album.get("title") or album.get("albumTitle") or ""),
        "year": _album_year(album),
        "album_type": _s(album.get("albumType") or album.get("type") or ""),
        "monitored": bool(album.get("monitored", True)),
        "track_file_count": track_file_count,
        "track_count": track_count,
        "percent": round(max(0.0, min(100.0, percent_value)), 1),
        # NOTE: Lidarr's foreignAlbumId is the release-GROUP MBID (mb_releasegroupid),
        # not the release-level mb_albumid. The "mb_albumid" key name is a historical
        # misnomer kept for the existing frontend caller; see
        # backend.lidarr_rgid_resolver for the correctly-named release-group resolver.
        "mb_albumid": _s(album.get("foreignAlbumId") or album.get("mbAlbumId") or ""),
        "cover_url": _cover_url(album),
        "disk_path": disk_path,
        "aldir": disk_path,
    }


_MBID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _find_artist(artists: List[Dict[str, Any]], name: str, mbid: str = "") -> Dict[str, Any] | None:
    if mbid:  # the artist's MusicBrainz ID is exact: no name guessing
        return next((artist for artist in artists if artist.get("mbid") == mbid), None)
    wanted = _norm(name)
    if not wanted:
        return None
    exact = [artist for artist in artists if _norm(_artist_name(artist)) == wanted]
    if exact:
        return exact[0]
    contains = [artist for artist in artists if wanted in _norm(_artist_name(artist))]
    return contains[0] if contains else None


_WANTED_PAGE_MAX = 5000
_WANTED_FIXED_ERRORS = frozenset({
    "Could not reach Lidarr",
    "Lidarr returned an unexpected response",
    "Lidarr rejected the API key",
    "Lidarr is rate limiting requests",
    "Lidarr did not respond in time (wanted list)",
    LIDARR_WANTED_OVER_BUDGET,
    LIDARR_WANTED_CHANGED,
})


def _wanted_error_text(error: str) -> str:
    """Map a wanted-list fetch reason to a fixed, safe text."""
    if error in _WANTED_FIXED_ERRORS:
        return error
    if re.fullmatch(r"Lidarr refused the request \(HTTP \d{3}\)", error):
        return error
    if error.startswith("Lidarr is blocked by the outbound network policy."):
        return "Lidarr is blocked by the outbound network policy."
    return "Could not reach Lidarr"


@app.get("/api/wanted/lidarr")
def wanted_lidarr():
    # Check configuration ourselves, via this file's own type-safe
    # _lidarr_config_error(), rather than pattern-matching the text of
    # whatever the wanted-list fetch (acquisition_service) recorded -- that
    # function's error string is either this same fixed message or an
    # unbounded str(exc) from its own broad except clause, and no
    # substring match on exception text can safely tell them apart.
    config_error = _lidarr_config_error()
    if config_error:
        return jsonify({"ok": False, "error": config_error, "missing": [], "total": 0}), 503
    # One page of the list (a large Lidarr wants tens of thousands of albums).
    offset, limit = request.args.get("offset", "0"), request.args.get("limit", str(_WANTED_PAGE_MAX))
    # isdecimal + isascii: "²" is a digit to isdigit() but not to int().
    if not (offset.isascii() and limit.isascii() and offset.isdecimal() and limit.isdecimal()
            and len(offset) <= 9 and len(limit) <= 9 and 1 <= int(limit) <= _WANTED_PAGE_MAX):
        return jsonify({"ok": False, "error": f"offset must be 0 or more and limit 1-{_WANTED_PAGE_MAX}",
                        "missing": [], "total": 0}), 400
    offset, limit = int(offset), int(limit)
    # Served from the Find Music snapshot: the paged fetch (minutes on a large or
    # slow Lidarr) runs in the background build job, never on a request thread.
    rows, error, status = lidarr_wanted_from_snapshot()
    # Show the reason only when it is one of _lidarr_wanted_error's fixed
    # texts (QA D13); anything else is never echoed (CodeQL #407).
    safe_error = _wanted_error_text(error) if error else None
    lidarr = {key: status.get(key) for key in ("state", "fetched_at", "age_seconds", "last_good", "partial",
                                               "rows_from_last_good", "rows_reconstructed", "job_id", "refreshing")}
    if rows is None:
        if error:
            return jsonify({"ok": False, "error": safe_error, "missing": [], "total": 0, "lidarr": lidarr}), 502
        # Nothing fetched yet: say so instead of answering an empty list.
        return jsonify({"ok": False, "pending": True, "missing": [], "total": None, "lidarr": lidarr,
                        "error": "The Lidarr wanted list is being fetched in the background; try again shortly."}), 202
    # stale: rows are the last good fetch's (the latest fetch failed or is old), or only the
    # Lidarr rows a pre-upgrade list kept.
    stale = bool(error) or status.get("state") == "stale" or bool(status.get("rows_reconstructed"))
    return jsonify({"ok": True, "missing": rows[offset:offset + limit], "total": len(rows), "offset": offset,
                    "limit": limit, "lidarr": lidarr, "error": safe_error, "stale": stale})


@app.get("/api/lidarr/artist-albums-by-name")
def lidarr_artist_albums_by_name():
    name = _s(request.args.get("name") or "").strip()
    mbid = _s(request.args.get("mbid") or "").strip().lower()
    if mbid and not _MBID_RE.match(mbid):
        return jsonify({"ok": False, "error": "mbid must be a MusicBrainz artist ID", "albums": []}), 400
    if not name and not mbid:
        return jsonify({"ok": False, "error": "name is required", "albums": []}), 400
    config_error = _lidarr_config_error()
    if config_error:
        return jsonify({"ok": False, "error": config_error, "albums": []}), 503
    try:
        # The artist list is cached (lidarr_artist_index): Lidarr's full
        # /api/v1/artist takes seconds on a large library, so it is not read per call.
        artist = _find_artist(lidarr_artist_index(), name, mbid)
        if not artist:
            return jsonify({"ok": True, "found": False, "albums": [], "lidarr_artist": "", "artist_path": ""})
        artist_path = _s(artist.get("path") or "")
        # One artist's albums; a large discography (hundreds of releases) needs more than 20 s.
        album_data = _lidarr_request_json("/api/v1/album", params={"artistId": artist["id"]}, timeout=60)
        albums = album_data if isinstance(album_data, list) else []
        payload = [_album_payload(album, artist_path) for album in albums if isinstance(album, dict)]
        return jsonify({
            "ok": True,
            "found": True,
            "albums": payload,
            "lidarr_artist": _artist_name(artist),
            "artist_path": artist_path,
        })
    except Exception as exc:  # network/config boundary; response is redacted
        message, status = _http_error_message(exc)
        return jsonify({"ok": False, "error": message, "albums": []}), status


@app.post("/api/lidarr/command")
def lidarr_command():
    payload = request.get_json(silent=True) or {}
    name = _s(payload.get("name") or "")
    if name != "AlbumSearch":
        return jsonify({"ok": False, "error": "unsupported Lidarr command"}), 400
    raw_ids = payload.get("albumIds") or []
    # A list of at most 1000 entries, each a positive int or a string of
    # ASCII digits; anything else (true, 3.7, Infinity, "1e3") is refused
    # outright (security S1/C6).
    if not isinstance(raw_ids, list) or len(raw_ids) > 1000:
        return jsonify({"ok": False, "error": "albumIds must be a list of positive IDs"}), 400
    album_ids = []
    for raw in raw_ids:
        valid = (isinstance(raw, int) and not isinstance(raw, bool)) or (
            isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 18)
        try:
            value = int(raw) if valid else 0
        except (ValueError, OverflowError):
            value = 0
        if not value > 0:
            return jsonify({"ok": False, "error": "albumIds must be a list of positive IDs"}), 400
        album_ids.append(value)
    album_ids = list(dict.fromkeys(album_ids))  # each album once, in the order asked
    if not album_ids:
        return jsonify({"ok": False, "error": "albumIds must include at least one positive ID"}), 400
    if len(album_ids) > LIDARR_SEARCH_MAX_ALBUMS:
        return jsonify({"ok": False, "error": f"Search at most {LIDARR_SEARCH_MAX_ALBUMS} albums at a time"}), 400
    try:
        # Invariant I (#889 review round 11): the library is read under each
        # album's release-group lock before anything is sent to Lidarr.
        body, status = lidarr_album_search(
            album_ids,
            lambda album_id: _lidarr_request_json(f"/api/v1/album/{album_id}"),
            lambda ids: _lidarr_request_json("/api/v1/command", method="POST", body={"name": name, "albumIds": ids}))
        return jsonify(body), status
    except Exception as exc:  # network/config boundary; response is redacted
        message, status = _http_error_message(exc)
        return jsonify({"ok": False, "error": message}), status
