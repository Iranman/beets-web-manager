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
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Pattern, Sequence, Tuple, Union

import backend.provider_boundary as provider_boundary
from backend.app_runtime import WEB_MANAGER_DATA_DIR, _MB_UUID_RE, _s, _split_beets_multi
from backend.json_state import atomic_write_json, load_json_object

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
PROVIDER_UNAVAILABLE = "provider_unavailable"
PROVIDER_RATE_LIMITED = "provider_rate_limited"
RETRYABLE_REASONS = frozenset({PROVIDER_UNAVAILABLE, PROVIDER_RATE_LIMITED})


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
            atomic_write_json(self.path, {"version": CACHE_VERSION, "artists": entries}, ensure_ascii=False)


_default_cache: Optional[ArtistNameCache] = None
_default_cache_lock = threading.Lock()


def default_cache() -> ArtistNameCache:
    global _default_cache
    with _default_cache_lock:
        if _default_cache is None:
            _default_cache = ArtistNameCache(Path(WEB_MANAGER_DATA_DIR) / CACHE_FILENAME)
        return _default_cache


def sanitize_component(text: str, replacements: Optional[Sequence[Tuple[Pattern[str], str]]] = None) -> str:
    """One path component cleaned the way Beets' ``util.sanitize_path`` does."""
    out = _s(text)
    for regex, repl in (replacements or BEETS_DEFAULT_REPLACEMENTS):
        out = regex.sub(repl, out)
    return out


def folder_name(canonical_name: str, mbid: str,
                replacements: Optional[Sequence[Tuple[Pattern[str], str]]] = None) -> str:
    """``<name> (<mbid>)`` sanitised as one component, as Beets sanitises the
    evaluated template (so "R.E.M." keeps its final dot)."""
    return sanitize_component(f"{_s(canonical_name).strip()} ({mbid.lower()})", replacements)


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


def _mbid_list(value: Any) -> Tuple[List[str], bool]:
    """(valid MBIDs in credit order, True when something non-empty was invalid)."""
    parts = value if isinstance(value, (list, tuple)) else [value]
    ids: List[str] = []
    invalid = False
    for part in parts:
        for text in _split_beets_multi(_s(part)):
            if _MB_UUID_RE.match(text):
                ids.append(text.lower())
            else:
                invalid = True
    return ids, invalid


def _fetch_artist(mbid: str) -> Dict[str, Any]:
    """The MusicBrainz artist JSON. Raises provider_boundary.ProviderError."""
    req = urllib.request.Request(f"https://musicbrainz.org/ws/2/artist/{mbid}?fmt=json",
                                 headers={"User-Agent": "BeetsWebControl/1.0 (beets-webcontrol)"})
    try:
        with provider_boundary.opened("musicbrainz", req, timeout=8) as resp:
            data = json.loads(resp.read())
    except Exception as exc:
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


def lookup_name(mbid: str, *, refresh: bool = False, cache: Optional[ArtistNameCache] = None) -> Union[Tuple[str, str], NeedsReview]:
    """``(current MB name, "cache"|"musicbrainz")`` for a valid MBID, or NeedsReview."""
    cache = cache or default_cache()
    if not refresh:
        hit = cache.get(mbid)
        if hit:
            return hit["name"], "cache"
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
            replacements: Optional[Sequence[Tuple[Pattern[str], str]]] = None) -> Result:
    """Resolve the canonical artist folder for one album.

    ``mb_albumartistids``: Beets' multi-value field (list, or a ``\\0``/``;``
    joined string) in credit order. ``mb_albumartistid``: Beets' single field;
    when given it must equal the first credited MBID. ``albumartist`` is the
    credit text, used only as review context. ``folder_mbid``: the MBID parsed
    from the folder the album currently sits in (Clean All); a different MBID
    there is a conflict. ``refresh`` re-asks MusicBrainz (rename detection);
    a failed refresh is NeedsReview, never the stale name."""
    context = {"albumartist": _s(albumartist)}
    ids, invalid = _mbid_list(mb_albumartistids)
    single, single_invalid = _mbid_list(mb_albumartistid)
    if invalid or single_invalid:
        return NeedsReview(INVALID_MBID, {**context, "mb_albumartistids": _s(mb_albumartistids),
                                          "mb_albumartistid": _s(mb_albumartistid)})
    if not ids:
        ids = single
    if not ids:
        return NeedsReview(MISSING_MBID, context)
    mbid = ids[0]
    if single and single[0] != mbid:
        return NeedsReview(CONFLICTING_MBIDS, {**context, "mb_albumartistid": single[0], "first_credited": mbid})
    folder_ids, folder_invalid = _mbid_list(folder_mbid)
    if folder_invalid or (folder_ids and folder_ids[0] != mbid):
        return NeedsReview(FOLDER_MBID_CONFLICT, {**context, "folder_mbid": _s(folder_mbid), "album_mbid": mbid})
    found = lookup_name(mbid, refresh=refresh, cache=cache)
    if isinstance(found, NeedsReview):
        return NeedsReview(found.reason, {**context, **found.detail})
    name, source = found
    return Resolved(mbid=mbid, canonical_name=name, folder_name=folder_name(name, mbid, replacements), source=source)
