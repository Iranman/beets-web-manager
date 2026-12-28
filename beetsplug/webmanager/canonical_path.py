"""``$canonical_artist``: the Beets path field for the artist folder (ADR 0008).

The field returns ``backend.canonical_artist.resolve(...).folder_name``, so an
artist folder is always ``<current MusicBrainz name> (<artist MBID>)`` of the
first credited album artist (a singleton: the first credited track artist).
It never returns credit text.

Where a cache miss is resolved (the template itself never calls MusicBrainz):

* Imports: ``import_task_created`` (as-is imports) and ``import_task_choice``
  (autotagged imports) run :func:`hold_reason` once per task, before Beets adds
  anything or evaluates a destination. That is the only network lookup (the
  fixed MusicBrainz artist URL for a validated MBID, also in a bare ``beet``). A task
  that does not resolve is skipped (held) with ``task.webmanager_canonical_hold``,
  and Web Manager reports it as ``canonical_artist_unresolved`` and queues it for
  Review. This covers Web Manager imports and a native ``beet import`` alike.
* Moves: the move, modify (with move), album relocation, replace-item-file and
  destination-preview operations call :func:`hold_reason` before any file moves
  and refuse with ``CANONICAL_ARTIST_UNRESOLVED``. mbsync with move learns the
  new artist only inside Beets, so it runs under :func:`checked_moves`, where
  the field itself resolves a miss (one lookup per artist) before the move.
* The field itself is cache-only. On a miss, or an unresolved album, it raises
  :class:`CanonicalArtistUnresolved` (a Beets ``UserError``), so a path that was
  not checked first (``beet move`` on an artist never resolved, a plugin) refuses
  to place the files instead of inventing a folder.

Only templates that use ``$canonical_artist`` are held; a user's own template
without it behaves exactly as before.
"""

from __future__ import annotations

import contextlib
import contextvars
from typing import Any, Callable, Dict, Optional

from beets.ui import UserError

FIELD = "canonical_artist"
REFUSAL_CODE = "CANONICAL_ARTIST_UNRESOLVED"
SKIP_REASON = "canonical_artist_unresolved"
#: No usable name cache (WEB_MANAGER_DATA_DIR unset or not writable): hold, never crash.
RESOLVER_UNAVAILABLE = "resolver_unavailable"


#: Within :func:`checked_moves`: owner -> hold_reason result, so one request asks
#: MusicBrainz at most once per artist (an outage cannot hold the lock for long).
_MEMO: contextvars.ContextVar[Optional[Dict[Any, Any]]] = contextvars.ContextVar("canonical_memo", default=None)


@contextlib.contextmanager
def checked_moves():
    """Moves Web Manager has checked: :func:`hold_reason` answers each artist
    once, and the field may resolve a cache miss (one lookup) instead of
    refusing. Used where the new artist is only known inside Beets (mbsync
    applies MusicBrainz's data, then moves before storing anything)."""
    token = _MEMO.set({}) if _MEMO.get() is None else None
    try:
        yield
    finally:
        if token is not None:
            _MEMO.reset(token)


class CanonicalArtistUnresolved(UserError):
    """The artist folder cannot be decided; nothing is placed."""

    def __init__(self, reason: str, detail: Optional[Dict[str, Any]] = None):
        self.reason = reason
        self.detail = detail or {}
        super().__init__(
            f"$canonical_artist: no verified artist folder ({reason}); the files were not placed. "
            "Import or move this album through Beets Web Manager, which resolves the artist "
            "or sends the album to Review.")


def _resolver():
    import backend.canonical_artist as canonical_artist  # side-effect-free import
    return canonical_artist


def _cache(ca):
    """The shared name cache, or None when this process has no data dir."""
    try:
        return ca.default_cache()
    except RuntimeError:
        return None


def uses_field(lib) -> bool:
    """True when any of Beets' path formats uses ``$canonical_artist``."""
    # ponytail: any template, not the one Beets would pick for this item; a
    # template that uses it only for `comp:` also holds unresolved non-comp imports.
    try:
        return any(FIELD in str(fmt) for _q, fmt in lib.path_formats)
    except Exception:
        return False


def _owner(get: Callable[[str], Any], singleton: bool):
    """(MBID list, single MBID, credit text) of the folder owner."""
    album = (get("mb_albumartistids"), get("mb_albumartistid") or "", get("albumartist") or "")
    if not singleton:
        return album
    track = (get("mb_artistids"), get("mb_artistid") or "", get("artist") or "")
    return track if (track[0] or track[1]) else album


def _is_singleton(obj) -> bool:
    return hasattr(obj, "album_id") and not obj.get("album_id")


def path_settings(lib) -> Dict[str, Any]:
    """The user's live Beets path settings, passed to every resolve so the
    field, the pre-checks and Clean All build the same folder name."""
    from beets import config, util
    return {"replacements": getattr(lib, "replacements", None) or None,
            "asciify": bool(config["asciify_paths"].get(bool)),
            "max_length": util.get_max_filename_length(),
            "sep_replace": config["path_sep_replace"].as_str(),
            "drive_sep_replace": config["drive_sep_replace"].as_str()}


