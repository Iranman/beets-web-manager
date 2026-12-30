"""MusicBrainz / AcoustID API helpers — no app.py dependencies."""
import backend.provider_boundary as provider_boundary
import gzip, json, logging, math, os, re, shutil, subprocess, threading, time
import urllib.error, urllib.parse, urllib.request
from backend.security import install_secure_urllib
install_secure_urllib()
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.title_normalize import restore_time_colon_title

_ur = urllib.request
_up = urllib.parse
_ACOUSTID_LOOKUP_LOCK = threading.Lock()
_ACOUSTID_NEXT_LOOKUP_AT = 0.0
try:
    _ACOUSTID_MIN_INTERVAL_SECONDS = max(0.0, float(os.environ.get("ACOUSTID_MIN_INTERVAL_SECONDS", "0.35") or "0.35"))
except Exception:
    _ACOUSTID_MIN_INTERVAL_SECONDS = 0.35

_MB_UUID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)

_JUNK_TITLE_RE = re.compile(
    r'\s*[\(\[【][^\)\]】]*(official|video|audio|lyric|hd|hq|mv|music|explicit|clean|remaster|live)[^\)\]】]*[\)\]】]',
    re.I
)


def _mb_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8", errors="replace").strip()
        except Exception:
            return ""
    return str(value).strip()


def _mb_int(value: Any, default: int = 0) -> int:
    try:
        if value in (None, ""):
            return default
        return int(value)
    except Exception:
        return default


def _mb_credit_text(credits: Any) -> str:
    parts: List[str] = []
    for credit in credits or []:
        if not isinstance(credit, dict):
            continue
        name = _mb_text(credit.get("name") or (credit.get("artist") or {}).get("name"))
        if not name:
            continue
        join = _mb_text(credit.get("joinphrase"))
        parts.append(f"{name}{join}")
    return "".join(parts).strip()


def _mb_first_artist_id(credits: Any) -> str:
    for credit in credits or []:
        if isinstance(credit, dict):
            artist_id = _mb_text((credit.get("artist") or {}).get("id"))
            if artist_id:
                return artist_id
    return ""


def _mb_medium_track_count(medium: Any) -> Optional[int]:
    """A medium's track count, or None when MusicBrainz data doesn't state a valid one."""
    raw = medium.get("track-count") if isinstance(medium, dict) else None
    if isinstance(raw, str) and raw.strip().isdecimal():
        return int(raw)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return None


def _mb_total_track_count(media: Any) -> int:
    """Tracks across a release's media; 0 (unknown) unless every medium states a valid count.

    A partial sum must not read as a release's size: media counted [10, "x"] could
    otherwise pass as an exact 10-track match and beat a valid edition.
    """
    counts = [_mb_medium_track_count(medium) for medium in media or []]
    return 0 if None in counts else sum(counts)


def _mb_release_track_count(release: Dict[str, Any]) -> int:
    return _mb_total_track_count(release.get("media"))


_VINYL_KEYWORDS = {"vinyl", '7"', '10"', '12"', "shellac", "78"}


def _is_vinyl(mediums: List[Dict[str, Any]]) -> bool:
    return any(k in (m.get("format") or "").lower() for m in mediums for k in _VINYL_KEYWORDS)


def _label_details(label_info: Any) -> tuple[str, List[str], List[str], List[Dict[str, str]]]:
    """(primary label, labels, catalog numbers, label entries) of a release's label-info."""
    labels: List[str] = []
    catalog_numbers: List[str] = []
    entries: List[Dict[str, str]] = []
    if isinstance(label_info, list):
        for li in label_info:
            if not isinstance(li, dict):
                continue
            label_name = str((li.get("label") or {}).get("name") or "").strip()
            catalog = str(li.get("catalog-number") or "").strip()
            if label_name:
                labels.append(label_name)
            if catalog:
                catalog_numbers.append(catalog)
            if label_name or catalog:
                entries.append({"label": label_name, "catalog_number": catalog})
    return (labels[0] if labels else ""), labels, catalog_numbers, entries


def _media_summary(media_list: Any) -> tuple[int, List[str], List[Dict[str, Any]], str]:
    """(total tracks, formats, mediums, display summary) of a release's media."""
    formats: List[str] = []
    mediums: List[Dict[str, Any]] = []
    for medium in media_list or []:
        if not isinstance(medium, dict):
            continue
        fmt = str(medium.get("format") or "").strip()
        count = _mb_medium_track_count(medium) or 0
        if fmt and fmt not in formats:
            formats.append(fmt)
        mediums.append({
            "position": int(medium.get("position") or len(mediums) + 1),
            "format": fmt,
            "tracks": count,
        })
    summary = " + ".join(f"{m['format'] or 'Medium'} ({m['tracks']})" for m in mediums)
    return _mb_total_track_count(media_list), formats, mediums, summary


def _cover_art_details(caa: Any) -> tuple[Optional[bool], Optional[bool], int]:
    if isinstance(caa, dict):
        return bool(caa.get("artwork")), bool(caa.get("front")), int(caa.get("count") or 0)
    return None, None, 0


def _mb_release_track_for_recording(release: Dict[str, Any], mb_trackid: str) -> tuple:
    target = _mb_text(mb_trackid).lower()
    for medium in release.get("media") or []:
        for track in medium.get("tracks") or []:
            recording = track.get("recording") or {}
            if _mb_text(recording.get("id")).lower() == target:
                return medium, track
    return {}, {}


def _compact_mb_recording_release(release: Dict[str, Any], mb_trackid: str) -> Dict[str, Any]:
    release_id = _mb_text(release.get("id"))
    release_group = release.get("release-group") or {}
    release_group_id = _mb_text(release_group.get("id"))
    medium, track = _mb_release_track_for_recording(release, mb_trackid)
    track_recording = track.get("recording") or {}
    release_artist = _mb_credit_text(release.get("artist-credit"))
    date = _mb_text(release.get("date"))
    medium_position = _mb_int(medium.get("position"), 0)
    track_position = _mb_int(track.get("position"), 0)
    track_number = _mb_text(track.get("number") or track.get("position"))
    medium_format = _mb_text(medium.get("format"))
    duration_ms = _mb_int(track.get("length") or track_recording.get("length"), 0)
    track_count = _mb_release_track_count(release)
    return {
        "mb_albumid": release_id,
        "mb_url": f"https://musicbrainz.org/release/{release_id}" if release_id else "",
        "album": _mb_text(release.get("title")),
        "artist": release_artist,
        "date": date,
        "year": date[:4] if date[:4].isdigit() else "",
        "country": _mb_text(release.get("country")),
        "status": _mb_text(release.get("status")),
        "mb_releasegroupid": release_group_id,
        "mb_releasegroupurl": f"https://musicbrainz.org/release-group/{release_group_id}" if release_group_id else "",
        "release_group_primary_type": _mb_text(release_group.get("primary-type")),
        "release_group_secondary_types": release_group.get("secondary-types") or [],
        "disc": str(medium_position) if medium_position else "",
        "medium_position": medium_position or None,
        "medium_format": medium_format,
        "media_format": medium_format,
        "track": track_number,
        "track_number": track_number,
        "track_position": track_position or None,
        "tracktotal": str(_mb_int(medium.get("track-count"), 0)) if medium else "",
        "tracks": track_count,
        "track_count": track_count,
        "duration_ms": duration_ms or None,
    }


