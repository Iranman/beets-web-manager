"""Soulseek (slskd) provider: search, queue and download collection (ARCH-001).
"""

from __future__ import annotations

import backend.provider_boundary as provider_boundary
import difflib, json, math, os, re, socket, time, uuid
import urllib.error
from backend.matching import strip_track_filename_id_suffix as _canonical_strip_track_filename_id_suffix
from backend.matching.recording import version_markers
from backend.title_normalize import split_ws_led, strip_bracket_credits
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from backend.app_runtime import _app_logger, _redact_security_text, AUDIO_EXT, DOWNLOADS_ROOT, SLSKD_URL, _MISSING_TRACK_FILE_MATCH_SCORE, _MISSING_TRACK_TITLE_FUZZY_SCORE, _s, _up, _ur
from backend.slskd import _proven_from_transfer, QueuedRemote as _SlskdQueuedRemote, build_album_candidates as _slskd_build_album_candidates, cleanup_failed_candidate_files as _slskd_cleanup_failed_candidate_files_impl, file_remote_name as _slskd_file_remote_name, file_size as _slskd_file_size, slskd_download_candidate_roots as _slskd_download_candidate_roots_impl, peer_download_dir as _slskd_peer_download_dir, safe_peer_username as _slskd_safe_peer_username, within_roots as _slskd_within_roots
import backend.app_runtime as _app_runtime

# ── ARCH-001 extracted code ──


def _slskd_api_key_from_file() -> str:
    key_path = Path(os.environ.get("SLSKD_API_KEY_FILE", "/config/slskd_api_key"))
    try:
        value = key_path.read_text(encoding="utf-8", errors="ignore").strip()
        return value.splitlines()[0].strip() if value else ""
    except Exception:
        return ""


SLSKD_API_KEY = os.environ.get("SLSKD_API_KEY", "").strip() or _slskd_api_key_from_file()

#: Fixed text for a slskd acquisition started without an API key (ACQ-1).
SLSKD_NOT_CONFIGURED = "slskd is not configured (SLSKD_API_KEY)"


class SlskdProviderError(RuntimeError):
    """slskd itself failed: not configured, unreachable, timed out, blocked,
    busy, an HTTP error or a response it could not read. A search that
    worked but found nothing is never this."""
    provider_error = True


def slskd_configured() -> bool:
    return bool(SLSKD_API_KEY)


# ── slskd + yt-dlp Album Download ─────────────────────────────────────────────

def _slskd_req(method: str, path: str, body=None) -> Any:
    """Thin wrapper for slskd REST API using the API key."""
    if not SLSKD_API_KEY:
        raise SlskdProviderError(SLSKD_NOT_CONFIGURED)
    url  = f"{SLSKD_URL}/api/v0/{path.lstrip('/')}"
    hdrs = {"X-API-Key": SLSKD_API_KEY, "Accept": "application/json"}
    data = None
    if body is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = _ur.Request(url, data=data, headers=hdrs, method=method)
    try:
        with provider_boundary.opened("slskd", req, timeout=20) as r:
            raw = r.read()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        # Never echo the provider body: it can carry tokens, paths or peer data.
        hint = {401: " (slskd rejected the API key; check SLSKD_API_KEY)",
                403: " (slskd rejected the API key; check SLSKD_API_KEY)",
                429: " (slskd is rate limiting requests)"}.get(e.code, "")
        raise SlskdProviderError(f"slskd {method} /{path} → HTTP {e.code}{hint}") from None
    except Exception as e:
        block = provider_boundary.outbound_block(e, "slskd")
        if block:
            # Fixed text naming the allowlist entry, wherever slskd errors show.
            raise SlskdProviderError(block["error"]) from None
        # ACQ-2: fixed text only -- this reaches the job log and final error.
        if isinstance(e, ValueError):
            reason = "returned an unexpected response"
        elif isinstance(e, (TimeoutError, socket.timeout)):
            reason = "timed out"
        else:
            reason = "is unreachable"
        raise SlskdProviderError(f"slskd {method} /{path} {reason}") from None


def _normalise_wanted_tracks(raw) -> List[Dict[str, Any]]:
    """Return a compact list of wanted MB tracks from UI/API payloads."""
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if isinstance(raw, dict):
        raw = raw.get("missing") or raw.get("tracks") or raw.get("wanted") or []
    if not isinstance(raw, list):
        return []

    tracks: List[Dict[str, Any]] = []
    seen: set = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            disc = int(item.get("disc") or item.get("medium") or 1)
        except Exception:
            disc = 1
        try:
            track = int(item.get("track") or item.get("position") or item.get("number") or 0)
        except Exception:
            track = 0
        title = _s(item.get("title") or item.get("name") or "").strip()
        mb_trackid = _s(item.get("mb_trackid") or item.get("recording_id") or "").strip().lower()
        if not track and not title and not mb_trackid:
            continue
        key = (disc, track, _slskd_title_norm(title), mb_trackid)
        if key in seen:
            continue
        seen.add(key)
        row = {
            "disc": max(disc, 1),
            "track": max(track, 0),
            "title": title,
            "mb_trackid": mb_trackid,
        }
        try:
            duration_ms = int(item.get("duration_ms") or 0)
        except (TypeError, ValueError):
            duration_ms = 0
        if duration_ms > 0:  # MusicBrainz length, for the SoundCloud length filter (ACQ-6)
            row["duration_ms"] = duration_ms
        if item.get("release_live") is True:  # stamped server-side from MB release-group data
            row["release_live"] = True
        tracks.append(row)
    tracks.sort(key=lambda t: (int(t.get("disc") or 1), int(t.get("track") or 0), t.get("title", "")))
    return tracks


# SEC-5 (ReDoS): the leading \s+ of r"\s+-\s+" is applied by split_ws_led.
_DASH_SEP_CORE_RE = re.compile(r"-\s+")
_FEAT_START_RE = re.compile(r"\b(?:feat|ft)\.?\s", re.IGNORECASE)
_WS_RUN_RE = re.compile(r"\s*")


def _strip_feat_tail(text: str) -> str:
    """Linear equivalent of re.sub(r"\\b(?:feat|ft)\\.?\\s+.*$", "", text, flags=re.I).

    CodeQL #1369: that regex is O(n^2) on a whitespace run followed by an
    embedded newline (\\s+ and .* both re-scan it). Here each candidate's
    whitespace run is scanned once; the tail then qualifies when it holds no
    newline other than a final one, exactly as ``.*$`` requires.
    """
    body_end = len(text) - 1 if text.endswith("\n") else len(text)
    last_newline = text.rfind("\n", 0, body_end)
    for m in _FEAT_START_RE.finditer(text):
        tail = _WS_RUN_RE.match(text, m.end()).end()
        if tail > last_newline:
            return text[:m.start()] + text[max(tail, body_end):]
    return text


