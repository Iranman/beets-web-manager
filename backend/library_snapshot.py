"""Library snapshot: persistence, settings, schedule and change signals.

The Library page is served from a snapshot of the music folder (the tree
``library_service._build_library_payload`` builds). This module holds the
parts that need no Beets and no Flask:

* the snapshot file and the small state file, written atomically under
  ``<METADATA_CACHE_DIR>/library_snapshot/`` (regenerable, so it sits with the
  other caches that are not backed up);
* the settings, read from the environment on every use, so a Settings-page
  change applies without a restart;
* the daily schedule, the retry backoff and the deferral bound;
* the two outside-change signals: the top-level folder dates (hourly) and
  Lidarr's import history (every few minutes, through the provider boundary).

``library_service`` runs the updates as job_engine jobs.
"""

from __future__ import annotations

import datetime as _dt
import gzip
import json
import os
import time
import urllib.parse
import urllib.request as _ur
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from backend import provider_boundary
from backend.app_runtime import METADATA_CACHE_ROOT, _app_logger, _s
import backend.app_runtime as _runtime
from backend.json_state import atomic_write_bytes, atomic_write_json, load_json_object

SNAPSHOT_FORMAT = 1
SNAPSHOT_DIR = METADATA_CACHE_ROOT / "library_snapshot"
SNAPSHOT_FILE = SNAPSHOT_DIR / "snapshot.json.gz"
STATE_FILE = SNAPSHOT_DIR / "state.json"

DEFAULT_FULL_TIME = "04:00"
RETRY_BASE_SECONDS = 600.0      # an interrupted or failed full walk: 10, 20, 40, 80 min ...
RETRY_MAX_ATTEMPTS = 4          # ... then nothing until the next scheduled run or a manual rescan
TARGETED_MIN_GAP_SECONDS = 20.0  # bursts of changes (a batch job) are applied together
LIDARR_MAX_BACKOFF_SECONDS = 3600.0
LIDARR_SKEW_SECONDS = 120.0     # clock skew between hosts: re-read a little history

# Lidarr history events that change files on disk (Lidarr's EntityHistoryEventType).
_LIDARR_DISK_EVENTS = {"artistfolderimported", "trackfileimported", "trackfiledeleted", "trackfilerenamed",
                       "downloadimported", "trackfileretagged", "2", "3", "5", "6", "8", "9"}


# ── settings (live: Settings-page saves update os.environ) ─────────────────

def _number(raw: str, default: float) -> float:
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def auto_enabled() -> bool:
    """LIBRARY_SNAPSHOT_AUTO: the daily full walk, the hourly folder-date
    check and the Lidarr poll. Changes Web Manager makes are applied either way."""
    raw = os.environ.get("LIBRARY_SNAPSHOT_AUTO", "1").strip() or "1"
    return raw.lower() not in {"0", "false", "no", "off"}


def full_time() -> Tuple[int, int]:
    """LIBRARY_SNAPSHOT_FULL_TIME, HH:MM server-local; default 04:00."""
    raw = os.environ.get("LIBRARY_SNAPSHOT_FULL_TIME", "04:00").strip() or "04:00"
    try:
        hour, minute = (int(part) for part in raw.split(":", 1))
        if 0 <= hour < 24 and 0 <= minute < 60:
            return hour, minute
    except ValueError:
        pass
    _app_logger.warning("LIBRARY_SNAPSHOT_FULL_TIME must be HH:MM; using %s", DEFAULT_FULL_TIME)
    return 4, 0


def defer_max_seconds() -> float:
    """LIBRARY_SNAPSHOT_DEFER_MAX_HOURS (default 3): how long a due full walk
    waits for a running import, Clean All or Find Music build."""
    return _number(os.environ.get("LIBRARY_SNAPSHOT_DEFER_MAX_HOURS", "3").strip() or "3", 3.0) * 3600.0


def mtime_check_seconds() -> float:
    """LIBRARY_SNAPSHOT_FOLDER_CHECK_MINUTES (default 60, 0 = off)."""
    return _number(os.environ.get("LIBRARY_SNAPSHOT_FOLDER_CHECK_MINUTES", "60").strip() or "60", 60.0) * 60.0


def lidarr_poll_seconds() -> float:
    """LIBRARY_SNAPSHOT_LIDARR_POLL_MINUTES (default 5, 0 = off)."""
    return _number(os.environ.get("LIBRARY_SNAPSHOT_LIDARR_POLL_MINUTES", "5").strip() or "5", 5.0) * 60.0