#: recording id -> MusicBrainz disambiguation (answers only; never failures).
_MB_DISAMBIGUATION_CACHE: Dict[str, str] = {}
_MB_DISAMBIGUATION_LOCK = threading.Lock()
#: After a failed MusicBrainz request, skip disambiguation lookups until this
#: monotonic time, so a batch during an outage does not wait on MB per file.
_MB_DISAMBIGUATION_DOWN_SECONDS = 60.0
_MB_DISAMBIGUATION_DOWN_UNTIL = 0.0


def mb_recording_disambiguation(recording_id: str) -> Optional[str]:
    """MusicBrainz disambiguation of one recording, through the provider
    boundary: "" when it has none, None when MusicBrainz could not be asked
    or did not answer for that exact id (outage, throttle, merged or unknown
    id). Answers are cached for the process; after a failed request every
    lookup returns None for _MB_DISAMBIGUATION_DOWN_SECONDS (outage only).

    AcoustID's lookup meta returns no disambiguation, and the
    equivalent-recording rule needs it to tell a clean, live or re-recorded
    twin from the requested recording (callers fail closed on None)."""
    rid = str(recording_id or "").strip().lower()
    if not _MB_UUID_RE.match(rid):
        return None
    global _MB_DISAMBIGUATION_DOWN_UNTIL
    with _MB_DISAMBIGUATION_LOCK:
        if rid in _MB_DISAMBIGUATION_CACHE:
            return _MB_DISAMBIGUATION_CACHE[rid]
        if time.monotonic() < _MB_DISAMBIGUATION_DOWN_UNTIL:
            return None
    req = _ur.Request(f"https://musicbrainz.org/ws/2/recording/{rid}?fmt=json",
                      headers={"User-Agent": "BeetsWebControl/1.0"})
    try:
        with provider_boundary.opened("musicbrainz", req, timeout=10) as r:
            data = json.loads(r.read())
    except Exception:
        with _MB_DISAMBIGUATION_LOCK:
            _MB_DISAMBIGUATION_DOWN_UNTIL = time.monotonic() + _MB_DISAMBIGUATION_DOWN_SECONDS
        return None
    if not isinstance(data, dict) or str(data.get("id") or "").strip().lower() != rid:
        return None
    value = str(data.get("disambiguation") or "").strip()
    with _MB_DISAMBIGUATION_LOCK:
        if len(_MB_DISAMBIGUATION_CACHE) >= 10000:  # ponytail: wholesale reset, LRU if it ever matters
            _MB_DISAMBIGUATION_CACHE.clear()
        _MB_DISAMBIGUATION_CACHE[rid] = value
    return value


def _fetch_mb_recording_details(mb_trackid: str, preferred_albumid: str = "") -> dict:
    """Fetch full recording details from MusicBrainz.

    The response keeps all linked releases so callers can compare a recording
    against local album/year tags instead of treating the first release as the
    only valid album context.
    """
    url = (f"https://musicbrainz.org/ws/2/recording/{mb_trackid}"
           "?inc=releases+release-groups+artist-credits+media+genres&fmt=json")
    req = _ur.Request(url, headers={"User-Agent": "BeetsWebControl/1.0"})
    try:
        with provider_boundary.opened("musicbrainz", req, timeout=10) as r:
            data = json.loads(r.read())
    except Exception:
        return {}

    result: dict = {
        "recording_id": _mb_text(data.get("id") or mb_trackid),
        "recording_title": _mb_text(data.get("title")),
        "recording_first_release_date": _mb_text(data.get("first-release-date")),
        "recording_length_ms": _mb_int(data.get("length"), 0) or None,
    }

    credits = data.get("artist-credit", [])
    artist_str = _mb_credit_text(credits)
    if artist_str:
        result["artist"] = artist_str
        result["recording_artist"] = artist_str
    artist_id = _mb_first_artist_id(credits)
    if artist_id:
        result["mb_artistid"] = artist_id

    genres = sorted(data.get("genres", []), key=lambda g: g.get("count", 0), reverse=True)
    if genres:
        result["genre"] = _mb_text(genres[0].get("name"))

    releases = data.get("releases", [])
    linked_releases = [
        _compact_mb_recording_release(r, mb_trackid)
        for r in releases
        if isinstance(r, dict)
    ]
    result["linked_releases"] = linked_releases
    result["same_recording_release_count"] = len(linked_releases)
    if not linked_releases:
        return result

    _CR = {"US": 0, "USA": 0, "XW": 1, "WORLDWIDE": 1, "GB": 2, "CA": 3, "AU": 4}
    preferred = _mb_text(preferred_albumid).lower()
    best = next((r for r in linked_releases if preferred and _mb_text(r.get("mb_albumid")).lower() == preferred), None)
    if not best:
        rec_title_norm = re.sub(r"[^a-z0-9]+", " ", _mb_text(data.get("title")).casefold()).strip()
        rec_artist_norm = re.sub(r"[^a-z0-9]+", " ", artist_str.casefold()).strip()

        def _albumish_penalty(release: Dict[str, Any]) -> int:
            title_norm = re.sub(r"[^a-z0-9]+", " ", _mb_text(release.get("album")).casefold()).strip()
            track_count = _mb_int(release.get("track_count") or release.get("tracks"), 0)
            primary_type = _mb_text(release.get("release_group_primary_type")).casefold()
            single_like = primary_type == "single" or (rec_title_norm and title_norm == rec_title_norm and 0 < track_count <= 2)
            if single_like:
                return 3
            if primary_type == "album":
                return 0
            if primary_type == "ep":
                return 1
            return 2

        def _release_artist_penalty(release: Dict[str, Any]) -> int:
            rel_artist_norm = re.sub(r"[^a-z0-9]+", " ", _mb_text(release.get("artist")).casefold()).strip()
            if not rec_artist_norm or not rel_artist_norm:
                return 1
            if rel_artist_norm == rec_artist_norm or rel_artist_norm in rec_artist_norm or rec_artist_norm in rel_artist_norm:
                return 0
            if rel_artist_norm in {"various artists", "various"}:
                return 3
            return 2

        def _rrank(release: Dict[str, Any]):
            cc = _CR.get(_mb_text(release.get("country")).upper(), 99)
            yr = _mb_text(release.get("year") or "9999")[:4] or "9999"
            return (_albumish_penalty(release), _release_artist_penalty(release), cc, yr)

        best = min(linked_releases, key=_rrank)

    result["selected_release"] = best
    result["mb_albumid"] = best.get("mb_albumid", "")
    result["album"] = best.get("album", "")
    result["albumartist"] = best.get("artist", "")
    result["year"] = best.get("year", "")
    result["date"] = best.get("date", "")
    result["country"] = best.get("country", "")
    result["mb_releasegroupid"] = best.get("mb_releasegroupid", "")
    result["mb_releasegroupurl"] = best.get("mb_releasegroupurl", "")
    result["release_group_primary_type"] = best.get("release_group_primary_type", "")
    result["medium_format"] = best.get("medium_format", "")
    result["media_format"] = best.get("media_format", "")
    result["track"] = best.get("track", "")
    result["tracktotal"] = best.get("tracktotal", "")
    result["disc"] = best.get("disc", "")
    result["disctotal"] = str(max(1, len({r.get("medium_position") for r in linked_releases if r.get("medium_position")}))) if linked_releases else ""
    return result