def _slskd_title_norm(value: str) -> str:
    # SEC-5 (ReDoS): cap free text (1024 chars) before the regexes below.
    text = _strip_track_filename_id_suffix(_s(value)[:1024]).casefold().replace("&", " and ")
    text = _strip_feat_tail(text)
    text = strip_bracket_credits(text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _slskd_track_numbers_from_name(name: str) -> List[tuple]:
    stem = _strip_track_filename_id_suffix(Path(_s(name).replace("\\", "/")).stem)
    nums: List[tuple] = []

    def _add(disc: int, track: int) -> None:
        if track <= 0:
            return
        val = (max(disc, 0), track)
        if val not in nums:
            nums.append(val)

    m = re.match(r"^\s*(\d{1,2})[\s._-]+(\d{1,3})(?=$|[\s.-])", stem)
    if m:
        _add(int(m.group(1)), int(m.group(2)))
    m = re.match(r"^\s*(\d{1,3})", stem)
    if m:
        raw_num = m.group(1)
        rest = stem[m.end(1):]
        if len(raw_num) >= 2 or not rest.strip() or re.match(r"^\s*[-_.]", rest):
            _add(0, int(raw_num))
    # Scene-style filenames often embed the track number after artist/album:
    # "2 Chainz-Based On A T.R.U. Story (Deluxe)-02-Crack".
    for m in re.finditer(r"(?:^|[\s._-])(\d{1,3})\s*[-_.]\s*(?=\D)", stem):
        if m.start(1) == 0 or len(m.group(1)) < 2:
            continue
        _add(0, int(m.group(1)))
    return nums


def _slskd_title_guess_from_name(name: str) -> str:
    # Cap input length before any regex work below: `name` can come from
    # untrusted Soulseek/slskd search results (no filesystem length limit
    # applies yet), and filenames are never legitimately this long.
    stem = _strip_track_filename_id_suffix(Path(_s(name)[:400].replace("\\", "/")).stem)
    scene_matches = [
        m for m in re.finditer(r"(?:^|[\s._-])(\d{1,3})\s*[-_.]\s*(?=\D)", stem)
        if m.start(1) > 0 and len(m.group(1)) >= 2
    ]
    filtered_scene_matches = []
    for m in scene_matches:
        prefix = stem[:m.start(1)]
        suffix = stem[m.end(1):]
        numeric_artist_alias = (
            re.match(r"^\s*\d{1,3}\s*[-_.]\s*$", prefix)
            and re.match(r"^[_.][A-Za-z][A-Za-z0-9_.]*[-–—]", suffix)
        )
        if not numeric_artist_alias:
            filtered_scene_matches.append(m)
    scene_matches = filtered_scene_matches
    if scene_matches:
        title = stem[scene_matches[-1].end():].strip(" -_.")
        if title:
            return title
    # Strip leading track/disc numbers without eating artist names like
    # "01-2_chainz-intro": that should become "2_chainz-intro" first, then
    # the scene artist prefix is removed below.
    stem = re.sub(r"^\s*\d{1,2}[\s._-]+\d{2,3}(?=[\s.-])[\s._-]+", "", stem)
    stem = re.sub(r"^\s*\d{1,3}\s*[\s._-]+\s*", "", stem)
    parts = [p.strip() for p in split_ws_led(stem, _DASH_SEP_CORE_RE, need_ws=True) if p.strip()]
    if len(parts) >= 2:
        stem = parts[-1]
    else:
        compact = stem.strip()
        m = re.match(r"^([a-z0-9]+(?:[_\.][a-z0-9]+){1,5})-(.+)$", compact, flags=re.IGNORECASE)
        if m:
            stem = m.group(2).strip()
        else:
            m = re.match(r"^([a-z0-9]+(?:[\s_\.]+[a-z0-9]+){1,5})-(.+)$", compact, flags=re.IGNORECASE)
            if m:
                stem = m.group(2).strip()
    return _strip_track_filename_id_suffix(stem)


def _wanted_track_key(track: Dict[str, Any]) -> tuple:
    mbid = _s(track.get("mb_trackid", "")).strip().lower()
    if mbid:
        return ("mbid", mbid)
    disc = int(track.get("disc") or 1)
    num = int(track.get("track") or 0)
    if num:
        return ("pos", disc, num)
    title = _slskd_title_norm(track.get("title", ""))
    return ("title", title) if title else ("unknown", "")


class SoulseekTrackNotShared(RuntimeError):
    """The search worked, but no response holds a requested missing track.
    ``tracks`` are the requested titles; ``responses`` the responses checked."""

    def __init__(self, tracks: List[str], responses: int, detail: str) -> None:
        super().__init__(detail)
        self.tracks = [t for t in tracks if t]
        self.responses = int(responses or 0)


def _wanted_track_label(track: Dict[str, Any]) -> str:
    disc = int(track.get("disc") or 1)
    num = int(track.get("track") or 0)
    title = _s(track.get("title", "")).strip() or "Untitled"
    return f"{disc}.{num:02d} {title}" if num else title


def _slskd_file_wanted_match_score(remote_name: str,
                                   wanted_tracks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Score how strongly a remote Soulseek file matches the requested missing tracks."""
    wanted_tracks = _normalise_wanted_tracks(wanted_tracks)
    if not wanted_tracks:
        return {
            "ok": True,
            "score": 1.0,
            "reason": "no wanted-track filter",
            "track": {},
            "key": ("all", ""),
        }

    best: Dict[str, Any] = {
        "ok": False,
        "score": 0.0,
        "reason": "no wanted-track match",
        "track": {},
        "key": ("none", ""),
    }

    def _consider(score: float, reason: str, track: Dict[str, Any]) -> None:
        nonlocal best
        if score > float(best.get("score") or 0.0):
            best = {
                "ok": score >= _MISSING_TRACK_FILE_MATCH_SCORE,
                "score": round(score, 3),
                "reason": reason,
                "track": track,
                "key": _wanted_track_key(track),
            }

    file_raw_title = _slskd_title_guess_from_name(remote_name)
    file_title = _slskd_title_norm(file_raw_title)
    file_versions = version_markers(file_raw_title)
    # A different version (instrumental, live, a cappella, remix, clean, edit) is
    # a different recording: it never fills the wanted track's slot, and the
    # original never fills a version's slot. The normalized titles drop these
    # qualifiers, so they are compared separately here. On a live release
    # (``release_live``, set only from the MusicBrainz release group's secondary
    # type "Live") the track titles carry no "(live)", so only that marker is
    # ignored, as in matching_service._version_match_fn_for_release.
    def _same_version(track: Dict[str, Any]) -> bool:
        title = _s(track.get("title")).strip()
        if not title:
            return True
        ignore = frozenset({"live"}) if track.get("release_live") is True else frozenset()
        return version_markers(title) - ignore == file_versions - ignore

    if file_title:
        wanted_tracks = [t for t in wanted_tracks if _same_version(t)]

    def _title_score(want_title: str) -> tuple:
        want_title = _slskd_title_norm(want_title)
        if not file_title or not want_title:
            return 0.0, "no title check"
        if file_title == want_title:
            return 0.98, "exact title"
        ratio = difflib.SequenceMatcher(None, file_title, want_title).ratio()
        if ratio >= _MISSING_TRACK_TITLE_FUZZY_SCORE:
            return ratio, f"title similarity {ratio:.0%}"
        shorter, longer = sorted((file_title, want_title), key=len)
        if len(shorter) >= 5 and shorter in longer:
            coverage = len(shorter) / max(1, len(longer))
            return max(0.86, min(0.93, coverage)), "title containment"
        return ratio, f"title mismatch {ratio:.0%}"

    nums = _slskd_track_numbers_from_name(remote_name)
    for disc, track_num in nums:
        for track in wanted_tracks:
            want_disc = int(track.get("disc") or 1)
            want_num = int(track.get("track") or 0)
            if not want_num or track_num != want_num:
                continue
            want_title = _slskd_title_norm(track.get("title", ""))
            title_score, title_reason = _title_score(want_title)
            if file_title and want_title and title_score < 0.70:
                continue
            if disc and disc == want_disc:
                score = 1.0 if not file_title or not want_title else max(0.92, min(1.0, title_score + 0.04))
                _consider(score, f"exact disc/track {want_disc}.{want_num:02d}, {title_reason}", track)
            elif not disc:
                score = 0.90 if not file_title or not want_title else max(0.86, min(0.94, title_score))
                _consider(score, f"track number {want_num:02d}, {title_reason}", track)

    if file_title:
        for track in wanted_tracks:
            want_title = _slskd_title_norm(track.get("title", ""))
            if not want_title:
                continue
            score, reason = _title_score(want_title)
            if score >= _MISSING_TRACK_TITLE_FUZZY_SCORE:
                _consider(score, reason, track)

    best["ok"] = float(best.get("score") or 0.0) >= _MISSING_TRACK_FILE_MATCH_SCORE
    return best


def _wanted_tracks_remaining_after_satisfied(
    wanted_tracks: List[Dict[str, Any]],
    satisfied_tracks: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    wanted_tracks = _normalise_wanted_tracks(wanted_tracks)
    satisfied_keys = {_wanted_track_key(t) for t in _normalise_wanted_tracks(satisfied_tracks)}
    if not satisfied_keys:
        return wanted_tracks
    return [t for t in wanted_tracks if _wanted_track_key(t) not in satisfied_keys]


def _slskd_pause(seconds: float, cancel_event: Optional[Any] = None) -> None:
    """Sleep between slskd polls; a job cancel ends the wait at once (#280)."""
    if cancel_event is None:
        time.sleep(seconds)
    elif cancel_event.wait(seconds):
        raise RuntimeError("cancelled")


def _slskd_bounded_walk(root: Path, budget: float, cancel_event: Optional[Any] = None):
    """Yield the paths of files under ``root`` (symlinked folders are not
    followed), stopping once ``budget`` seconds have passed; a job cancel
    raises "cancelled". Checked on every entry (#263)."""
    stop_at = time.monotonic() + max(1.0, budget)
    for path in Path(root).rglob("*"):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("cancelled")
        if time.monotonic() >= stop_at:
            return
        if path.is_file():
            yield path


# ── Structured transfer state (WB-01 T1.2) ──
#
# What a caller (the acquisition batch job, the UI) may show about one slskd
# candidate: a summary dict passed to the ``on_state`` callback of
# _slskd_search_and_queue and _slskd_wait_downloads. Shape (all keys always
# present; times are epoch seconds):
#   {"provider": "slskd", "state": <TRANSFER_STATES>, "peer": str,
#    "updated_at": float, "reason": str|None, "next_retry_at": float|None,
#    "counts": {<state>: int}, "files": [slskd_transfer_state(...), ...]}

TRANSFER_STATES = ("searching", "queued_at_peer", "transferring", "stalled", "completed", "failed")
_SLSKD_FAILED_FLAGS = frozenset({"cancelled", "timedout", "errored", "rejected", "aborted", "failed"})
# Rank for picking one record when slskd holds several for a filename (an
# earlier attempt's cancelled record next to the live one): live wins.
_SLSKD_CLASS_RANK = {"completed": 4, "transferring": 3, "queued": 2, "unknown": 1, "failed": 0}


def _slskd_num(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _slskd_state_class(raw_state: Any) -> str:
    """slskd's flag string ("Completed, Succeeded", "Queued, Remotely",
    "InProgress", ...) as completed/failed/transferring/queued/unknown."""
    parts = {p.strip().lower() for p in _s(raw_state).split(",") if p.strip()}
    if "completed" in parts:
        return "failed" if parts & _SLSKD_FAILED_FLAGS else "completed"
    if parts & {"inprogress", "initializing"}:
        return "transferring"
    if parts & {"queued", "requested"}:
        return "queued"
    return "unknown"


def _slskd_transfer_complete(rec: Dict[str, Any]) -> bool:
    size = _slskd_num(rec.get("size"))
    transferred = _slskd_num(rec.get("bytesTransferred"))
    return (_slskd_state_class(rec.get("state")) == "completed"
            and (_slskd_num(rec.get("bytesRemaining")) == 0 or _slskd_num(rec.get("percentComplete")) >= 100
                 or (size > 0 and transferred >= size)))


def _slskd_user_transfer_ids(result: Any, username: str) -> Dict[str, set]:
    """``{remote filename: {transfer id, ...}}`` for ``username`` from a
    transfers listing. One filename can hold several records (another
    owner's, or an earlier failed attempt)."""
    users = result if isinstance(result, list) else [result] if isinstance(result, dict) else []
    ids: Dict[str, set] = {}
    for user_obj in users:
        if not isinstance(user_obj, dict):
            continue
        if _s(user_obj.get("username") or username).lower() != _s(username).lower():
            continue
        for d in user_obj.get("directories") or []:
            for f in (d.get("files") if isinstance(d, dict) else None) or []:
                if (isinstance(f, dict) and f.get("id") and f.get("filename")
                        and _s(f["id"]) not in ('.', '..')):
                    ids.setdefault(_s(f["filename"]), set()).add(_s(f["id"]))
    return ids


def _slskd_user_transfer_records(result: Any, username: str) -> Dict[str, Dict[str, Any]]:
    """``{remote filename: record}`` for ``username`` from a transfers
    listing (a dict or a list of users). Malformed entries are skipped; of
    several records for one filename the live one is kept."""
    users = result if isinstance(result, list) else [result] if isinstance(result, dict) else []
    out: Dict[str, Dict[str, Any]] = {}
    for user_obj in users:
        if not isinstance(user_obj, dict):
            continue
        if _s(user_obj.get("username") or username).lower() != _s(username).lower():
            continue
        for d in user_obj.get("directories") or []:
            for f in (d.get("files") if isinstance(d, dict) else None) or []:
                if not isinstance(f, dict) or not _s(f.get("filename")):
                    continue
                name = _s(f["filename"])
                cur = out.get(name)
                if cur is None or (_SLSKD_CLASS_RANK[_slskd_state_class(f.get("state"))]
                                   > _SLSKD_CLASS_RANK[_slskd_state_class(cur.get("state"))]):
                    out[name] = f
    return out


def slskd_transfer_state(remote: str, rec: Optional[Dict[str, Any]], *,
                         last_progress_at: Optional[float] = None,
                         progressed: bool = False, stalled: bool = False,
                         on_disk: bool = False) -> Dict[str, Any]:
    """One queued file's state. ``rec`` is slskd's transfer record (None when
    slskd lists none yet). ``progressed``: bytes moved since the previous
    poll -- speed and ETA are reported only then, when slskd's averageSpeed
    reflects a live transfer. ``stalled``: the caller saw no new bytes for
    its stall window; a transferring file is then "stalled"."""
    rec = rec if isinstance(rec, dict) else {}
    cls = _slskd_state_class(rec.get("state"))
    size = _slskd_num(rec.get("size")) or _slskd_num(getattr(remote, "size", 0)) or None
    transferred = _slskd_num(rec.get("bytesTransferred"))
    reason = None
    queue_position = None
    speed = eta = None
    if on_disk or (rec and _slskd_transfer_complete(rec)):
        state = "completed"
    elif cls == "failed":
        state = "failed"
        # Fixed vocabulary: slskd's state flags plus its exception text,
        # which is about the peer's file ("File not shared."), never ours.
        # Redacted: it is persisted into job state and shown in the UI.
        reason = (_redact_security_text(_s(rec.get("exception")).strip())[:200]
                  or _redact_security_text(_s(rec.get("state")).strip())[:80] or "failed")
    elif cls == "transferring" or transferred > 0:
        state = "stalled" if stalled else "transferring"
        avg = rec.get("averageSpeed")
        if (state == "transferring" and progressed and isinstance(avg, (int, float))
                and not isinstance(avg, bool) and math.isfinite(avg) and avg > 0):
            speed = float(avg)
            if size and size > transferred:
                eta = int(math.ceil((size - transferred) / speed))
    else:
        state = "queued_at_peer"
        place = rec.get("placeInQueue")
        if isinstance(place, int) and not isinstance(place, bool) and place >= 0:
            queue_position = place
    return {
        "file": Path(_s(remote).replace("\\", "/")).name,
        "state": state,
        "queue_position": queue_position,
        "bytes_transferred": transferred if not on_disk else (size or transferred),
        "size": size,
        "speed_bps": speed,
        "eta_seconds": eta,
        "last_progress_at": last_progress_at,
        "reason": reason,
    }


def _slskd_summary(files: List[Dict[str, Any]], *, peer: str, now: float, state: str = "",
                   reason: Optional[str] = None, next_retry_at: Optional[float] = None) -> Dict[str, Any]:
    counts = Counter(f["state"] for f in files)
    if not state:
        if files and counts["completed"] == len(files):
            state = "completed"
        elif files and counts["failed"] + counts["completed"] == len(files):
            state = "failed"
        elif counts["transferring"]:
            state = "transferring"
        elif counts["stalled"]:
            state = "stalled"
        else:
            state = "queued_at_peer"
    return {"provider": "slskd", "state": state, "peer": _s(peer), "updated_at": now,
            "reason": reason, "next_retry_at": next_retry_at,
            "counts": {s: counts.get(s, 0) for s in TRANSFER_STATES}, "files": files}


def _slskd_emit(on_state: Optional[Any], summary: Dict[str, Any]) -> None:
    """Hand a summary to the caller; a failing callback never breaks a transfer."""
    if on_state is None:
        return
    try:
        on_state(summary)
    except Exception as exc:
        _app_logger.debug("slskd on_state callback failed: %s", type(exc).__name__)


def _slskd_search_and_queue(artist: str, album: str, year: str,
                             log: list, track_count: int = 0,
                             wanted_tracks: Optional[List[Dict[str, Any]]] = None,
                             skip_candidates: Optional[set] = None,
                             busy_retries: int = 24,
                             cancel_event: Optional[Any] = None,
                             on_state: Optional[Any] = None):
    """
    Search slskd for artist/album, pick best response, queue downloads.
    Returns (username, [queued_remote_filenames], expected_local_dir).
    Raises RuntimeError on failure. ``on_state(summary)`` receives the
    "searching" summary (with ``next_retry_at`` while slskd is busy).
    """
    wanted_tracks = _normalise_wanted_tracks(wanted_tracks)
    skip_candidates = skip_candidates or set()
    search_text = f"{artist} {album}"
    search_id   = str(uuid.uuid4())
    log.append(f"  [slskd] Searching: {search_text!r}")

    # 1. Start search
    search_body = {
        "id": search_id,
        "searchText": search_text,
        "fileLimit": 500,
        # Do not let slskd's UI/search filters hide MP3 folders from the app.
        # The app validates track count and file type itself below.
        "filterResponses": False,
        "minimumResponseFileCount": 1,
    }
    _slskd_emit(on_state, _slskd_summary([], peer="", now=time.time(), state="searching"))
    for attempt in range(1, busy_retries + 1):
        try:
            _slskd_req("POST", "searches", search_body)
            break
        except RuntimeError as ex:
            msg = str(ex)
            # slskd answers 429 while another search runs ("Only one
            # concurrent operation"); _slskd_req never echoes that body, so
            # the status is the signal. A POST is never retried by the
            # boundary, so this bounded wait is the only retry.
            busy = "HTTP 429" in msg
            if not busy:
                raise
            if attempt >= busy_retries:
                raise SlskdProviderError(
                    f"slskd stayed busy and would not start a new search after "
                    f"{busy_retries} retry attempt(s). Wait for the current SLSKD operation to "
                    "finish, then retry."
                ) from ex
            if attempt == 1:
                log.append("  [slskd] Search is busy; waiting for the current SLSKD operation to finish...")
            elif attempt % 3 == 0:
                log.append(f"  [slskd] Still waiting for SLSKD search slot ({attempt}/{busy_retries})...")
            _slskd_emit(on_state, _slskd_summary([], peer="", now=time.time(), state="searching",
                                                 reason="slskd is busy with another search",
                                                 next_retry_at=time.time() + 10))
            # BA-16: the busy wait honours the job's cancel request.
            if cancel_event is None:
                time.sleep(10)
            elif cancel_event.wait(10):
                raise RuntimeError("cancelled")

    # 2. Poll until we have real response rows, not just a response count.
    #    slskd can expose responseCount before the response objects are
    #    available, then clear the response list when the search finalises.
    #    Cache rows from both includeResponses=true and /responses while the
    #    search is still alive.
    resp_count = 0
    _inline_responses: list = []

    def _normalise_search_responses(raw: Any) -> list:
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            for key in ("responses", "results", "items"):
                rows = raw.get(key)
                if isinstance(rows, list):
                    return rows
        return []

    def _cache_responses(raw: Any) -> None:
        nonlocal _inline_responses
        rows = _normalise_search_responses(raw)
        if rows:
            _inline_responses = rows

    missing_rows_logged = False
    poll_error: Optional[BaseException] = None
    for _ in range(45):
        _slskd_pause(1, cancel_event)
        try:
            st = _slskd_req("GET", f"searches/{search_id}?includeResponses=true")
            if not isinstance(st, dict):
                raise ValueError("slskd returned a malformed search status")
            resp_count = max(resp_count, int(st.get("responseCount") or 0))
            state = st.get("state", "").lower()
            _cache_responses(st)

            if resp_count and not _inline_responses:
                try:
                    _cache_responses(_slskd_req("GET", f"searches/{search_id}/responses") or [])
                except Exception:
                    pass
                if not _inline_responses and not missing_rows_logged:
                    log.append("  [slskd] Response count is available; waiting for response details...")
                    missing_rows_logged = True

            if _inline_responses and (state in ("completed", "stopped") or resp_count >= 5):
                break
        except Exception as exc:
            poll_error = exc
            break
    if poll_error is not None and not resp_count:
        # IA-06: an outage, timeout or 401 while polling is not "no results".
        # The job log and error can reach a route: fixed text; detail goes to
        # the server log only (security N2).
        _app_logger.warning("slskd search polling failed: %s", _redact_security_text(poll_error))
        log.append("  [slskd] Search polling failed: slskd is unavailable.")
        raise SlskdProviderError("slskd is unavailable; the search could not be completed.") from poll_error
    log.append(f"  [slskd] {resp_count} response(s) returned")
    if not resp_count:
        raise RuntimeError(f"No Soulseek results for '{search_text}'")

    # 3. Get responses — prefer dedicated endpoint, fall back to cached rows.
    responses = []
    fetch_error: Optional[BaseException] = None
    for _ in range(8):
        try:
            responses = _normalise_search_responses(
                _slskd_req("GET", f"searches/{search_id}/responses") or []
            )
            fetch_error = None
        except Exception as exc:
            responses = []
            fetch_error = exc
        if responses or _inline_responses:
            break
        _slskd_pause(1, cancel_event)
    if not responses and _inline_responses:
        log.append(f"  [slskd] Using {len(_inline_responses)} cached inline responses")
        responses = _inline_responses
    if not responses and fetch_error is not None:
        _app_logger.warning("slskd search responses failed: %s", _redact_security_text(fetch_error))
        raise SlskdProviderError("slskd is unavailable; search results could not be read.") from fetch_error
    if not responses:
        raise RuntimeError(
            f"Got {resp_count} matches but responses list is empty "
            "(search may have expired — try again)")

    # 4. Score every album-like directory in every response. Track-count
    # completeness dominates format: a complete 320 kbps MP3 album is valid.
    candidates, skipped = _slskd_build_album_candidates(
        responses, artist, album, year, track_count, AUDIO_EXT, skip_candidates
    )
    # #248: the username becomes a local path segment; refuse the peer
    # rather than let "/", ".." or "a/../srv" pick the directory.
    usable = [c for c in candidates if _slskd_safe_peer_username(c["username"])]
    if len(usable) != len(candidates):
        log.append(f"  [slskd] Refused {len(candidates) - len(usable)} candidate(s) with an unsafe peer username.")
        candidates = usable

    if not candidates:
        if skipped:
            log.append(f"  [slskd] Skipped {skipped} previously failed candidate(s)")
            raise RuntimeError("No remaining Soulseek candidates after previous failed attempts")
        raise RuntimeError("No audio files in Soulseek results")
    if skipped:
        log.append(f"  [slskd] Skipped {skipped} previously failed candidate(s)")

    for cand in candidates[:5]:
        slot = "free" if cand["resp"].get("hasFreeUploadSlot") else "locked"
        log.append(
            f"  [slskd] Candidate @{cand['username'] or '?'} — "
            f"{len(cand['files'])} file(s), {slot}, score {cand['score']}: {cand['dir']}"
        )

    best = candidates[0]
    best_score = best["score"]
    best_dir_remote = best["dir"]
    best_afiles = best["files"]
    best_resp = best["resp"]
    if best_score < 0:
        raise RuntimeError("No audio files in Soulseek results")
    if track_count and not wanted_tracks:
        min_files = max(1, min(track_count, int(track_count * 0.70)))
        if len(best_afiles) < min_files:
            counts = ", ".join(
                f"@{c['username'] or '?'}:{len(c['files'])}" for c in candidates[:5]
            )
            raise RuntimeError(
                f"Best Soulseek candidate only has {len(best_afiles)}/{track_count} "
                f"audio file(s); refusing incomplete album candidate"
                + (f" (top counts: {counts})" if counts else "")
            )

    username = best["username"]
    log.append(f"  [slskd] Best peer: @{username} — {len(best_afiles)} file(s) from '{best_dir_remote}' (score {best_score})")

    queue_afiles = best_afiles
    if wanted_tracks:
        wanted_desc = ", ".join(
            f"{int(t.get('disc') or 1)}.{int(t.get('track') or 0):02d}"
            for t in wanted_tracks if int(t.get("track") or 0)
        ) or f"{len(wanted_tracks)} track(s)"

        def _wanted_matches_for_candidate(cand: Dict[str, Any]) -> List[Dict[str, Any]]:
            chosen: Dict[tuple, Dict[str, Any]] = {}
            resp = cand["resp"]
            for f in cand["files"]:
                remote_name = _slskd_file_remote_name(f, resp)
                match = _slskd_file_wanted_match_score(remote_name, wanted_tracks)
                if not match.get("ok"):
                    continue
                key = match.get("key") or ("file", remote_name)
                current = chosen.get(key)
                if current and float(current["match"].get("score") or 0) >= float(match.get("score") or 0):
                    continue
                chosen[key] = {"file": f, "remote_name": remote_name, "match": match}
            selected = list(chosen.values())
            selected.sort(key=lambda row: (
                int((row["match"].get("track") or {}).get("disc") or 1),
                int((row["match"].get("track") or {}).get("track") or 0),
                -float(row["match"].get("score") or 0),
                Path(row["remote_name"]).name.lower(),
            ))
            return selected

        wanted_ranked: List[tuple] = []
        for cand in candidates:
            matches = _wanted_matches_for_candidate(cand)
            avg_score = (
                sum(float(m["match"].get("score") or 0) for m in matches) / len(matches)
                if matches else 0.0
            )
            has_free_slot = 1 if (cand.get("resp") or {}).get("hasFreeUploadSlot") else 0
            wanted_ranked.append((len(matches), has_free_slot, avg_score, cand["score"], cand, matches))
        wanted_ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)

        best_wanted_count, _free_slot, best_wanted_avg, _cand_score, wanted_cand, wanted_matches = wanted_ranked[0]
        if best_wanted_count < 1:
            found = ", ".join(Path(m["remote_name"]).name for m in wanted_matches[:8])
            top_counts = ", ".join(
                f"@{row[4]['username'] or '?'}:{row[0]} match(es)"
                for row in wanted_ranked[:5]
            )
            raise SoulseekTrackNotShared(
                [_s(t.get("title", "")).strip() for t in wanted_tracks], resp_count,
                f"Best Soulseek candidate only matched {best_wanted_count}/{len(wanted_tracks)} "
                f"requested missing track(s) ({wanted_desc})"
                + (f": {found}" if found else "")
                + (f" (top wanted matches: {top_counts})" if top_counts else "")
            )

        matched_tracks = [m["match"].get("track") or {} for m in wanted_matches]
        remaining_tracks = _wanted_tracks_remaining_after_satisfied(wanted_tracks, matched_tracks)

        if wanted_cand is not best:
            best = wanted_cand
            best_score = best["score"]
            best_dir_remote = best["dir"]
            best_afiles = best["files"]
            best_resp = best["resp"]
            username = best["username"]
            log.append(
                f"  [slskd] Switched to @{username or '?'} for missing-track score: "
                f"{best_wanted_count}/{len(wanted_tracks)} requested track(s), "
                f"avg match {best_wanted_avg:.2f}"
            )

        queue_afiles = [m["file"] for m in wanted_matches]
        matched_desc = ", ".join(_wanted_track_label(t) for t in matched_tracks[:8])
        log.append(
            f"  [slskd] Filtering candidate to {len(queue_afiles)}/"
            f"{len(wanted_tracks)} requested missing track(s)"
            + (f": {matched_desc}" if matched_desc else f": {wanted_desc}")
        )
        if remaining_tracks:
            remaining_desc = ", ".join(_wanted_track_label(t) for t in remaining_tracks[:8])
            log.append(
                "  [slskd] Candidate is partial; unresolved requested track(s) "
                f"will remain eligible for fallback: {remaining_desc}"
            )
        for row in wanted_matches[:5]:
            mt = row["match"].get("track") or {}
            log.append(
                f"    [slskd] {int(mt.get('disc') or 1)}.{int(mt.get('track') or 0):02d} "
                f"{mt.get('title','') or Path(row['remote_name']).name} "
                f"({float(row['match'].get('score') or 0):.2f}, {row['match'].get('reason','')})"
            )

    # 5. Queue downloads — API expects an array of QueueDownloadRequest objects
    # #277: each entry carries its queued size and queue time so a failed
    # candidate's cleanup can prove a file in slskd's shared layout is its own.
    queued = []
    queued_at = time.time()
    # Duplicate guard: a file slskd already holds from this peer (queued,
    # transferring or completed -- a retry, or a second job for the same
    # album) is followed, not queued again. A failed record is re-queued.
    user_path = f"transfers/downloads/{_up.quote(username, safe='')}"
    try:
        existing = _slskd_user_transfer_records(_slskd_req("GET", user_path), username)
    except Exception:  # 404: nothing from this peer yet; an outage shows at the POST
        existing = {}
    reused = 0
    for f in queue_afiles:
        remote_name = _slskd_file_remote_name(f, best_resp)
        held = existing.get(_s(remote_name))
        if held is not None and _slskd_state_class(held.get("state")) != "failed":
            # Not ours: another job or the user queued it. No queue time means
            # cleanup can never prove the file ours, and ``reused`` keeps the
            # failed-candidate cancel off the other owner's transfer.
            held_remote = _SlskdQueuedRemote(remote_name, _slskd_file_size(f), 0.0)
            held_remote.reused = True
            queued.append(held_remote)
            reused += 1
            continue
        try:
            resp = _slskd_req("POST", user_path, [{"filename": remote_name, "size": _slskd_file_size(f)}])
            outcome, detail = _slskd_enqueue_outcome(resp, remote_name)
            if outcome == "failed":
                # slskd answers 201 with per-file failures: never wait on one.
                log.append(f"  [slskd] WARN: slskd did not queue {remote_name or '?'}: {detail}")
                continue
            remote = _SlskdQueuedRemote(remote_name, _slskd_file_size(f), queued_at)
            if outcome == "enqueued":
                remote.transfer_ids = (detail,)  # exact proof from slskd itself
            queued.append(remote)
        except Exception as ex:
            log.append(f"  [slskd] WARN: queue failed for {remote_name or '?'}: {ex}")
    if not queued:
        raise RuntimeError("Failed to queue any downloads from slskd")
    unowned = sum(1 for q in queued if not q.reused and not q.transfer_ids)
    if unowned:
        # Only slskd's own enqueue answer proves ownership (#889 review round 3):
        # a same-named transfer that merely appears in the listing may be
        # another caller's, so these are never cancelled or cleaned up.
        log.append(f"  [slskd] {unowned} queued file(s) have no transfer id in slskd's answer; "
                   "they will not be cancelled or cleaned up if this candidate fails.")
    if reused:
        log.append(f"  [slskd] {reused} file(s) already in slskd's transfer list; not queued again")
    log.append(f"  [slskd] Queued {len(queued)} file(s)")

    # The peer-folder guess (#248: normalised). slskd's default layout is
    # DOWNLOADS_ROOT / <remote folder name>; the finder searches both.
    expected_dir = str(_slskd_peer_download_dir(DOWNLOADS_ROOT, username, best_dir_remote))
    return username, queued, expected_dir, best_dir_remote


_SLSKD_LOCAL_FILE_KEYS = ("localfilename", "localpath", "filepath", "downloadpath")


def _slskd_note_local_paths(result: Any, username: str, remote_files: list) -> None:
    """Record on each owned queued file the local path slskd reported for its
    transfer id, if slskd reports one. Failed-candidate cleanup deletes only
    that exact path; a transfer with no reported path is never cleaned up."""
    owned = {tid: r for r in remote_files or [] if not getattr(r, "reused", False)
             for tid in (getattr(r, "transfer_ids", ()) or ())}
    if not owned:
        return
    users = result if isinstance(result, list) else [result] if isinstance(result, dict) else []
    for user_obj in users:
        if not isinstance(user_obj, dict) or _s(user_obj.get("username") or username).lower() != _s(username).lower():
            continue
        for d in user_obj.get("directories") or []:
            for f in (d.get("files") if isinstance(d, dict) else None) or []:
                remote = owned.get(_s((f or {}).get("id"))) if isinstance(f, dict) else None
                if remote is None or _s(f.get("filename")) != _s(remote):
                    continue
                path = next((_s(_ci_get(f, k)).strip() for k in _SLSKD_LOCAL_FILE_KEYS if _s(_ci_get(f, k)).strip()), "")
                if path:
                    remote.local_path = path


def _ci_get(obj: Any, key: str) -> Any:
    """``obj[key]`` with the key matched case-insensitively (slskd's JSON is
    camelCase; older builds and proxies differ)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _s(k).lower() == key:
                return v
    return None


def _slskd_enqueue_outcome(resp: Any, remote_name: str) -> Tuple[str, str]:
    """Read slskd's enqueue answer for one file (``POST transfers/downloads/
    {username}`` returns 201 ``{enqueued: [transfer], failed: [(filename,
    message)]}``). Returns ``("enqueued", transfer id)``, ``("failed",
    redacted reason)`` or ``("unknown", "")`` when the body says neither
    (older slskd, an empty body): the file is then never treated as ours."""
    name = _s(remote_name).lower()
    enqueued = _ci_get(resp, "enqueued")
    failed = _ci_get(resp, "failed")
    for rec in failed if isinstance(failed, list) else []:
        fname = _ci_get(rec, "filename") or _ci_get(rec, "item1") if isinstance(rec, dict) else rec
        if _s(fname).lower() == name:
            msg = (_ci_get(rec, "message") or _ci_get(rec, "item2")) if isinstance(rec, dict) else ""
            return "failed", _redact_security_text(_s(msg).strip())[:200] or "rejected by slskd"
    if isinstance(enqueued, list):
        for rec in enqueued:
            if _s(_ci_get(rec, "filename")).lower() == name and _s(_ci_get(rec, "id")) not in ("", ".", ".."):
                return "enqueued", _s(_ci_get(rec, "id"))
        if enqueued or isinstance(failed, list):
            # A real answer that does not list this file as enqueued.
            return "failed", "not in slskd's enqueued list"
    return "unknown", ""


def _slskd_download_candidate_roots(username: str, remote_files: list) -> List[Path]:
    """Return likely local roots for queued SLSKD remote files."""
    return _slskd_download_candidate_roots_impl(
        DOWNLOADS_ROOT, username, remote_files, _app_runtime.DOWNLOADS_ALLOWED_ROOTS
    )


def _slskd_cancel_queued_downloads(username: str, remote_files: list, log: list) -> None:
    """Best-effort cancellation for a failed candidate before retrying another peer."""
    # quote() leaves dot segments intact; '.'/'..' would re-route the request.
    if not username or username in ('.', '..') or not remote_files:
        return
    user_path = f"transfers/downloads/{_up.quote(username, safe='')}"
    # slskd cancels by transfer id, not filename: look the ids up first.
    try:
        result = _slskd_req("GET", user_path)
    except Exception as ex:
        if "HTTP 404" not in str(ex):  # 404: slskd holds no transfers from this user
            log.append(f"  [slskd] WARN: could not list transfers to cancel: {ex}; continuing cleanup.")
        return
    # One filename can hold several records (another owner's, or an earlier
    # failed attempt): only the ids this candidate proved it queued are its own.
    ids = _slskd_user_transfer_ids(result, username)
    _slskd_note_local_paths(result, username, remote_files)  # before the records are removed
    cancelled = 0
    failed = 0
    for remote in remote_files:
        if getattr(remote, "reused", False):
            continue  # followed, not queued by this candidate: never cancel it
        owned = set(getattr(remote, "transfer_ids", ()) or ())
        # slskd no longer holding it means nothing to cancel.
        for transfer_id in sorted(ids.get(_s(remote), set()) & owned):
            try:
                _slskd_req("DELETE", f"{user_path}/{_up.quote(transfer_id, safe='')}?remove=true")
                cancelled += 1
            except Exception:
                failed += 1
    if cancelled:
        log.append(f"  [slskd] Cancelled {cancelled} queued transfer(s) from failed candidate.")
    if failed:
        log.append(f"  [slskd] WARN: could not cancel {failed} queued transfer(s); continuing cleanup.")


def _slskd_cleanup_failed_candidate_files(username: str, remote_files: list, log: list) -> None:
    """Remove only queued audio files from a failed SLSKD candidate under downloads."""
    _slskd_cleanup_failed_candidate_files_impl(
        DOWNLOADS_ROOT, username, remote_files, AUDIO_EXT, log, _app_runtime.DOWNLOADS_ALLOWED_ROOTS
    )


def _find_slskd_downloaded_files(username: str, remote_files: list,
                                 expected_dir: str, log: list,
                                 artist: str = "", album: str = "",
                                 track_count: int = 0,
                                 transfer_hints: Optional[List[Any]] = None,
                                 wanted_tracks: Optional[List[Dict[str, Any]]] = None,
                                 cancel_event: Optional[Any] = None) -> tuple:
    """Find downloaded SLSKD files by exact queued filenames.

    Never falls back to arbitrary recent files because that can import an
    unrelated failed_imports folder when slskd uses an unexpected layout.
    Returns (album_dir, audio_files).
    """
    audio_exts = {
        '.mp3', '.flac', '.m4a', '.ogg', '.opus', '.wav', '.ape', '.wv',
        '.aac', '.alac', '.aif', '.aiff',
    }
    expected = Path(expected_dir)

    queued_names = {
        Path(str(p).replace("\\", "/")).name.lower()
        for p in remote_files if str(p).strip()
    }
    queued_remote_lowers = {
        str(p).replace("\\", "/").lower()
        for p in remote_files if str(p).strip()
    }
    if not queued_names:
        return str(expected), []
    wanted_filter = _normalise_wanted_tracks(wanted_tracks)
    # Queued remotes per basename. A folder can already hold another source's
    # file under the same name (a seeding torrent, an earlier failed candidate),
    # so a name alone is not proof that a file is this candidate's download.
    queued_by_name: Dict[str, List[Any]] = defaultdict(list)
    for p in remote_files:
        if str(p).strip():
            queued_by_name[Path(str(p).replace("\\", "/")).name.lower()].append(p)

    def _queued_remote_for(f: Path) -> Any:
        """The queued remote ``f`` is this candidate's download of, or None.

        slskd's default ``Destination.Exists = rename`` stores a colliding
        download as ``<stem>_<ticks><ext>``, so that form names it too. With
        a queue time, the file must have the queued size and be written after
        it (``_proven_from_transfer``); a reused transfer (no queue time) or
        an unknown size keeps the name/size rule."""
        if f.suffix.lower() not in audio_exts or not f.is_file():
            return None
        name = f.name.lower()
        remotes = queued_by_name.get(name)
        if not remotes:
            m = re.fullmatch(r"(.+)_\d+(\.[^.]+)", name)
            remotes = queued_by_name.get(m.group(1) + m.group(2)) if m else None
        for remote in remotes or ():
            size = int(_slskd_num(getattr(remote, "size", 0)) or 0)
            if size > 0 and float(getattr(remote, "queued_at", 0) or 0) > 0:
                if _proven_from_transfer(f, remote):
                    return remote
                continue
            try:
                if size <= 0 or f.stat().st_size == size:
                    return remote
            except OSError:
                continue
        return None

    def _queued_files(candidates) -> List[Path]:
        """This candidate's files among ``candidates``: the newest per queued
        remote, so an older same-named copy never wins over the download."""
        best: Dict[int, tuple] = {}
        for f in candidates:
            remote = _queued_remote_for(f)
            if remote is None:
                continue
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if id(remote) not in best or mtime > best[id(remote)][0]:
                best[id(remote)] = (mtime, f)
        return [f for _m, f in best.values()]

    def _root_add(roots: List[Path], raw) -> None:
        if not raw:
            return
        try:
            p = Path(str(raw))
        except Exception:
            return
        if p not in roots:
            roots.append(p)

    def _dirs_from_transfer_result(result: Any) -> list:
        dirs: list = []
        if isinstance(result, list):
            for user_obj in result:
                if (user_obj.get("username") or "").lower() == username.lower():
                    dirs = user_obj.get("directories", [])
                    break
        elif isinstance(result, dict):
            dirs = result.get("directories", [])
        return dirs

    local_file_keys = (
            "localFilename", "localFileName", "localPath", "filePath",
            "downloadPath", "destination", "path",
    )
    local_dir_keys = (
            "localDirectory", "localDir", "downloadDirectory",
            "destinationDirectory", "path",
    )

    def _paths_from_transfer_dirs(dirs: list) -> List[Path]:
        hints: List[Path] = []
        for d in dirs:
            dvals = [_s(d.get(k, "")).strip() for k in local_dir_keys]
            for f in d.get("files", []) or []:
                fname = _s(f.get("filename", "")).replace("\\", "/")
                if Path(fname).name.lower() not in queued_names and fname.lower() not in queued_remote_lowers:
                    continue
                for key in local_file_keys:
                    raw = _s(f.get(key, "")).strip()
                    if raw:
                        hints.append(Path(raw))
                base = Path(fname).name
                for raw_dir in dvals:
                    if raw_dir:
                        hints.append(Path(raw_dir) / base)
        return hints

    def _transfer_hint_paths() -> List[Path]:
        hints: List[Path] = []
        for snapshot in transfer_hints or []:
            hints.extend(_paths_from_transfer_dirs(_dirs_from_transfer_result(snapshot)))
        try:
            result = _slskd_req(
                "GET", f"transfers/downloads/{_up.quote(username, safe='')}")
            hints.extend(_paths_from_transfer_dirs(_dirs_from_transfer_result(result)))
        except Exception as ex:
            log.append(f"  [slskd] WARN: transfer-path lookup failed: {ex}")
        return hints

    def _scan_exact(roots: List[Path], deadline: float) -> tuple:
        for root in roots:
            try:
                if root.is_file() and _queued_remote_for(root) is not None:
                    return str(root.parent), [root]
                if root.is_dir():
                    # #263: one pass over a large torrent tree must not
                    # outlive the wait's deadline or ignore a cancel.
                    matches = _queued_files(
                        _slskd_bounded_walk(root, max(5.0, deadline - time.time()), cancel_event))
                else:
                    continue
            except RuntimeError:
                raise  # "cancelled"
            except Exception as ex:
                log.append(f"  [slskd] WARN: queued-file search failed under {root}: {ex}")
                continue
            if not matches:
                continue
            by_parent = Counter(str(f.parent) for f in matches)
            best_parent, count = by_parent.most_common(1)[0]
            files = sorted([f for f in matches if str(f.parent) == best_parent], key=lambda p: p.name.lower())
            filtered = _wanted_filtered_files(best_parent, files, "queued-file match")
            if not filtered:
                continue
            log.append(f"  [slskd] Located {len(filtered)}/{len(queued_names)} queued file(s) at {best_parent}")
            return best_parent, filtered
        return "", []

    def _safe_dir_name(value: str) -> str:
        return re.sub(r'[\\/:*?"<>|]', '_', str(value or "")).strip()

    def _min_expected_files() -> int:
        base = track_count or len(queued_names)
        return max(1, min(base, int(base * 0.70)))

    def _wanted_filtered_files(folder: Any, files: List[Path], context: str) -> List[Path]:
        if not wanted_filter:
            return files
        selected: Dict[tuple, Dict[str, Any]] = {}
        rejected: List[str] = []
        for fpath in files:
            # Score the queued name: slskd's rename suffix is not part of the title.
            remote = _queued_remote_for(fpath)
            scored = Path(str(remote).replace("\\", "/")).name if remote is not None else fpath.name
            match = _slskd_file_wanted_match_score(scored, wanted_filter)
            if not match.get("ok"):
                rejected.append(fpath.name)
                continue
            key = match.get("key") or ("file", str(fpath).lower())
            current = selected.get(key)
            if current and float(current["match"].get("score") or 0) >= float(match.get("score") or 0):
                rejected.append(fpath.name)
                continue
            selected[key] = {"file": fpath, "match": match}
        min_wanted = max(1, min(len(wanted_filter), int(math.ceil(len(wanted_filter) * 0.70))))
        if len(selected) < min_wanted:
            sample = ", ".join(rejected[:3])
            log.append(
                f"  [slskd] Ignored {context} at {folder}: "
                f"{len(selected)}/{len(wanted_filter)} file(s) matched requested missing track(s)"
                + (f" ({sample})" if sample else "")
            )
            return []
        filtered = [
            row["file"]
            for row in sorted(
                selected.values(),
                key=lambda row: (
                    int((row["match"].get("track") or {}).get("disc") or 1),
                    int((row["match"].get("track") or {}).get("track") or 0),
                    row["file"].name.lower(),
                ),
            )
        ]
        if len(filtered) != len(files):
            log.append(
                f"  [slskd] Filtered located files to {len(filtered)} requested missing track(s)."
            )
        return filtered

    def _folder_audio_files(folder: Path) -> List[Path]:
        try:
            return sorted(
                [f for f in folder.rglob("*")
                 if f.is_file() and f.suffix.lower() in audio_exts],
                key=lambda p: p.name.lower(),
            )
        except Exception:
            return []

    def _scan_direct_album_dirs() -> tuple:
        guesses: List[Path] = []
        artist_album = f"{artist} - {album}".strip(" -")
        for name in (
            artist_album,
            f"{_safe_dir_name(artist)} - {_safe_dir_name(album)}".strip(" -"),
            album,
            _safe_dir_name(album),
        ):
            if name and _slskd_within_roots(DOWNLOADS_ROOT / name, _app_runtime.DOWNLOADS_ALLOWED_ROOTS):
                _root_add(guesses, DOWNLOADS_ROOT / name)
        for folder in guesses:
            if not folder.is_dir():
                continue
            # Only the files this candidate queued (name and size). A folder
            # named like the album can already hold another source's files (a
            # seeding torrent, an earlier download); matching those by track
            # number or title validated a stale file instead of the new one.
            queued_matches = _queued_files(_folder_audio_files(folder))
            if len(queued_matches) < _min_expected_files():
                continue
            filtered = _wanted_filtered_files(folder, queued_matches, "direct album folder")
            if not filtered:
                continue
            log.append(
                f"  [slskd] Located direct album folder: "
                f"{len(filtered)}/{len(queued_names)} queued file(s) at {folder}"
            )
            return str(folder), filtered
        return "", []

    # Security F1: only the configured download roots, never their parent,
    # "/" or fixed paths; an unsafe DOWNLOADS_ROOT drops out (fail closed).
    # #248: the peer-derived roots must resolve under DOWNLOADS_ALLOWED_ROOTS.
    download_roots = _app_runtime.DOWNLOADS_ALLOWED_ROOTS
    static_roots = (*download_roots, *_app_runtime.TORRENT_SOURCE_ROOTS)
    roots: List[Path] = []
    peer = _slskd_safe_peer_username(username)
    for raw in (expected, DOWNLOADS_ROOT / peer if peer else None):
        if raw and _slskd_within_roots(raw, download_roots):
            _root_add(roots, raw)
    for raw in static_roots:
        _root_add(roots, raw)

    folder, files = _scan_direct_album_dirs()
    if files:
        return folder, files

    # slskd can mark transfers completed before its final move is visible in
    # the shared volume. Poll briefly for exact queued filenames before falling
    # back to a guarded album-folder search.
    deadline = time.time() + 90
    logged_wait = False
    static_hint_logged = False
    while time.time() < deadline:
        # #251: the wait honours the job's cancel request (as BA-16 does).
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("cancelled")
        hint_paths = _transfer_hint_paths()
        if hint_paths and not static_hint_logged:
            preview = ", ".join(str(p) for p in hint_paths[:3])
            extra = "..." if len(hint_paths) > 3 else ""
            log.append(f"  [slskd] Transfer path hint(s): {preview}{extra}")
            static_hint_logged = True
        hint_roots = roots[:]
        for hp in hint_paths:
            for candidate in (hp, hp.parent):
                if _slskd_within_roots(candidate, static_roots):
                    _root_add(hint_roots, candidate)
        folder, files = _scan_exact(hint_roots, deadline)
        if files:
            return folder, files
        if not logged_wait:
            log.append("  [slskd] Completed transfers not visible yet; waiting for final file move...")
            logged_wait = True
        if cancel_event is None:
            time.sleep(3)
        elif cancel_event.wait(3):
            raise RuntimeError("cancelled")

    # #251: bounded; the caller treats "no files" as a failed candidate.
    log.append("  [slskd] Gave up waiting for queued files to appear after 90s.")
    log.append(
        "  [slskd] Could not locate completed queued files. "
        f"Checked transfer hints, expected dir, {DOWNLOADS_ROOT} and the torrent source roots."
    )
    return str(expected), []


def _slskd_wait_downloads(username: str, remote_files: list, log: list,
                           timeout: int = 600, cancel_event: Optional[Any] = None,
                           on_state: Optional[Any] = None) -> tuple:
    """Poll slskd until all queued files are Completed. Returns
    ``(local dir, completed transfer snapshots)``.

    Raises when every pending file failed at the peer (rejected, errored,
    timed out, cancelled, aborted), after no progress for the stall window,
    or at ``timeout``. Before a stall or timeout is raised slskd is asked
    once more, so a transfer that completed after the last poll is used, not
    cancelled and deleted (late completion). A same-named file on disk
    counts as downloaded only at its queued size, so a partial file is never
    taken for a finished one. ``on_state(summary)`` receives the structured
    state (see TRANSFER_STATES) after every poll, and a final "failed" or
    "completed" summary."""
    started = time.time()
    deadline = started + timeout
    pending  = set(remote_files)
    completed_snapshots: List[Any] = []
    rejected_logged: set = set()
    disk_seen_logged: set = set()
    last_progress_at = started
    last_done = 0
    last_transfer_marker = 0
    poll_error_count = 0
    stall_timeout = min(240, max(90, int(timeout * 0.30)))
    # Minimum new bytes required to reset the stall timer. Prevents tiny
    # SLSKD API jitter (handshake overhead, <64KB) from indefinitely deferring
    # stall detection when a peer has queued files but never actually transfers.
    _STALL_BYTE_THRESHOLD = 65536
    # Per queued file: last record, bytes seen, last real byte progress.
    per_file: Dict[Any, Dict[str, Any]] = {
        r: {"rec": None, "bytes": 0, "at": None, "progressed": False, "done": False}
        for r in remote_files}

    def _states(now: float) -> List[Dict[str, Any]]:
        # A file with no new bytes is stalled once it, or the whole candidate
        # (the window that fails it), has been quiet for the stall window.
        quiet_all = now - last_progress_at >= stall_timeout
        out = []
        for remote, info in per_file.items():
            quiet = now - (info["at"] or started) >= stall_timeout
            out.append(slskd_transfer_state(
                remote, info["rec"], last_progress_at=info["at"],
                progressed=info["progressed"], on_disk=info["done"],
                stalled=not info["progressed"] and (quiet or quiet_all)))
        return out

    def _already_on_disk() -> set:
        if not pending:
            return set()
        by_name: Dict[str, List[str]] = defaultdict(list)
        for remote in pending:
            by_name[Path(_s(remote).replace("\\", "/")).name.lower()].append(remote)
        if not by_name:
            return set()

        found: set = set()
        for root in _slskd_download_candidate_roots(username, remote_files):
            try:
                if root.is_file():
                    files = [root]
                elif root.is_dir():
                    files = [
                        f for f in _slskd_bounded_walk(root, max(5.0, deadline - time.time()), cancel_event)
                        if f.suffix.lower() in AUDIO_EXT
                    ]
                else:
                    continue
            except RuntimeError:
                raise  # "cancelled"
            except Exception:
                continue
            for f in files:
                matches = by_name.get(f.name.lower())
                if not matches:
                    continue
                for remote in matches:
                    if remote in pending and remote not in found:
                        # A partial file (slskd's incomplete folder under the
                        # downloads root, or an earlier broken attempt) has the
                        # name but not the queued size: not downloaded.
                        size = getattr(remote, "size", 0)
                        try:
                            if size > 0 and f.stat().st_size != size:
                                continue
                        except OSError:
                            continue
                        found.add(remote)
                        break
            if len(found) >= len(by_name):
                break
        return found

    def _poll() -> Dict[str, str]:
        """One transfers read; updates the bookkeeping, returns the pending
        files slskd reports as failed (name -> reason)."""
        nonlocal last_progress_at, last_done, last_transfer_marker
        result = _slskd_req(
            "GET", f"transfers/downloads/{_up.quote(username, safe='')}")
        records = _slskd_user_transfer_records(result, username)
        now = time.time()
        newly_done: set = set()
        rejected: Dict[str, str] = {}
        transfer_marker = 0
        for fname in pending:
            info = per_file[fname]
            rec = records.get(_s(fname))
            info["rec"] = rec
            info["progressed"] = False
            if rec is None:
                continue
            exception = _redact_security_text(_s(rec.get("exception", "")).strip())[:200]
            if (_slskd_state_class(rec.get("state")) == "failed"
                    or "file not shared" in exception.lower()):
                rejected[fname] = (exception or _redact_security_text(
                    _s(rec.get("stateDescription") or rec.get("state")).strip())[:200] or "Rejected")
                continue
            size = _slskd_num(rec.get("size"))
            transferred = _slskd_num(rec.get("bytesTransferred"))
            pct = _slskd_num(rec.get("percentComplete"))
            if transferred > 0:
                transfer_marker += transferred
            elif pct > 0 and size > 0:
                transfer_marker += int(size * min(pct, 100) / 100)
            if transferred > info["bytes"]:
                info.update(bytes=transferred, at=now, progressed=True)
            if _slskd_transfer_complete(rec):
                newly_done.add(fname)
        if newly_done:
            completed_snapshots.append(result)
        disk_done = _already_on_disk()
        if disk_done:
            newly_visible = disk_done - disk_seen_logged
            if newly_visible:
                disk_seen_logged.update(newly_visible)
                sample = ", ".join(
                    Path(_s(name).replace("\\", "/")).name
                    for name in sorted(newly_visible)[:3]
                )
                log.append(
                    f"  [slskd] Found {len(newly_visible)} already-present "
                    f"queued file(s) on disk"
                    + (f": {sample}" if sample else "")
                )
            newly_done |= disk_done
        for fname in newly_done:
            per_file[fname]["done"] = True
            rejected.pop(fname, None)
        pending.difference_update(newly_done)
        done = len(remote_files) - len(pending)
        log.append(f"  [slskd] {done}/{len(remote_files)} file(s) downloaded")
        if newly_done or done > last_done:
            last_progress_at = now
            last_done = done
            last_transfer_marker = transfer_marker
        elif transfer_marker >= last_transfer_marker + _STALL_BYTE_THRESHOLD:
            last_progress_at = now
            last_transfer_marker = transfer_marker
        _slskd_emit(on_state, _slskd_summary(_states(now), peer=username, now=now))
        return rejected

    def _late_completion() -> bool:
        """One more read before giving up, after a short grace so a file
        finishing just after the wait ran out is used, not cancelled and
        deleted (a re-read milliseconds after the last poll would see the
        same state). The grace honours a job cancel. True when nothing is
        pending."""
        _slskd_pause(max(10, min(30, stall_timeout / 6)), cancel_event)
        try:
            _poll()
        except Exception as exc:
            if str(exc) == "cancelled":
                raise
            return False
        if not pending:
            log.append("  [slskd] The remaining file(s) completed after the wait ran out; using them.")
        return not pending

    try:
        while time.time() < deadline and pending:
            # #251: the poll honours the job's cancel request (as BA-16 does).
            if cancel_event is None:
                time.sleep(10)
            elif cancel_event.wait(10):
                raise RuntimeError("cancelled")
            try:
                rejected = _poll()
                poll_error_count = 0
            except Exception as ex:
                if str(ex) == "cancelled":
                    raise
                msg = str(ex)
                poll_error_count += 1
                if (
                    poll_error_count >= 3
                    and "HTTP 404" in msg
                    and "transfers/downloads" in msg
                ):
                    raise RuntimeError(
                        f"SLSKD transfer state disappeared while polling @{username} "
                        f"after {poll_error_count} poll error(s). Trying another source."
                    ) from ex
                log.append(f"  [slskd] Poll error: {ex}")
                continue
            if rejected:
                new_rejected = [name for name in rejected if name not in rejected_logged]
                if new_rejected:
                    rejected_logged.update(new_rejected)
                    samples = "; ".join(
                        f"{Path(name).name}: {rejected[name]}" for name in new_rejected[:3]
                    )
                    log.append(
                        f"  [slskd] Rejected {len(new_rejected)} queued file(s): {samples}"
                    )
                if pending and all(name in rejected for name in pending):
                    reason = next(iter(rejected.values()), "Rejected")
                    raise RuntimeError(
                        f"SLSKD rejected {len(rejected)}/{len(remote_files)} queued file(s) "
                        f"from @{username}: {reason}. This peer's search result is not downloadable; retry to use another source."
                    )
            if pending and time.time() - last_progress_at >= stall_timeout:
                if _late_completion():
                    break
                stalled_for = int(time.time() - last_progress_at)
                samples = ", ".join(
                    Path(_s(name).replace("\\", "/")).name
                    for name in sorted(pending)[:5]
                )
                places = [per_file[n]["rec"].get("placeInQueue") for n in pending
                          if isinstance(per_file[n]["rec"], dict)
                          and _slskd_state_class(per_file[n]["rec"].get("state")) == "queued"]
                places = [p for p in places if isinstance(p, int) and not isinstance(p, bool) and p >= 0]
                queue_note = ""
                if places and len(places) == len(pending):
                    queue_note = f" (all waiting in the peer's upload queue, position {min(places)})"
                raise RuntimeError(
                    f"Download stalled for {stalled_for}s with {len(pending)}/"
                    f"{len(remote_files)} file(s) still pending from @{username}"
                    + (f": {samples}" if samples else "")
                    + queue_note
                    + ". Trying another source."
                )

        if pending and not _late_completion():
            done_pct = int(100 * (len(remote_files) - len(pending)) / max(len(remote_files), 1))
            log.append(f"  [slskd] WARNING: {len(pending)} file(s) still pending at timeout "
                       f"({done_pct}% complete)")
            raise RuntimeError(
                f"Download timeout: only {done_pct}% of files completed "
                f"({len(remote_files) - len(pending)}/{len(remote_files)})"
            )
    except RuntimeError as ex:
        now = time.time()
        reason = "cancelled" if str(ex) == "cancelled" else _s(ex)[:300]
        _slskd_emit(on_state, _slskd_summary(_states(now), peer=username, now=now,
                                             state="failed", reason=reason))
        raise

    _slskd_emit(on_state, _slskd_summary(_states(time.time()), peer=username, now=time.time(),
                                         state="completed"))
    # Re-compute local dir from first file
    first = _slskd_peer_download_dir(DOWNLOADS_ROOT, username, list(remote_files)[0]).parent
    return str(first), completed_snapshots


_DOWNLOAD_METHOD_ALIASES = {
    "yt": "ytdlp",
    "yt-dlp": "ytdlp",
    "youtube": "ytdlp",
    "youtube-music": "ytdlp",
    "sc": "soundcloud",
    "sound-cloud": "soundcloud",
    "sp": "spotiflac",
    "spotiflac": "spotiflac",
    "spotiflac-cli": "spotiflac",
}


# SpotiFLAC is opt-in (SLSKD_FALLBACK_METHODS / a requested fallback, and
# only when its CLI is installed); the default chain is yt-dlp sources only.
_SLSKD_FALLBACK_METHODS = os.environ.get("SLSKD_FALLBACK_METHODS", "ytdlp,soundcloud")


def _normalise_download_method(value: Any, default: str = "slskd") -> str:
    method = _s(value or default).strip().lower()
    method = _DOWNLOAD_METHOD_ALIASES.get(method, method)
    return method or default


def _download_method_list(value: str) -> List[str]:
    methods: List[str] = []
    for item in re.split(r"[\s,]+", _s(value)):
        method = _normalise_download_method(item, "")
        if method and method not in methods:
            methods.append(method)
    return methods


def _slskd_fallback_methods() -> List[str]:
    """The direct-source chain is operator configuration (SLSKD_FALLBACK_METHODS)
    only. A request may turn the fallback on, never add or reorder sources
    (SpotiFLAC stays opt-in, ACQ-12)."""
    methods: List[str] = []
    for method in _download_method_list(_SLSKD_FALLBACK_METHODS):
        method = _normalise_download_method(method, "")
        if method in {"spotiflac", "ytdlp", "soundcloud"} and method not in methods:
            methods.append(method)
    if methods and "ytdlp" not in methods:
        insert_at = methods.index("soundcloud") if "soundcloud" in methods else len(methods)
        methods.insert(insert_at, "ytdlp")
    return methods or ["ytdlp", "soundcloud"]


def _strip_track_filename_id_suffix(value: Any) -> str:
    try:
        return _canonical_strip_track_filename_id_suffix(value)
    except NameError:
        from backend.matching import strip_track_filename_id_suffix as _fallback_strip
        return _fallback_strip(value)