def settings() -> Dict[str, Any]:
    hour, minute = full_time()
    return {"auto_enabled": auto_enabled(), "full_time": f"{hour:02d}:{minute:02d}",
            "defer_max_hours": round(defer_max_seconds() / 3600.0, 2),
            "folder_check_minutes": round(mtime_check_seconds() / 60.0, 2),
            "lidarr_poll_minutes": round(lidarr_poll_seconds() / 60.0, 2),
            "lidarr_configured": bool(_runtime.LIDARR_KEY)}


# ── schedule math ────────────────────────────────────────────────────────────

def next_daily(after: float, hour: int, minute: int) -> float:
    """The first server-local HH:MM strictly after ``after``."""
    base = _dt.datetime.fromtimestamp(after)
    slot = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot.timestamp() <= after:
        slot = (base + _dt.timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return slot.timestamp()


def retry_delay(attempts: int) -> Optional[float]:
    """Seconds before retry number ``attempts`` (1-based); None once exhausted."""
    if attempts < 1 or attempts > RETRY_MAX_ATTEMPTS:
        return None
    return RETRY_BASE_SECONDS * (2 ** (attempts - 1))


def targeted_gap(failures: int) -> float:
    """Seconds between targeted updates: 20 s, doubling after each failure, at most 10 min."""
    return min(TARGETED_MIN_GAP_SECONDS * (2 ** max(0, min(int(failures), 5))), 600.0)


# ── persistence ──────────────────────────────────────────────────────────────

def encode_listings(listings: Dict[str, Any]) -> Dict[str, Any]:
    return {k: (None if v is None else [list(v[0]), sorted(v[1])]) for k, v in listings.items()}


def decode_listings(raw: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if v is None:
                out[str(k)] = None
            elif isinstance(v, list) and len(v) == 2:
                out[str(k)] = (list(v[0] or []), set(v[1] or []))
    return out


def save_snapshot(record: Dict[str, Any]) -> int:
    """Write the snapshot file; returns its size in bytes."""
    body = dict(record, format=SNAPSHOT_FORMAT, music_root=str(_runtime.MUSIC_ROOT))
    data = gzip.compress(json.dumps(body, separators=(",", ":")).encode("utf-8"), compresslevel=1)
    atomic_write_bytes(SNAPSHOT_FILE, data, make_parent=True)
    return len(data)


def load_snapshot() -> Optional[Dict[str, Any]]:
    """The saved snapshot, or None when missing, unreadable, of another format
    or made for another music folder (a changed MUSIC_ROOT starts over)."""
    try:
        record = json.loads(gzip.decompress(SNAPSHOT_FILE.read_bytes()).decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, EOFError) as exc:
        _app_logger.warning("Library snapshot file unreadable (%s); it will be rebuilt", type(exc).__name__)
        return None
    if not isinstance(record, dict) or record.get("format") != SNAPSHOT_FORMAT \
            or record.get("music_root") != str(_runtime.MUSIC_ROOT) or not isinstance(record.get("payload"), dict):
        return None
    return record


def snapshot_file_size() -> int:
    try:
        return SNAPSHOT_FILE.stat().st_size
    except OSError:
        return 0


def load_state() -> Dict[str, Any]:
    return load_json_object(STATE_FILE)


def save_state(state: Dict[str, Any]) -> None:
    try:
        atomic_write_json(STATE_FILE, state, indent=1, sort_keys=True)
    except OSError as exc:  # the schedule still works in memory
        _app_logger.warning("Library snapshot state not saved: %s", type(exc).__name__)


# ── folders ─────────────────────────────────────────────────────────────────

def top_folder(path: Any, root: str) -> Optional[str]:
    """The top-level folder of ``path`` under ``root`` ("" for the root itself),
    or None when the path is outside it. A relative path is taken as relative
    to the root (how Beets stores paths)."""
    text = _s(path).replace("\\", "/").strip()
    if not text:
        return None
    base = _s(root).replace("\\", "/").rstrip("/")
    if text.rstrip("/") == base:
        return ""
    if text.startswith(base + "/"):
        text = text[len(base) + 1:]
    elif text.startswith("/") or os.path.isabs(text):
        return None
    first = text.lstrip("/").split("/", 1)[0]
    return first if first not in ("", ".", "..") else None


def top_level_mtimes(root: str) -> Optional[Dict[str, int]]:
    """{folder name: mtime_ns} of the folders directly under ``root`` (one
    directory read plus one stat per folder; nothing inside them is read).
    None when the root cannot be read."""
    out: Dict[str, int] = {}
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    if entry.is_dir():
                        out[entry.name] = os.stat(entry.path).st_mtime_ns  # not entry.stat(): Windows caches it
                except OSError:
                    continue
    except OSError:
        return None
    return out


def changed_top_folders(stored: Dict[str, int], current: Dict[str, int]) -> Set[str]:
    """Folders added, removed, or whose date moved."""
    return {name for name in set(stored) | set(current) if stored.get(name) != current.get(name)}


# ── Lidarr import history ───────────────────────────────────────────────────

def lidarr_configured() -> bool:
    return bool(_runtime.LIDARR_KEY)


def _lidarr_time(value: Any) -> Optional[float]:
    text = _s(value).strip()
    if not text:
        return None
    try:
        return _dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def lidarr_touched_folders(records: Any, known: Iterable[str]) -> Tuple[Set[str], Optional[float]]:
    """Top-level folder names Lidarr history ``records`` changed on disk, and
    the newest record time. Raises ValueError for a response that is not a
    list of records (bad data). The artist folder comes from the record's
    artist path (the last part of it); an imported file's path counts only
    where one of its parts is a folder the snapshot already knows."""
    if not isinstance(records, list):
        raise ValueError("Lidarr history is not a list")
    known_set = set(known)
    touched: Set[str] = set()
    newest: Optional[float] = None
    for rec in records:
        if not isinstance(rec, dict):
            continue
        when = _lidarr_time(rec.get("date"))
        if when is not None:
            newest = when if newest is None else max(newest, when)
        if _s(rec.get("eventType")).strip().lower() not in _LIDARR_DISK_EVENTS:
            continue
        artist = rec.get("artist") if isinstance(rec.get("artist"), dict) else {}
        artist_path = _s(artist.get("path")).replace("\\", "/").rstrip("/")
        name = artist_path.rsplit("/", 1)[-1] if artist_path else ""
        if name and name not in (".", ".."):
            touched.add(name)
            continue
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        for key in ("importedPath", "path", "droppedPath"):
            parts = _s(data.get(key)).replace("\\", "/").split("/")
            hit = next((p for p in parts if p in known_set), None)
            if hit:
                touched.add(hit)
                break
    return touched, newest


def fetch_lidarr_history(since: float, timeout: float = 15.0) -> Any:
    """GET /api/v1/history/since through the provider boundary (one attempt;
    the poll has its own backoff). Raises ProviderError when Lidarr is down,
    rate-limited or refuses, ValueError when the body is not JSON."""
    date = _dt.datetime.fromtimestamp(max(0.0, since), _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urllib.parse.urlencode({"date": date, "includeArtist": "true"})
    req = _ur.Request(f"{_runtime.LIDARR_URL.rstrip('/')}/api/v1/history/since?{query}",
                      headers={"X-Api-Key": _runtime.LIDARR_KEY, "Accept": "application/json"})
    with provider_boundary.opened("lidarr", req, timeout=timeout, max_attempts=1) as resp:
        return json.loads(resp.read())


def lidarr_backoff(previous: float, interval: float, retry_after: Optional[float] = None) -> float:
    """Next wait after a failed poll: double the last wait (at least the poll
    interval and any Retry-After), capped at an hour."""
    wait = max(interval, previous * 2 if previous else interval, float(retry_after or 0))
    return min(wait, LIDARR_MAX_BACKOFF_SECONDS)


def poll_lidarr(state: Dict[str, Any], known: Iterable[str], now: Optional[float] = None) -> Set[str]:
    """One poll; updates ``state['lidarr']`` (cursor, next poll, last error)
    in place and returns the touched top-level folder names."""
    now = time.time() if now is None else now
    lid = state.setdefault("lidarr", {})
    interval = lidarr_poll_seconds()
    since = float(lid.get("cursor") or (now - interval)) - LIDARR_SKEW_SECONDS
    lid["last_poll_at"] = now
    try:
        touched, newest = lidarr_touched_folders(fetch_lidarr_history(since), known)
    except (ValueError, TypeError) as exc:  # not JSON, or not a list of records
        wait = lidarr_backoff(float(lid.get("backoff_seconds") or 0), interval)
        lid.update(last_error="bad_data", backoff_seconds=wait, next_poll_at=now + wait)
        _app_logger.warning("Lidarr history poll: unexpected response (%s)", type(exc).__name__)
        return set()
    except Exception as exc:  # down, timed out, rate-limited, refused
        err = provider_boundary.classify_exception(exc)
        wait = lidarr_backoff(float(lid.get("backoff_seconds") or 0), interval, err.retry_after)
        lid.update(last_error=err.outcome.value, backoff_seconds=wait, next_poll_at=now + wait)
        return set()
    lid.update(last_error="", backoff_seconds=0, next_poll_at=now + interval, last_success_at=now,
               cursor=max(float(lid.get("cursor") or 0), newest or 0, now),
               last_touched=sorted(touched)[:50])
    return touched