def _mb_unavailable(ex: BaseException) -> Optional[provider_boundary.ProviderError]:
    """The error to raise when MusicBrainz could not be asked (outage,
    timeout, 401, 429, 5xx, malformed reply); None when MusicBrainz answered
    by refusing this particular query (a 4xx), which is an empty answer.
    Retries already happened inside provider_boundary.opened (BA-5)."""
    err = provider_boundary.classify_exception(ex)
    if err.outcome == provider_boundary.ProviderOutcome.REJECTED and err.status_code is not None:
        return None
    return provider_boundary.ProviderError(err.outcome, f"MusicBrainz unavailable ({err})", provider="musicbrainz",
                                           status_code=err.status_code, retry_after=err.retry_after)


def _mb_recording_search(title: str, artist: str, limit: int = 8):
    """Query MusicBrainz for recording candidates. Returns list of candidate dicts."""
    parts = []
    if title:  parts.append(f'recording:"{title}"')
    if artist: parts.append(f'artist:"{artist}"')
    if not parts:
        return []
    params = _up.urlencode({"query": " AND ".join(parts), "limit": limit, "fmt": "json"})
    url = f"https://musicbrainz.org/ws/2/recording?{params}"
    req = _ur.Request(url, headers={"User-Agent": "BeetsWebControl/1.0 (beets-webcontrol)"})
    try:
        with provider_boundary.opened("musicbrainz", req, timeout=10) as r:
            data = json.loads(r.read())
        out = []
        for rec in data.get("recordings", []):
            mb_id   = rec.get("id", "")
            score   = int(rec.get("score", 0))
            t_title = rec.get("title", "")
            ac      = rec.get("artist-credit", [])
            artists = " / ".join(x.get("artist", {}).get("name", "")
                                 for x in ac if isinstance(x, dict))
            releases = rec.get("releases", [])
            rel = releases[0] if releases else {}
            rel_title = rel.get("title", "")
            rel_year  = (rel.get("date") or "")[:4]
            dur_ms = rec.get("length") or 0
            dur_s  = dur_ms // 1000
            dur    = f"{dur_s//60}:{dur_s%60:02d}" if dur_s else ""
            out.append({
                "score":      score,
                "mb_trackid": mb_id,
                "mb_url":     f"https://musicbrainz.org/recording/{mb_id}",
                "title":      t_title,
                "artist":     artists,
                "album":      rel_title,
                "mb_albumid": rel.get("id", ""),
                "mb_albumids": [r.get("id", "") for r in releases if r.get("id")],
                "year":       rel_year,
                "duration":   dur,
            })
        return out
    except Exception as ex:
        unavailable = _mb_unavailable(ex)
        if unavailable is not None:
            raise unavailable from ex
        return []


# ── Edition preference (MB_EDITION_PREFERENCE) ───────────────────────────────
# Which EDITION of a Release Group to prefer once tracklist fit has ranked the
# candidate editions. It is SECONDARY to fit: the release-search ranker sorts by
# how well each edition fits the folder (track count) FIRST, then applies this
# preference. It only ever reorders editions WITHIN a Release Group and can
# never pick or change a Release Group (mb_releasegroupid), a score, or any
# acceptance gate.
#
# Syntax (all three fields optional, case-insensitive, ';'-separated):
#   "format=cd,digital,vinyl; country=us,gb; type=album,ep"
# An unset, blank, or unparseable value reproduces the long-standing default:
# non-vinyl media before vinyl, US/worldwide before other countries, and no
# release-type opinion -- so nothing changes for anyone who sets nothing.
_DEFAULT_COUNTRY_RANK = {"US": 0, "USA": 0, "XW": 1, "WORLDWIDE": 1, "GB": 2, "CA": 3, "AU": 4}


def _parse_edition_preference(raw: str) -> Dict[str, tuple]:
    """MB_EDITION_PREFERENCE -> {"format"/"country"/"type": ordered tuple}.
    A field the user did not set is absent, so its default applies."""
    pref: Dict[str, tuple] = {}
    for part in (raw or "").split(";"):
        name, sep, values = part.partition("=")
        name = name.strip().lower()
        if not sep or name not in ("format", "country", "type"):
            continue
        items = tuple(v.strip().lower() for v in values.split(",") if v.strip())
        if items:
            pref[name] = items
    return pref


_EDITION_PREFERENCE = _parse_edition_preference(os.environ.get("MB_EDITION_PREFERENCE", ""))


def _rel_format_tokens(rel: Dict[str, Any]) -> List[str]:
    toks = [str(f).lower() for f in (rel.get("formats") or [])]
    if rel.get("format_summary"):
        toks.append(str(rel["format_summary"]).lower())
    if rel.get("is_vinyl"):
        toks.append("vinyl")
    return toks


def _edition_preference_key(rel: Dict[str, Any], pref: Dict[str, tuple]) -> tuple:
    """(format_rank, country_rank, type_rank); lower is more preferred. With no
    configured preference this is exactly the historical non-vinyl/US ranking
    (plus a constant no-opinion release-type term that never reorders)."""
    fmt_order = pref.get("format")
    if fmt_order is None:
        fmt_rank = 1 if rel.get("is_vinyl") else 0
    else:
        toks = _rel_format_tokens(rel)
        fmt_rank = next((i for i, want in enumerate(fmt_order)
                         if any(want in t for t in toks)), len(fmt_order))

    country = str(rel.get("country") or "").upper()
    country_order = pref.get("country")
    if country_order is None:
        country_rank = _DEFAULT_COUNTRY_RANK.get(country, 99)
    else:
        country_rank = next((i for i, c in enumerate(country_order) if c == country.lower()),
                            len(country_order))

    type_order = pref.get("type")
    if not type_order:
        type_rank = 0
    else:
        ptype = str(rel.get("release_group_primary_type") or "").lower()
        type_rank = next((i for i, t in enumerate(type_order) if t == ptype), len(type_order))

    return (fmt_rank, country_rank, type_rank)


