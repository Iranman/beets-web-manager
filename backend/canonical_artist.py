"""Canonical artist-folder resolver (ADR 0008).

The one place that decides which artist folder an album belongs in. Imports,
the Beets ``$canonical_artist`` path field, Clean All consolidation and the
catalog all call it; nobody else builds an artist folder name.

Rules (owner decisions, 2026-12-27):

* Folder = ``<current MusicBrainz name for the MBID> (<artist MBID>)``. The MBID
  in the folder name is the ownership key.
* The owner is the FIRST credited album artist (collaborations, feat. credits
  and classical composer-first credits alike -- the same choice Lidarr makes).
* The credit text (``albumartist``) never becomes a folder name. Anything that
  cannot be verified returns ``NeedsReview``; there is no fallback.
* Different MBIDs never share a folder; names are never compared.
* This module decides folder names only. Tags are never touched.

MusicBrainz answers are cached in ``WEB_MANAGER_DATA_DIR/canonical_artist_names.json``
(never in the Beets DB). Only verified answers are cached; a provider failure is
never cached and never guessed around.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Pattern, Sequence, Tuple, Union

import backend.provider_boundary as provider_boundary
# No backend.app_runtime import: this module also loads inside a native `beet`
# process (the $canonical_artist path field), where app_runtime's import-time
# JobStore recovery would disturb the server's jobs. Importing this module has no
# side effects (tests/test_canonical_artist.py checks it in a fresh interpreter).
from backend.json_state import atomic_write_json, load_json_object

LOG = logging.getLogger(__name__)
_MB_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)


def _s(v: Any) -> str:
    # Same coercion as app_runtime._s.
    return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v or "")


CACHE_FILENAME = "canonical_artist_names.json"
CACHE_VERSION = 1

# Beets 2.14.1 config_default.yaml ``replace:``, in its order. Callers that have
# the live Beets library pass ``lib.replacements`` instead (the user's config).
BEETS_DEFAULT_REPLACEMENTS: List[Tuple[Pattern[str], str]] = [
    (re.compile(p), r) for p, r in (
        (r'[<>:\?\*\|]', '_'),
        (r'\"', '_'),
        (r'[\\/]', '_'),
        (r'^\.', '_'),
        (r'\.$', '_'),
        (r'[\x00-\x1f]', '_'),
        (r'^-', '_'),
        (r'\s+$', ''),
        (r'^\s+', ''),
    )
]

# beets.util.CHAR_REPLACE: what Beets falls back to when truncation fights the
# user's replacements (legalize_path's last stage).
BEETS_FALLBACK_REPLACEMENTS: List[Tuple[Pattern[str], str]] = [
    (re.compile(p), r) for p, r in (
        (r'[\\/]', '_'),
        (r'^\.', '_'),
        (r'[\x00-\x1f]', ''),
        (r'[<>:"\?\*\|]', '_'),
        (r'\.$', '_'),
        (r'\s+$', ''),
    )
]
# beets.util.MAX_FILENAME_LENGTH: Beets' cap when ``max_filename_length`` is 0.
BEETS_MAX_FILENAME_LENGTH = 200

# MusicBrainz asks for at most one request per second per client.
MB_MIN_INTERVAL_SECONDS = 1.0
_mb_pace_lock = threading.Lock()
_mb_last_request = 0.0

# Trailing " (mbid)" only: the artist-folder form. Album folders use {braces}.
_FOLDER_RE = re.compile(r'^(?P<name>.*?)\s*\((?P<mbid>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
                        r'[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\)$')

# Stable NeedsReview reason codes (the contract; never rename).
MISSING_MBID = "missing_mbid"
INVALID_MBID = "invalid_mbid"
CONFLICTING_MBIDS = "conflicting_mbids"
FOLDER_MBID_CONFLICT = "folder_mbid_conflict"
MBID_NOT_FOUND = "mbid_not_found"
MBID_REDIRECTED = "mbid_redirected"
MB_NAME_MISSING = "mb_name_missing"
FOLDER_NAME_TOO_LONG = "folder_name_too_long"
PROVIDER_UNAVAILABLE = "provider_unavailable"
PROVIDER_RATE_LIMITED = "provider_rate_limited"
NOT_CACHED = "not_cached"
RETRYABLE_REASONS = frozenset({PROVIDER_UNAVAILABLE, PROVIDER_RATE_LIMITED, NOT_CACHED})


@dataclass(frozen=True)
class Resolved:
    mbid: str             # lower-case artist MBID of the first credited album artist
    canonical_name: str   # current MusicBrainz name, unsanitised (for display)
    folder_name: str      # sanitised "<name> (<mbid>)" path component
    source: str           # "cache" | "musicbrainz"


@dataclass(frozen=True)
class NeedsReview:
    reason: str                                    # one of the reason codes above
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def retryable(self) -> bool:
        """True when asking again later may resolve it (provider failures)."""
        return self.reason in RETRYABLE_REASONS


Result = Union[Resolved, NeedsReview]


class ArtistNameCache:
    """MBID -> verified MusicBrainz name, persisted as JSON. Thread-safe."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._entries: Optional[Dict[str, Dict[str, Any]]] = None

    def _load(self) -> Dict[str, Dict[str, Any]]:
        if self._entries is None:
            data = load_json_object(self.path)
            raw = data.get("artists") if data.get("version") == CACHE_VERSION else None
            self._entries = {k: v for k, v in (raw or {}).items()
                             if isinstance(v, dict) and _s(v.get("name")).strip() and _MB_UUID_RE.match(k)}
        return self._entries

    def get(self, mbid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self._load().get(mbid)
            return dict(entry) if entry else None

    def put(self, mbid: str, name: str, disambiguation: str = "") -> None:
        # ponytail: rewrites the whole file per new MBID; batch writes if the cache grows past ~100k artists.
        with self._lock:
            entries = self._load()
            entries[mbid] = {"name": name, "disambiguation": disambiguation, "fetched_at": int(time.time())}
            try:
                atomic_write_json(self.path, {"version": CACHE_VERSION, "artists": entries}, ensure_ascii=False)
            except OSError as ex:  # keep the verified name in memory; never lose a successful lookup
                LOG.warning("Artist name cache %s could not be written (%s); keeping it in memory only",
                            self.path.name, type(ex).__name__)


_default_cache: Optional[ArtistNameCache] = None
_default_cache_lock = threading.Lock()


def default_cache() -> ArtistNameCache:
    global _default_cache
    with _default_cache_lock:
        if _default_cache is None:
            data_dir = os.environ.get("WEB_MANAGER_DATA_DIR", "").strip()
            if not data_dir:
                raise RuntimeError("WEB_MANAGER_DATA_DIR is not set; pass cache= explicitly")
            _default_cache = ArtistNameCache(Path(data_dir) / CACHE_FILENAME)
        return _default_cache


def sanitize_component(text: str, replacements: Optional[Sequence[Tuple[Pattern[str], str]]] = None) -> str:
    """One path component cleaned the way Beets' ``util.sanitize_path`` does."""
    out = _s(text)
    for regex, repl in (replacements or BEETS_DEFAULT_REPLACEMENTS):
        out = regex.sub(repl, out)
    return out


def _truncate(text: str, max_length: int) -> str:
    # beets.util.truncate_str: byte length; a split character is dropped.
    return text.encode("utf-8")[:max_length].decode("utf-8", "ignore")


_SEPARATORS = tuple(sorted({sep for sep in (os.sep, os.altsep, "/", "\\", "\0") if sep}))
_DRIVE_RE = re.compile(r"^[a-zA-Z]:")


def _replace_drive(text: str, drive_sep_replace: str) -> str:
    # beets.dbcore.db.FormattedMapping._get_formatted: a value that starts with
    # "X:" has every letter-colon replaced.
    return re.sub(r"(?<=[a-zA-Z]):", drive_sep_replace, text) if _DRIVE_RE.match(text) else text


def _replace_separators(text: str, sep_replace: str) -> str:
    for sep in _SEPARATORS:
        text = text.replace(sep, sep_replace)
    return text


def folder_name(canonical_name: str, mbid: str,
                replacements: Optional[Sequence[Tuple[Pattern[str], str]]] = None, *,
                asciify: bool = False, max_length: int = BEETS_MAX_FILENAME_LENGTH,
                sep_replace: str = "_", drive_sep_replace: str = "_") -> str:
    """``<name> (<mbid>)`` built the way Beets builds a directory component of
    ``Item.destination``: ``asciify_paths`` (unidecode, separators ->
    ``path_sep_replace``), then ``util.legalize_path`` (sanitise, truncate to
    ``max_length`` bytes, re-sanitise; fall back to Beets' built-in replacements
    when truncation fights the user's). The whole component is sanitised at
    once, so "R.E.M." keeps its final dot.

    Pass the user's settings: ``replacements=lib.replacements``,
    ``asciify=config['asciify_paths']``, ``max_length=util.get_max_filename_length()``,
    ``sep_replace=config['path_sep_replace']``,
    ``drive_sep_replace=config['drive_sep_replace']``. Every caller must pass the
    same values, or two callers build different folders and moves churn.

    The name is first treated as Beets' ``for_path`` treats a template field
    value (a leading ``X:`` drive -> ``drive_sep_replace``, separators ->
    ``sep_replace``), so the result is one component whatever the user's
    ``replace:`` rules are. Unlike Beets, slash, backslash and NUL are replaced on
    every OS (Beets replaces only ``os.sep``/``os.altsep``), and separators are
    replaced again after sanitising in case a ``replace:`` rule introduced one.
    Raises ValueError when ``sep_replace``/``drive_sep_replace`` holds a
    separator or the result would be empty, ``.`` or ``..``."""
    if any(sep in sep_replace or sep in drive_sep_replace for sep in _SEPARATORS):
        raise ValueError("sep_replace/drive_sep_replace must not contain a path separator")
    name = _s(canonical_name)
    name = _replace_drive(name, drive_sep_replace)
    text = f"{_replace_separators(name, sep_replace)} ({_s(mbid).lower()})"
    if asciify:
        from unidecode import unidecode  # Beets' own dependency
        text = _replace_drive(_replace_separators(unidecode(unicodedata.normalize("NFC", text)), sep_replace),
                              drive_sep_replace)
    first = _truncate(sanitize_component(text, replacements), max_length)
    second = sanitize_component(first, replacements)
    if _truncate(second, max_length) == second:
        out = second
    else:
        out = _truncate(sanitize_component(first, BEETS_FALLBACK_REPLACEMENTS), max_length)
    # Again on the result: asciify or a replace: rule can create a leading "X:".
    out = _replace_drive(_replace_separators(out, sep_replace), drive_sep_replace)
    if out.strip() in ("", ".", ".."):
        raise ValueError("folder name would be empty or a dot directory")
    return out


def parse_folder_name(name: str) -> Optional[Tuple[str, str]]:
    """``(display_name, mbid)`` for a ``Name (MBID)`` folder, else None. The
    MBID is a claim about ownership; it is never guessed from the name."""
    m = _FOLDER_RE.match(_s(name).strip())
    if not m:
        return None
    return m.group("name").strip(), m.group("mbid").lower()


def group_folders_by_mbid(names: Iterable[str]) -> Tuple[Dict[str, List[str]], List[str]]:
    """Split folder names into ``{mbid: [names]}`` and the names with no MBID.
    Only an identical MBID groups folders; names are never compared."""
    groups: Dict[str, List[str]] = {}
    unparsed: List[str] = []
    for name in names:
        parsed = parse_folder_name(name)
        if parsed:
            groups.setdefault(parsed[1], []).append(name)
        else:
            unparsed.append(name)
    return groups, unparsed


def _mbid_list(value: Any) -> Tuple[List[str], Optional[str]]:
    """(MBIDs in credit order, problem reason or None).

    A completely empty field is ``([], None)``. Otherwise every position must
    hold a UUID: a blank first position is ``missing_mbid`` (the owner is
    unknown, and the second artist must never inherit the album) and any other
    blank or non-UUID position is ``invalid_mbid``. Empty parts are kept, unlike
    ``_split_beets_multi``, so positions never shift."""
    if isinstance(value, (list, tuple)):
        parts = [_s(p).strip() for p in value]
    else:
        text = _s(value).strip()
        sep = "\0" if "\0" in text else (";" if ";" in text else None)
        parts = [p.strip() for p in text.split(sep)] if sep else [text]
    if not any(parts):
        return [], None
    ids: List[str] = []
    for index, part in enumerate(parts):
        if not part:
            return [], MISSING_MBID if index == 0 else INVALID_MBID
        if not _MB_UUID_RE.match(part):
            return [], INVALID_MBID
        ids.append(part.lower())
    return ids, None


def _pace_musicbrainz() -> None:
    """Hold this process to MB_MIN_INTERVAL_SECONDS between resolver requests."""
    global _mb_last_request
    with _mb_pace_lock:
        wait = _mb_last_request + MB_MIN_INTERVAL_SECONDS - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _mb_last_request = time.monotonic()


def _is_mb_rate_limit_503(exc: BaseException) -> bool:
    # MusicBrainz throttles with 503 and a body naming the rate limit.
    if not (isinstance(exc, urllib.error.HTTPError) and exc.code == 503):
        return False
    try:
        return b"rate limit" in (exc.read(4096) or b"").lower()
    except Exception:
        return False


def _fetch_artist(mbid: str) -> Dict[str, Any]:
    """The MusicBrainz artist JSON. Raises provider_boundary.ProviderError."""
    req = urllib.request.Request(f"https://musicbrainz.org/ws/2/artist/{mbid}?fmt=json",
                                 headers={"User-Agent": "BeetsWebControl/1.0 (beets-webcontrol)"})
    _pace_musicbrainz()
    try:
        with provider_boundary.opened("musicbrainz", req, timeout=8) as resp:
            data = json.loads(resp.read())
    except Exception as exc:
        if _is_mb_rate_limit_503(exc):
            raise provider_boundary.ProviderError(provider_boundary.ProviderOutcome.RATE_LIMITED,
                                                  "MusicBrainz rate limit", status_code=503) from exc
        raise provider_boundary.classify_exception(exc) from exc
    if not isinstance(data, dict):
        raise provider_boundary.ProviderError(provider_boundary.ProviderOutcome.TRANSIENT_ERROR, "malformed response")
    return data


def _provider_review(exc: provider_boundary.ProviderError, mbid: str) -> NeedsReview:
    outcome = exc.outcome
    if outcome == provider_boundary.ProviderOutcome.REJECTED and exc.status_code in (400, 404):
        return NeedsReview(MBID_NOT_FOUND, {"mbid": mbid, "status_code": exc.status_code})
    reason = PROVIDER_RATE_LIMITED if outcome == provider_boundary.ProviderOutcome.RATE_LIMITED else PROVIDER_UNAVAILABLE
    return NeedsReview(reason, {"mbid": mbid, "outcome": outcome.value, "status_code": exc.status_code})


def lookup_name(mbid: str, *, refresh: bool = False, cache: Optional[ArtistNameCache] = None,
                cache_only: bool = False) -> Union[Tuple[str, str], NeedsReview]:
    """``(current MB name, "cache"|"musicbrainz")`` for a valid MBID, or NeedsReview.
    ``cache_only`` never asks MusicBrainz: a miss is NeedsReview ``not_cached``."""
    if cache_only and refresh:
        raise ValueError("cache_only and refresh cannot both be set")
    cache = cache or default_cache()
    if not refresh:
        hit = cache.get(mbid)
        if hit:
            return hit["name"], "cache"
    if cache_only:
        return NeedsReview(NOT_CACHED, {"mbid": mbid})
    try:
        data = _fetch_artist(mbid)
    except provider_boundary.ProviderError as exc:
        return _provider_review(exc, mbid)
    returned = _s(data.get("id")).strip().lower()
    if returned and returned != mbid:
        # MusicBrainz merged this artist into another MBID. Re-pointing tags is
        # an identity decision for a person, not for a folder resolver.
        return NeedsReview(MBID_REDIRECTED, {"mbid": mbid, "redirected_to": returned})
    name = _s(data.get("name")).strip()
    if not name:
        return NeedsReview(MB_NAME_MISSING, {"mbid": mbid})
    cache.put(mbid, name, _s(data.get("disambiguation")).strip())
    return name, "musicbrainz"


def resolve(mb_albumartistids: Any, albumartist: str = "", *, mb_albumartistid: str = "",
            folder_mbid: str = "", refresh: bool = False, cache: Optional[ArtistNameCache] = None,
            cache_only: bool = False,
            replacements: Optional[Sequence[Tuple[Pattern[str], str]]] = None, asciify: bool = False,
            max_length: int = BEETS_MAX_FILENAME_LENGTH, sep_replace: str = "_",
            drive_sep_replace: str = "_") -> Result:
    """Resolve the canonical artist folder for one album.

    ``mb_albumartistids``: Beets' multi-value field (list, or a ``\\0``/``;``
    joined string) in credit order. ``mb_albumartistid``: Beets' single field;
    when given it must equal the first credited MBID. ``albumartist`` is the
    credit text, used only as review context. ``folder_mbid``: the MBID parsed
    from the folder the album currently sits in (Clean All); a different MBID
    there is a conflict. ``refresh`` re-asks MusicBrainz (rename detection);
    a failed refresh is NeedsReview, never the stale name. ``cache_only`` never
    asks MusicBrainz (a miss is ``not_cached``). ``replacements``,
    ``asciify``, ``max_length``, ``sep_replace`` and ``drive_sep_replace`` go to
    ``folder_name``."""
    context = {"albumartist": _s(albumartist)}
    ids, problem = _mbid_list(mb_albumartistids)
    single, single_problem = _mbid_list(mb_albumartistid)
    if problem or single_problem:
        return NeedsReview(problem or single_problem, {**context, "mb_albumartistids": _s(mb_albumartistids),
                                                       "mb_albumartistid": _s(mb_albumartistid)})
    if not ids:
        ids = single
    if not ids:
        return NeedsReview(MISSING_MBID, context)
    mbid = ids[0]
    if single and single[0] != mbid:
        return NeedsReview(CONFLICTING_MBIDS, {**context, "mb_albumartistid": single[0], "first_credited": mbid})
    folder_ids, folder_problem = _mbid_list(folder_mbid)
    if folder_problem or (folder_ids and folder_ids[0] != mbid):
        return NeedsReview(FOLDER_MBID_CONFLICT, {**context, "folder_mbid": _s(folder_mbid), "album_mbid": mbid})
    found = lookup_name(mbid, refresh=refresh, cache=cache, cache_only=cache_only)
    if isinstance(found, NeedsReview):
        return NeedsReview(found.reason, {**context, **found.detail})
    name, source = found
    try:
        built = folder_name(name, mbid, replacements, asciify=asciify, max_length=max_length,
                            sep_replace=sep_replace, drive_sep_replace=drive_sep_replace)
    except ValueError:
        built = ""
    parsed = parse_folder_name(built)
    if not parsed or parsed[1] != mbid:
        # Truncation cut the MBID off: the folder would lose its ownership key.
        return NeedsReview(FOLDER_NAME_TOO_LONG, {**context, "mbid": mbid, "max_length": max_length})
    return Resolved(mbid=mbid, canonical_name=name, folder_name=built, source=source)