def hold_reason(obj, singleton: Optional[bool] = None, lib=None) -> Optional[Dict[str, Any]]:
    """None when ``obj`` (an Item, Album or field mapping) resolves to a
    canonical artist folder, else ``{"reason", "retryable", "detail"}``. May ask
    MusicBrainz once (through provider_boundary) and caches the answer."""
    ca = _resolver()
    cache = _cache(ca)
    if cache is None:
        return {"reason": RESOLVER_UNAVAILABLE, "retryable": False, "detail": {}}
    if singleton is None:
        singleton = _is_singleton(obj)
    ids, single, text = _owner(obj.get, singleton)
    memo = _MEMO.get()
    key = (repr(ids), single, text)
    if memo is not None and key in memo:
        return memo[key]
    held = _hold_reason(ca, cache, ids, single, text, lib or getattr(obj, "_db", None))
    if memo is not None:
        memo[key] = held
    return held


def _hold_reason(ca, cache, ids, single, text, lib) -> Optional[Dict[str, Any]]:
    try:
        res = ca.resolve(ids, text, mb_albumartistid=single, cache=cache, **path_settings(lib))
    except OSError as ex:  # the name cache cannot be written (data dir not writable): hold, never crash
        return {"reason": RESOLVER_UNAVAILABLE, "retryable": True, "detail": {"error": type(ex).__name__}}
    if isinstance(res, ca.NeedsReview):
        return {"reason": res.reason, "retryable": res.retryable, "detail": dict(res.detail)}
    return None


def folder_for(obj, singleton: bool) -> str:
    """The template value: the cached canonical folder name, or a refusal."""
    ca = _resolver()
    cache = _cache(ca)
    if cache is None:
        raise CanonicalArtistUnresolved(RESOLVER_UNAVAILABLE)
    ids, single, text = _owner(obj.get, singleton)
    settings = path_settings(getattr(obj, "_db", None))
    res = ca.resolve(ids, text, mb_albumartistid=single, cache=cache, cache_only=True, **settings)
    if isinstance(res, ca.NeedsReview) and _MEMO.get() is not None:  # checked: resolve the miss once
        held = hold_reason(obj, singleton)
        if held is not None:
            raise CanonicalArtistUnresolved(held["reason"], held["detail"])
        res = ca.resolve(ids, text, mb_albumartistid=single, cache=cache, cache_only=True, **settings)
    if isinstance(res, ca.NeedsReview):
        raise CanonicalArtistUnresolved(res.reason, dict(res.detail))
    return res.folder_name


def item_field(item) -> str:
    return folder_for(item, _is_singleton(item))


def album_field(album) -> str:
    return folder_for(album, False)


def _task_fields(task, asis: bool) -> Optional[Dict[str, Any]]:
    """The owner fields the task's files will carry once Beets applies its
    choice; None when nothing is going to be placed."""
    from beets.importer import Action
    flag = Action.ASIS if asis else getattr(task, "choice_flag", None)
    if flag is Action.APPLY and getattr(task, "match", None) is not None:
        info = task.match.info
        if task.is_album:
            return {"mb_albumartistids": getattr(info, "artists_ids", None),
                    "mb_albumartistid": getattr(info, "artist_id", None),
                    "albumartist": getattr(info, "artist", None)}
        return {"mb_artistids": getattr(info, "artists_ids", None),
                "mb_artistid": getattr(info, "artist_id", None),
                "artist": getattr(info, "artist", None)}
    if flag in (Action.ASIS, Action.RETAG):
        items = list(getattr(task, "items", None) or [])
        if not items and getattr(task, "item", None) is not None:
            items = [task.item]
        return {k: items[0].get(k) for k in ("mb_albumartistids", "mb_albumartistid", "albumartist",
                                             "mb_artistids", "mb_artistid", "artist")} if items else None
    return None


def _hold(session, task, asis: bool = False) -> None:
    if task.skip or not hasattr(task, "is_album") or not uses_field(session.lib):
        return
    fields = _task_fields(task, asis)
    if fields is None:
        return
    held = hold_reason(fields, singleton=not task.is_album, lib=session.lib)
    if held is None:
        return
    task.webmanager_canonical_hold = held
    recorded = getattr(session, "webmanager_tasks", None)
    if recorded is not None and task not in recorded:
        recorded.append(task)
    from .operations import _skip_action, log
    log.warning("Held import of %s: no verified artist folder (%s)",
                ", ".join(str(p) for p in getattr(task, "paths", None) or []), held["reason"])
    task.set_choice(_skip_action())


def on_import_task_created(session, task):
    """``import_task_created``: an as-is import has no choice event, and its
    tags are already final, so it is checked here."""
    if not session.config["autotag"].get(bool):
        _hold(session, task, asis=True)
    return None


def on_import_task_choice(session, task):
    """``import_task_choice``: after Beets (or Web Manager) chose a match,
    before it applies the metadata and adds or places anything."""
    _hold(session, task)


_OWNER_KEYS = ("mb_albumartistids", "mb_albumartistid", "albumartist", "mb_artistids", "mb_artistid", "artist")


def check(lib, obj, fields: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Before Beets moves ``obj`` (with ``fields`` about to be applied): None
    when its artist folder resolves or the path formats do not use the field,
    else the hold (see :func:`hold_reason`). Resolves a cache miss."""
    if not uses_field(lib):
        return None
    fields = fields or {}
    view = {k: fields[k] if k in fields else obj.get(k) for k in _OWNER_KEYS}
    return hold_reason(view, singleton=_is_singleton(obj), lib=lib)


def refusal(targets: Dict[str, Dict[str, Any]]):
    """The 409 body for targets whose artist folder did not resolve."""
    return {"error": "No verified artist folder for this album (ADR 0008); nothing was moved. "
                     "It needs a valid MusicBrainz artist ID, or MusicBrainz to answer.",
            "error_code": REFUSAL_CODE,
            "targets": sorted(targets),
            "reasons": {k: v["reason"] for k, v in targets.items()}}