def _mb_release_search(album: str, artist: str, limit: int = 8,
                       year: str = "", track_count: int = 0,
                       log: Optional[list] = None,
                       artist_mbid: str = "",
                       release_group_id: str = ""):
    """Query MusicBrainz for release candidates.

    Returns up to `limit` entries — de-duplicated across pressings of the same
    album.  When choosing among pressings, priority is:
      1. Non-vinyl before vinyl (CD / Digital Media preferred)
      2. US release first, Worldwide/XW fallback, then other countries (GB, CA, AU, …)
      3. Year match (if caller supplies a guessed year)
      4. Track-count match (if caller supplies expected track count)
      5. MusicBrainz relevance score

    Pass artist_mbid (UUID) when known — uses arid: scoped search which is more
    reliable than artist name search for non-ASCII or unusual artist names.
    """
    _MB_UUID_RE = re.compile(
        r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I
    )
    parts = []
    # ARCH-030 2.5: when a carrier pins the canonical Release Group, scope the
    # search to it with rgid: -- a binding seed, never title reconstruction.
    # This part alone is a valid query, so the candidate pool starts from the
    # Release Group's own releases even with no title/artist text supplied.
    rgid = (release_group_id or "").strip().lower()
    if rgid and _MB_UUID_RE.match(rgid):
        parts.append(f'rgid:{rgid}')
    if album:  parts.append(f'release:"{album}"')
    if artist_mbid and _MB_UUID_RE.match(artist_mbid.strip()):
        parts.append(f'arid:{artist_mbid.strip().lower()}')
    elif artist:
        parts.append(f'artist:"{artist}"')
    if not parts:
        return []
    fetch_limit = min(limit * 8, 100)
    params = _up.urlencode({"query": " AND ".join(parts),
                            "limit": fetch_limit, "fmt": "json"})
    url = f"https://musicbrainz.org/ws/2/release?{params}"
    req = _ur.Request(url, headers={"User-Agent": "BeetsWebControl/1.0 (beets-webcontrol)"})
    data: Dict[str, Any] = {}
    # BA-5: provider_boundary.opened already retries (musicbrainz policy);
    # a second loop here multiplied the requests. An outage raises -- it is
    # never "no candidates".
    try:
        with provider_boundary.opened("musicbrainz", req, timeout=25) as r:
            data = json.loads(r.read())
    except Exception as ex:
        unavailable = _mb_unavailable(ex)
        if log is not None:
            log.append(f"  WARN: MusicBrainz release search failed: {unavailable or ex}")
        if unavailable is not None:
            raise unavailable from ex
        return []

    def _edition_summary(rel: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "score": rel.get("score", 0),
            "mb_albumid": rel.get("mb_albumid", ""),
            "mb_url": rel.get("mb_url", ""),
            "mb_releasegroupid": rel.get("mb_releasegroupid", ""),
            "mb_releasegroupurl": rel.get("mb_releasegroupurl", ""),
            "release_group_primary_type": rel.get("release_group_primary_type", ""),
            "album": rel.get("album", ""),
            "artist": rel.get("artist", ""),
            "year": rel.get("year", ""),
            "date": rel.get("date", ""),
            "country": rel.get("country", ""),
            "label": rel.get("label", ""),
            "labels": rel.get("labels", []) or [],
            "catalog_numbers": rel.get("catalog_numbers", []) or [],
            "label_entries": rel.get("label_entries", []) or [],
            "barcode": rel.get("barcode", ""),
            "tracks": rel.get("tracks", 0),
            "formats": rel.get("formats", []) or [],
            "mediums": rel.get("mediums", []) or [],
            "format_summary": rel.get("format_summary", ""),
            "is_vinyl": bool(rel.get("is_vinyl")),
            "status": rel.get("status", ""),
            "packaging": rel.get("packaging", ""),
            "cover_art": rel.get("cover_art"),
            "front_art": rel.get("front_art"),
            "cover_art_count": int(rel.get("cover_art_count") or 0),
        }

    all_releases = []
    for rel in data.get("releases", []):
        mb_id     = rel.get("id", "")
        score     = int(rel.get("score", 0))
        r_title   = rel.get("title", "")
        full_date = rel.get("date") or ""
        r_date    = full_date[:4]
        r_country = rel.get("country", "")
        li = rel.get("label-info", [])
        r_label, labels, catalog_numbers, label_entries = _label_details(li)
        ac = rel.get("artist-credit", [])
        artists = " / ".join(x.get("artist", {}).get("name", "")
                             for x in ac if isinstance(x, dict))
        media    = rel.get("media", [])
        r_tracks, r_formats, mediums, format_summary = _media_summary(media)
        r_vinyl   = _is_vinyl(mediums)
        cover_art, front_art, cover_art_count = _cover_art_details(rel.get("cover-art-archive"))
        rg = rel.get("release-group") or {}
        rg_id = str(rg.get("id") or "").strip().lower()
        rg_primary_type = str(rg.get("primary-type") or "").strip()
        all_releases.append({
            "score":      score,
            "mb_albumid": mb_id,
            "mb_url":     f"https://musicbrainz.org/release/{mb_id}",
            "mb_releasegroupid": rg_id,
            "mb_releasegroupurl": f"https://musicbrainz.org/release-group/{rg_id}" if rg_id else "",
            "release_group_primary_type": rg_primary_type,
            "album":      r_title,
            "artist":     artists,
            "year":       r_date,
            "date":       full_date,
            "label":      r_label,
            "labels":     labels,
            "catalog_numbers": catalog_numbers,
            "label_entries": label_entries,
            "country":    r_country,
            "barcode":    rel.get("barcode", "") or "",
            "tracks":     r_tracks,
            "formats":    r_formats,
            "mediums":    mediums,
            "format_summary": format_summary,
            "is_vinyl":   r_vinyl,
            "status":     rel.get("status", "") or "",
            "packaging":  rel.get("packaging", "") or "",
            "cover_art":  cover_art,
            "front_art":  front_art,
            "cover_art_count": cover_art_count,
        })

    def _rank(rel) -> tuple:
        # Edition preference (format/country/type; default non-vinyl/US) is
        # SECONDARY -- tracklist fit (track-count match/closeness) ranks first.
        pref_key     = _edition_preference_key(rel, _EDITION_PREFERENCE)
        year_miss    = 0 if (not year or rel["year"][:4] == str(year)[:4]) else 2
        # tracks == 0 is an unknown count (_mb_total_track_count): below any valid edition.
        track_unknown = 1 if track_count and not rel["tracks"] else 0
        track_delta  = abs(int(rel["tracks"]) - int(track_count)) if track_count and rel["tracks"] else 0
        track_miss   = 0 if (not track_count or rel["tracks"] == track_count) else 1
        score_pts    = -rel["score"]
        if track_count:
            return (track_unknown, track_miss, track_delta, *pref_key, year_miss, score_pts)
        return (*pref_key, year_miss, track_miss, score_pts)

    groups: dict = OrderedDict()
    for rel in all_releases:
        rg_key = rel.get("mb_releasegroupid", "")
        key = rg_key if rg_key else (rel["artist"].lower().strip(), rel["album"].lower().strip())
        groups.setdefault(key, []).append(rel)

    result = []
    for releases in groups.values():
        ranked = sorted(releases, key=_rank)
        best = dict(ranked[0])
        best["edition_count"] = len(ranked)
        best["edition_alternates"] = [
            _edition_summary(rel) for rel in ranked[1:8]
        ]
        result.append(best)

    return result[:limit]


def _fetch_mb_release_group_strict(mb_id: str) -> str:
    """Release Group id of a Release as MusicBrainz states it, or "" when
    MusicBrainz answered without a usable one (not found, no group, malformed
    body). A failure to get an answer (down, timeout, 429, 5xx) raises, so a
    caller can tell an outage from a real "no group"."""
    mb_id = (mb_id or "").strip().lower()
    if not _MB_UUID_RE.match(mb_id):
        return ""
    req = urllib.request.Request(f"https://musicbrainz.org/ws/2/release/{mb_id}?inc=release-groups&fmt=json",
                                 headers={"User-Agent": "BeetsWebControl/1.0"})
    try:
        with provider_boundary.opened("musicbrainz", req, timeout=15) as r:
            rel = json.loads(r.read())
    except urllib.error.HTTPError as ex:
        if ex.code in (400, 404):
            return ""
        raise
    except ValueError:  # MusicBrainz answered, but not with JSON
        return ""
    group = rel.get("release-group") if isinstance(rel, dict) else None
    return str(group.get("id") or "") if isinstance(group, dict) else ""


def _fetch_mb_release_candidate(mb_id: str) -> Optional[Dict[str, Any]]:
    """Fetch a single MB release by UUID and return a candidate dict.

    Returns the same shape as _mb_release_search entries so callers can mix them.
    Returns None on any failure.
    """
    mb_id = (mb_id or "").strip().lower()
    if not _MB_UUID_RE.match(mb_id):
        return None
    try:
        url = (f"https://musicbrainz.org/ws/2/release/{mb_id}"
               "?inc=artist-credits+media+labels+release-groups&fmt=json")
        req = _ur.Request(url, headers={"User-Agent": "BeetsWebControl/1.0"})
        with provider_boundary.opened("musicbrainz", req, timeout=15) as r:
            rel = json.loads(r.read())
    except Exception:
        return None

    artists = " / ".join(
        str((ac.get("artist") or {}).get("name") or ac.get("name") or "")
        for ac in (rel.get("artist-credit") or [])
        if isinstance(ac, dict)
    ).strip()

    primary_label, labels, catalog_numbers, label_entries = _label_details(rel.get("label-info"))
    total_tracks, formats, mediums, format_summary = _media_summary(rel.get("media"))
    is_vinyl = _is_vinyl(mediums)
    full_date = str(rel.get("date") or "")
    cover_art, front_art, cover_art_count = _cover_art_details(rel.get("cover-art-archive"))

    rg = rel.get("release-group") or {}
    rg_id = str(rg.get("id") or "").strip().lower()
    return {
        "score":             80,
        "mb_albumid":        mb_id,
        "mb_url":            f"https://musicbrainz.org/release/{mb_id}",
        "mb_releasegroupid": rg_id,
        "mb_releasegroupurl": f"https://musicbrainz.org/release-group/{rg_id}" if rg_id else "",
        "release_group_primary_type": str(rg.get("primary-type") or "").strip(),
        "album":             str(rel.get("title") or "").strip(),
        "artist":            artists,
        "year":              full_date[:4],
        "date":              full_date,
        "label":             primary_label,
        "labels":            labels,
        "catalog_numbers":   catalog_numbers,
        "label_entries":     label_entries,
        "country":           str(rel.get("country") or "").strip(),
        "barcode":           str(rel.get("barcode") or "").strip(),
        "tracks":            total_tracks,
        "formats":           formats,
        "mediums":           mediums,
        "format_summary":    format_summary,
        "is_vinyl":          is_vinyl,
        "status":            str(rel.get("status") or "").strip(),
        "packaging":         str(rel.get("packaging") or "").strip(),
        "cover_art":         cover_art,
        "front_art":         front_art,
        "cover_art_count":   cover_art_count,
        "edition_count":     1,
        "edition_alternates": [],
    }


#: Bounds on the edition-key MusicBrainz lookup (supporting evidence only):
#: at most this many ISRC recording lookups per folder, and this many release
#: UUIDs kept per key kind. Keeps the lookup bounded and off the critical path.
_EDITION_MAX_ISRC_LOOKUPS = 4
_EDITION_MAX_RELEASES_PER_KEY = 8


def _mb_edition_search_release_ids(query: str, limit: int) -> List[str]:
    """Release UUIDs for one MusicBrainz release-search query (barcode / catno).

    Edition-level SUPPORTING evidence only: any failure or outage returns [],
    never raises -- edition evidence is off the critical path and must be a
    clean no-op when MusicBrainz is unreachable (never a block)."""
    params = _up.urlencode({"query": query, "limit": limit, "fmt": "json"})
    req = _ur.Request(f"https://musicbrainz.org/ws/2/release?{params}",
                      headers={"User-Agent": "BeetsWebControl/1.0 (beets-webcontrol)"})
    try:
        with provider_boundary.opened("musicbrainz", req, timeout=15) as r:
            data = json.loads(r.read())
    except Exception:
        return []
    out: List[str] = []
    for rel in (data.get("releases") or []):
        rid = str((rel or {}).get("id") or "").strip().lower()
        if _MB_UUID_RE.match(rid):
            out.append(rid)
    return out


def _mb_isrc_release_ids(isrc: str) -> List[str]:
    """Release UUIDs an ISRC maps to (ISRC -> recordings -> releases).

    Edition-level SUPPORTING evidence only: any failure returns [] (clean
    no-op)."""
    req = _ur.Request(
        f"https://musicbrainz.org/ws/2/isrc/{_up.quote(isrc, safe='')}?inc=releases&fmt=json",
        headers={"User-Agent": "BeetsWebControl/1.0 (beets-webcontrol)"})
    try:
        with provider_boundary.opened("musicbrainz", req, timeout=15) as r:
            data = json.loads(r.read())
    except Exception:
        return []
    out: List[str] = []
    for rec in (data.get("recordings") or []):
        for rel in ((rec or {}).get("releases") or []):
            rid = str((rel or {}).get("id") or "").strip().lower()
            if _MB_UUID_RE.match(rid):
                out.append(rid)
    return out


def _mb_releases_for_edition_keys(barcode: str = "", catalog_number: str = "",
                                  label: str = "", isrcs: Any = (),
                                  log: Optional[list] = None) -> Dict[str, List[str]]:
    """Edition-level SUPPORTING evidence (ARCH-002 CANDIDATE_GENERATION_ONLY).

    MusicBrainz release UUIDs that an exact barcode, catalogue number (+label
    when known), or ISRC carried by the local files names. The result is used
    only to prefer/confirm the right EDITION (release) within a Release Group a
    stronger evidence tier already proposed, and as surfaced supporting
    evidence -- it NEVER establishes a Release Group on its own and can never
    change the canonical album identity (``mb_releasegroupid``); each release
    it names still passes the same identity gate as any other candidate.

    Returns ``{release_uuid: [kind, ...]}`` where kind is ``"barcode"``,
    ``"catalog_number"`` or ``"isrc"``. Absent keys, or any failed/empty
    lookup, yield ``{}``. Never raises (clean no-op off the critical path).
    Bounded: one barcode query, one catno query, and at most
    ``_EDITION_MAX_ISRC_LOOKUPS`` ISRC queries."""
    out: Dict[str, List[str]] = {}

    def _add(rids: List[str], kind: str) -> None:
        for rid in rids:
            kinds = out.setdefault(rid, [])
            if kind not in kinds:
                kinds.append(kind)

    clean_barcode = re.sub(r"\s+", "", str(barcode or ""))
    if clean_barcode.isdigit():
        _add(_mb_edition_search_release_ids(f'barcode:{clean_barcode}',
                                            _EDITION_MAX_RELEASES_PER_KEY), "barcode")

    # Strip embedded double quotes so a stray ``"`` in a catalogue number or
    # label cannot break out of the quoted Lucene phrase (a malformed query
    # would just match nothing -- this keeps it well-formed, not a security fix).
    catno = str(catalog_number or "").replace('"', "").strip()
    if catno:
        query = f'catno:"{catno}"'
        lbl = str(label or "").replace('"', "").strip()
        if lbl:
            query += f' AND label:"{lbl}"'
        _add(_mb_edition_search_release_ids(query, _EDITION_MAX_RELEASES_PER_KEY), "catalog_number")

    seen: set = set()
    for raw in isrcs or []:
        code = re.sub(r"[^A-Za-z0-9]", "", str(raw or "")).upper()
        if len(code) != 12 or code in seen:
            continue
        if len(seen) >= _EDITION_MAX_ISRC_LOOKUPS:
            break
        seen.add(code)
        _add(_mb_isrc_release_ids(code), "isrc")

    for rid in out:
        out[rid] = sorted(out[rid])
    if log is not None and out:
        log.append(f"  Edition evidence matched {len(out)} MusicBrainz release(s) "
                   "by barcode/catalogue number/ISRC")
    return out


def _clean_for_mb(title: str, artist: str):
    """Strip YouTube-style junk and split 'Artist - Title' when artist is missing."""
    if not artist and " - " in title:
        parts = title.split(" - ", 1)
        artist, title = parts[0].strip(), parts[1].strip()
    title = restore_time_colon_title(title)
    title = _JUNK_TITLE_RE.sub("", title).strip()
    title = re.sub(r'\s+(ft\.|feat\.)\s+.+$', '', title, flags=re.I).strip()
    return title, artist


_ACOUSTID_SERVICE_ERRORS_LOGGED: set = set()
ACOUSTID_LAST_SERVICE_ERROR: Dict[str, Any] = {}


def _note_acoustid_service_error(http_status: int, body: Any) -> None:
    """Record and log (once per error code per process) an AcoustID service
    error. Never logs the API key or fingerprint."""
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    message = str(error.get("message") or "") if isinstance(error, dict) else ""
    ACOUSTID_LAST_SERVICE_ERROR.update({
        "http_status": int(http_status or 0), "code": code, "message": message[:200], "at": time.time(),
    })
    key = (http_status, code)
    if key in _ACOUSTID_SERVICE_ERRORS_LOGGED:
        return
    _ACOUSTID_SERVICE_ERRORS_LOGGED.add(key)
    hint = " -- check ACOUSTID_API_KEY" if code in _ACOUSTID_AUTH_CODES else ""
    logging.getLogger("helpers_mb").warning(
        "AcoustID lookup rejected by service (http=%s code=%s message=%s)%s; "
        "fingerprint evidence is unavailable until this is fixed.",
        http_status, code, message[:200], hint,
    )


#: AcoustID service error codes (https://acoustid.org/webservice) that mean
#: "we could not ask", never "no match".
_ACOUSTID_AUTH_CODES = {4, 6}          # invalid API key / invalid user API key
_ACOUSTID_THROTTLE_CODES = {14}        # too many requests
_ACOUSTID_UNAVAILABLE_CODES = {5}      # internal error


def _acoustid_parse_candidates(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """AcoustID lookup JSON -> recording candidates, best result first.

    MI-16: every recording of each of the top 5 results is kept (a per-result
    cap made a target ranked 4th read as CONFLICT). ``mb_releasegroupid`` is
    set only when the recording maps to exactly one release group; otherwise
    it is empty and the full set is in ``mb_releasegroupids`` with
    ``release_group_ambiguous`` -- a recording on an album and a single is
    not evidence for either release group.

    ``sources`` is the number of AcoustID submissions linking the fingerprint
    to the recording (None when the response omits it). A recording with
    fewer than ACOUSTID_WEAK_SOURCES_RATIO of the best-sourced recording's
    sources is marked ``weak_sources``: on its own it neither confirms nor
    contradicts a recording (see track_alignment.strong_only_agrees)."""
    out = []
    seen_mbids: set = set()
    for result in (data.get("results") or [])[:5]:
        confidence = _acoustid_score_percent(result.get("score"))
        acoustid_id = str(result.get("id") or "")
        for rec in (result.get("recordings") or []):
            mb_id = rec.get("id", "")
            if not mb_id or mb_id in seen_mbids:
                continue
            seen_mbids.add(mb_id)
            t_title  = rec.get("title", "")
            artists  = " / ".join(a.get("name", "") for a in (rec.get("artists") or []))
            # meta=releasegroups makes AcoustID nest each release inside its
            # release group and omit recordings[].releases (acoustid-server
            # api/v2 inject_recordings); read both shapes.
            nested_groups = rec.get("releasegroups") or rec.get("release-groups") or []
            releases = list(rec.get("releases") or []) + [
                r for rg in nested_groups if isinstance(rg, dict)
                for r in (rg.get("releases") or []) if isinstance(r, dict)]
            rel = releases[0] if releases else {}
            rel_title = rel.get("title", "")
            rel_year  = (rel.get("date", {}).get("year") if isinstance(rel.get("date"), dict) else "")
            mb_albumids = list(dict.fromkeys(r.get("id", "") for r in releases if r.get("id")))
            rg_titles: Dict[str, str] = {}
            rg_secondary: set = set()
            for rg in nested_groups:
                if isinstance(rg, dict) and rg.get("id"):
                    rg_titles.setdefault(str(rg["id"]).strip().lower(), rg.get("title", ""))
                    rg_secondary.update(str(t) for t in (rg.get("secondarytypes") or []) if t)
            if not rg_titles:
                for rel_item in releases:
                    rel_rg = (
                        rel_item.get("releasegroup")
                        or rel_item.get("release-group")
                        or rel_item.get("release_group")
                        or {}
                    )
                    if isinstance(rel_rg, dict) and rel_rg.get("id"):
                        rg_titles.setdefault(str(rel_rg["id"]).strip().lower(), rel_rg.get("title", ""))
            rg_ids = list(rg_titles)
            rg_id = rg_ids[0] if len(rg_ids) == 1 else ""
            rg_title = rg_titles[rg_id] if rg_id else ""
            out.append({
                "score":       confidence,
                "acoustid_id": acoustid_id,
                "mb_trackid":  mb_id,
                "mb_url":      f"https://musicbrainz.org/recording/{mb_id}",
                "title":       t_title,
                "artist":      artists,
                "album":       rel_title or rg_title,
                "year":        str(rel_year) if rel_year else "",
                "duration":    "",
                "source":      "acoustid",
                "mb_albumids": mb_albumids,
                "mb_releasegroupid": rg_id,
                "mb_releasegroupids": rg_ids,
                "release_group_ambiguous": len(rg_ids) > 1,
                "release_group": rg_title,
                "sources": _acoustid_sources(rec.get("sources")),
                # MusicBrainz length of this recording (SECONDS, AcoustID
                # meta), not the file's measured length -- hence not "duration".
                "recording_duration": _acoustid_recording_duration(rec.get("duration")),
                "release_group_secondary_types": sorted(rg_secondary),
                "release_group_titles": [t for t in rg_titles.values() if t],
            })
    top_sources = max((row["sources"] for row in out if row["sources"] is not None), default=0)
    for row in out:
        row["weak_sources"] = bool(
            top_sources and row["sources"] is not None
            and row["sources"] < top_sources * ACOUSTID_WEAK_SOURCES_RATIO)
    return out


#: A recording linked by fewer than this share of the best-sourced
#: recording's AcoustID submissions is weak (often a mislinked submission).
ACOUSTID_WEAK_SOURCES_RATIO = 0.25


def _acoustid_recording_duration(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _acoustid_sources(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):  # json.loads accepts Infinity / 1e400
        return None


def _acoustid_score_percent(value: Any) -> int:
    """AcoustID result score (0..1) as an integer percent; a missing,
    non-numeric or non-finite score is 0 (below every floor), never an error."""
    try:
        score = float(value or 0)
    except (TypeError, ValueError):
        return 0
    return int(round(score * 100)) if math.isfinite(score) else 0


ACOUSTID_NOT_CONFIGURED_MESSAGE = (
    "AcoustID not configured: set ACOUSTID_API_KEY to an application key from "
    "https://acoustid.org/new-application"
)


def acoustid_api_key() -> str:
    """The AcoustID application (lookup) key: ACOUSTID_API_KEY, then the
    legacy ACOUSTID_KEY alias. There is deliberately no built-in fallback
    key (IA-12): without a configured key, lookups report not_configured."""
    for name in ("ACOUSTID_API_KEY", "ACOUSTID_KEY"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def acoustid_lookup_outcome(file_path: str):
    """fpcalc + AcoustID lookup as a typed ProviderResult (ARCH-006).

    confirmed/no_result are answers; a missing key (not_configured), a
    missing fpcalc, a rejected key, a throttle, an outage or a timeout is
    reported as such and is never presented -- or cached by callers -- as
    "no match"."""
    from backend.provider_boundary import (
        ProviderError, ProviderOutcome, ProviderResult, call_with_retry, classify_http,
    )

    aid_key = acoustid_api_key()
    if not aid_key:
        return ProviderResult("acoustid", ProviderOutcome.NOT_CONFIGURED, data=[],
                              message=ACOUSTID_NOT_CONFIGURED_MESSAGE)

    fpcalc = shutil.which("fpcalc") or "/usr/bin/fpcalc"
    if not Path(fpcalc).exists():
        return ProviderResult("acoustid", ProviderOutcome.UNAVAILABLE, data=[], message="fpcalc is not installed")
    try:
        r = subprocess.run([fpcalc, "-json", file_path], capture_output=True, text=True, timeout=30)
        # QA 0.4.0 B2: fpcalc 1.5.1 (Debian bookworm) exits 3 with "Error
        # decoding audio frame (End of file)" yet prints a valid fingerprint,
        # so the exit code alone is not proof of failure; the JSON is.
        if r.returncode != 0:
            logging.getLogger("helpers_mb").debug("fpcalc exited %s for %s: %s", r.returncode, file_path, (r.stderr or "").strip()[:200])
        if r.returncode in (126, 127) and not r.stdout.strip():
            # Loader/exec failure (e.g. a missing shared library): the tool, not this file.
            return ProviderResult("acoustid", ProviderOutcome.UNAVAILABLE, data=[], message="fpcalc could not be run")
        fp_data = json.loads(r.stdout) if r.stdout.strip() else {}
        if not isinstance(fp_data, dict):
            fp_data = {}
    except subprocess.TimeoutExpired:
        # This file, not AcoustID, failed: flag it so callers can tell the two apart.
        return ProviderResult("acoustid", ProviderOutcome.TRANSIENT_ERROR, data=[], message="fpcalc timed out",
                              evidence={"fingerprintable": False})
    except OSError:
        # fpcalc itself could not be started (permissions, bad binary, no
        # resources): every file would fail the same way, so not per-file.
        return ProviderResult("acoustid", ProviderOutcome.UNAVAILABLE, data=[], message="fpcalc could not be run")
    except ValueError:
        fp_data = {}
    try:
        duration = int(fp_data.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    fingerprint = str(fp_data.get("fingerprint") or "").strip()
    if not fingerprint or duration < 5:
        # No usable fingerprint means AcoustID was never asked: "not
        # checked", never NO_RESULT, so callers do not cache it (D11/#252).
        return ProviderResult("acoustid", ProviderOutcome.UNAVAILABLE, data=[],
                              message="audio could not be fingerprinted", evidence={"fingerprintable": False})
    # POST with a gzip-compressed form body (AcoustID accepts
    # Content-Encoding: gzip): fingerprints are several KB and a GET puts
    # them, with the key, in the URL. Through provider_boundary like any call.
    body = gzip.compress(_up.urlencode({
        "client":      aid_key,
        "meta":        "recordings releases releasegroups sources",
        "duration":    duration,
        "fingerprint": fingerprint,
        "format":      "json",
    }).encode("ascii"))
    req = _ur.Request(
        "https://api.acoustid.org/v2/lookup",
        data=body,
        headers={"User-Agent": "BeetsWebControl/1.0",
                 "Content-Type": "application/x-www-form-urlencoded",
                 "Content-Encoding": "gzip"},
        method="POST",
    )

    def _once():
        global _ACOUSTID_NEXT_LOOKUP_AT
        with _ACOUSTID_LOOKUP_LOCK:
            now = time.monotonic()
            if _ACOUSTID_NEXT_LOOKUP_AT > now:
                time.sleep(_ACOUSTID_NEXT_LOOKUP_AT - now)
            _ACOUSTID_NEXT_LOOKUP_AT = time.monotonic() + _ACOUSTID_MIN_INTERVAL_SECONDS
        try:
            with provider_boundary.opened("acoustid", req, timeout=15, max_attempts=1) as r2:
                data = json.loads(r2.read())
            status_code = 200
        except urllib.error.HTTPError as http_err:
            try:
                data = json.loads(http_err.read() or b"{}")
            except Exception:
                data = {}
            _note_acoustid_service_error(http_err.code, data)
            code = ((data.get("error") or {}) if isinstance(data, dict) else {}).get("code")
            if code in _ACOUSTID_AUTH_CODES:
                raise ProviderError(ProviderOutcome.AUTHENTICATION_ERROR, "AcoustID rejected the API key",
                                    status_code=http_err.code)
            if code in _ACOUSTID_THROTTLE_CODES:
                raise ProviderError(ProviderOutcome.RATE_LIMITED, "AcoustID throttled the request",
                                    status_code=http_err.code)
            raise ProviderError(classify_http(http_err.code, http_err.headers), f"AcoustID HTTP {http_err.code}",
                                status_code=http_err.code)
        if not isinstance(data, dict) or data.get("status") != "ok":
            _note_acoustid_service_error(0, data if isinstance(data, dict) else {})
            code = ((data.get("error") or {}) if isinstance(data, dict) else {}).get("code")
            if code in _ACOUSTID_AUTH_CODES:
                raise ProviderError(ProviderOutcome.AUTHENTICATION_ERROR, "AcoustID rejected the API key")
            if code in _ACOUSTID_THROTTLE_CODES:
                raise ProviderError(ProviderOutcome.RATE_LIMITED, "AcoustID throttled the request")
            if code in _ACOUSTID_UNAVAILABLE_CODES:
                raise ProviderError(ProviderOutcome.UNAVAILABLE, "AcoustID internal error")
            raise ProviderError(ProviderOutcome.TRANSIENT_ERROR, "AcoustID returned an error status")
        out = _acoustid_parse_candidates(data)
        # fpcalc already measured the file's duration (SECONDS) to build the
        # fingerprint. Surface it as evidence so the deterministic-metadata-slot
        # tier (ADR-0007) has a measured duration for a NO_RESULT file, where
        # there is no matched hit to carry one. Fingerprint-derived, never a
        # local media-tag read.
        return ProviderResult("acoustid", ProviderOutcome.CONFIRMED if out else ProviderOutcome.NO_RESULT,
                              data=out, status_code=status_code,
                              evidence={"duration": duration, "fingerprintable": True})

    result = call_with_retry("acoustid", _once, max_attempts=2, base_backoff=1.0)
    if result.data is None:
        result.data = []
    return result


def _resolve_release_group_to_release(rg_mbid: str, log: list,
                                      year: str = "", track_count: int = 0) -> str:
    """Resolve a MusicBrainz release-group UUID to a concrete release UUID."""
    rg_mbid = (rg_mbid or "").strip().lower()
    if not _MB_UUID_RE.match(rg_mbid):
        return ""
    try:
        api_url = f"https://musicbrainz.org/ws/2/release-group/{rg_mbid}?inc=releases&fmt=json"
        req = _ur.Request(api_url, headers={"User-Agent": "BeetsWebControl/1.0"})
        with provider_boundary.opened("musicbrainz", req, timeout=15) as resp:
            data = json.loads(resp.read())
        releases = data.get("releases", []) or []
    except Exception as ex:
        log.append(f"  WARN: release-group lookup failed for {rg_mbid}: {ex}")
        return ""
    if not releases:
        log.append(f"  WARN: release-group {rg_mbid} has no releases")
        return ""

    country_rank = {"US": 0, "XW": 1, "GB": 2, "CA": 3, "AU": 4}

    def _rank(rel):
        status_miss = 0 if rel.get("status") == "Official" else 1
        country = country_rank.get((rel.get("country") or "").upper(), 9)
        date = (rel.get("date") or "")[:4]
        year_miss = 0 if (not year or date == str(year)[:4]) else 2
        tracks = _mb_release_track_count(rel)
        if track_count:
            # tracks == 0 is an unknown count: below any valid edition, whatever its status.
            track_unknown = 0 if tracks else 1
            track_miss = 0 if tracks == track_count else 1
            track_delta = abs(tracks - track_count) if tracks else 0
            return (track_unknown, status_miss, track_miss, track_delta, country, year_miss, date or "9999")
        return (status_miss, country, year_miss, date or "9999")

    chosen = sorted(releases, key=_rank)[0]
    rel_id = (chosen.get("id") or "").lower()
    if rel_id:
        log.append(f"  Resolved release-group {rg_mbid} → release {rel_id}"
                   f" ({chosen.get('title','?')} {chosen.get('date','')})")
    return rel_id


def _mb_release_group_candidates(rg_mbid: str, log: Optional[list] = None) -> List[Dict[str, Any]]:
    """List candidate releases under a MusicBrainz release-group, for manual selection."""
    rg_mbid = (rg_mbid or "").strip().lower()
    if not _MB_UUID_RE.match(rg_mbid):
        return []
    try:
        api_url = f"https://musicbrainz.org/ws/2/release-group/{rg_mbid}?inc=releases+media&fmt=json"
        req = _ur.Request(api_url, headers={"User-Agent": "BeetsWebControl/1.0"})
        with provider_boundary.opened("musicbrainz", req, timeout=15) as resp:
            data = json.loads(resp.read())
        releases = data.get("releases", []) or []
    except Exception as ex:
        if log is not None:
            log.append(f"  WARN: release-group lookup failed for {rg_mbid}: {ex}")
        return []

    out: List[Dict[str, Any]] = []
    for rel in releases:
        tracks = _mb_release_track_count(rel)
        out.append({
            "mb_albumid": (rel.get("id") or "").lower(),
            "title": rel.get("title") or "",
            "date": rel.get("date") or "",
            "country": rel.get("country") or "",
            "status": rel.get("status") or "",
            "track_count": tracks,
        })
    out.sort(key=lambda r: (0 if r["status"] == "Official" else 1, r["date"] or "9999"))
    return out


def _resolve_mb_release_id(mb_input: str, log: list) -> str:
    """Extract a MusicBrainz release UUID from a URL or raw UUID.
    If the input is a release-group URL/UUID, auto-resolves to the first
    Official release in that group via the MB API."""
    UUID_RE = re.compile(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
    m = UUID_RE.search(mb_input)
    if not m:
        return ""
    mb_uuid = m.group(0).lower()

    if "release-group" not in mb_input.lower():
        # A bare UUID may be a hand-typed Release Group id (#590): only a UUID
        # MusicBrainz does not know as a Release is retried as a Release Group.
        try:
            if _fetch_mb_release_group_strict(mb_uuid):
                return mb_uuid
        except Exception:
            return mb_uuid  # outage: the caller's own release fetch fails closed
        log.append(f"  {mb_uuid} is not a MusicBrainz release; trying it as a release group")
    try:
        api_url = (f"https://musicbrainz.org/ws/2/release-group/{mb_uuid}"
                   f"?inc=releases&fmt=json")
        req = urllib.request.Request(api_url, headers={
            "User-Agent": "BeetsWebControl/1.0 (beets-web@localhost)"})
        with provider_boundary.opened("musicbrainz", req, timeout=15) as resp:
            data = json.loads(resp.read())
        releases = data.get("releases", [])
        official = [r for r in releases if r.get("status") == "Official"]
        chosen = (official or releases or [None])[0]
        if chosen:
            log.append(f"  Resolved release-group {mb_uuid} → release {chosen['id']}"
                       f" ({chosen.get('title','?')} {chosen.get('date','')})")
            return chosen["id"].lower()
        log.append(f"  WARN: release-group {mb_uuid} has no releases")
        return ""
    except Exception as ex:
        # A release-group UUID is not a release UUID: never hand it on as
        # one (canonical identity rule). The caller sees "unresolved".
        log.append(f"  WARN: release-group lookup failed ({ex}); release not resolved")
        return ""
