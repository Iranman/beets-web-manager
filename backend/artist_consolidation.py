"""Clean All artist-folder consolidation (ADR 0008; transaction family
``artist_consolidation_v1``).

Covers every artist folder under ``MUSIC_ROOT``: Beets-tracked, Lidarr-managed,
both, or neither. The canonical resolver (``backend.canonical_artist``) decides
where each album folder belongs; this module only plans and performs the moves.

Flow:

1. ``preview(root, artist_mbid=None)`` inventories the root, classifies each
   artist folder by manager, groups folders by the MBID in their name
   (never by name), reads each album folder's own identity (Beets rows for
   tracked files, file tags for untracked ones) and calls
   ``canonical_artist.resolve(..., folder_mbid=<the folder's MBID>)`` with the
   user's Beets path settings and ``refresh=True`` once per MBID. Only a
   ``Resolved`` album moves, and only into ``Resolved.folder_name``. Every
   ``NeedsReview`` and every folder without an MBID is reported as unresolved.
   Each artist that needs work becomes one batch: a Preview transaction holding
   its ordered steps. Nothing is changed.
2. ``apply_batches(operation_ids)`` (a job) runs each batch: Lidarr and Plex
   snapshots (persisted in the transaction), the steps (each one recorded as
   it lands; plugin calls carry a per-step idempotency key, so a restart
   resumes without repeating a step), then the Lidarr rescan and the Plex
   partial scan with read-back. A result that is not ``ok`` stops the run.
3. ``rollback(operation_id)`` undoes the recorded steps in reverse and
   reconciles Lidarr and Plex again.

Every filesystem change runs inside Beets through the webmanager plugin:
tracked files with ``item-path/restore`` (Beets' model API stores the new
path), untracked files and folders with ``folder-op``, duplicates proven by
bytes or AcoustID with ``untracked/repoint`` (a tracked duplicate: the row is
re-pointed at the existing file and the duplicate quarantined) or
``untracked/quarantine``. Nothing is deleted; nothing overwrites a file; tags
and folder names below the artist folder are never changed.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import backend.canonical_artist as canonical_artist
import backend.library_reconcile as library_reconcile
from backend.app_runtime import _s
from backend.json_state import atomic_write_json, load_json_object
from backend.transaction_engine import (
    TransactionStore,
    _cfg_music_root,
    _get_apply_lock,
    _lock_resources,
    _now,
    _TRANSACTION_ID_RE,
)

FAMILY = "artist_consolidation_v1"
AUDIO_EXTS = frozenset({".mp3", ".flac", ".m4a", ".ogg", ".oga", ".opus", ".wav", ".aac", ".aiff", ".aif",
                        ".wma", ".ape", ".alac", ".wv", ".mpc", ".dsf", ".dff"})
_RG_SUFFIX_RE = re.compile(r"\{([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\}\s*$")
_ITEM_FIELDS = ("id", "path", "album_id", "albumartist", "mb_albumartistid", "mb_albumartistids",
                "mb_releasegroupid", "mb_trackid", "disc", "track", "format", "bitrate")
_ALBUM_FIELDS = ("id", "artpath")
#: Reconcile outcomes that mean "this integration is not set up": skipped, not a stop.
SKIPPED_OUTCOMES = frozenset({"not_configured"})

# Review reasons this module adds to canonical_artist's.
NO_FOLDER_MBID = "no_folder_mbid"
MIXED_ALBUM_IDENTITY = "mixed_album_identity"
NO_AUDIO = "no_audio"
LIDARR_PATH_DIFFERS = "lidarr_path_differs"
LIDARR_OWNED_SOURCE = "lidarr_owned_source"
ALBUM_FOLDER_RG_MISMATCH = "album_folder_rg_mismatch"
DESTINATION_NAME_TAKEN = "destination_name_taken"
DESTINATION_RG_AMBIGUOUS = "destination_rg_ambiguous"
BATCH_RG_DUPLICATE = "batch_rg_duplicate"
DUPLICATE_UNPROVEN = "duplicate_unproven"
DUPLICATE_AMBIGUOUS = "duplicate_ambiguous"
BOTH_TRACKED = "both_tracked"
FILE_NAME_COLLISION = "file_name_collision"
LOOSE_AUDIO = "loose_audio_in_artist_folder"
SYMLINK = "symlink"
UNREADABLE = "unreadable"
LIDARR_PATH_UNMAPPED = "lidarr_path_unmapped"
BATCH_IN_FLIGHT = "batch_in_flight"
NAME_REFRESH_FAILED = "name_refresh_failed"
KEEP_IS_DROPPED = "keep_is_dropped"
#: A batch in these states may be moving files: no new plan for its artist until it settles.
_IN_FLIGHT = ("Approved", "Running", "Recovery Required")
#: A cached canonical name older than this is re-checked against MusicBrainz
#: (rename detection); a fresher one is used as is, so a rerun makes no lookups.
NAME_REFRESH_SECONDS = 30 * 86400
#: resolve() answers these before it looks the MBID up, so the per-run refresh is still owed.
_NO_LOOKUP_REASONS = frozenset({canonical_artist.MISSING_MBID, canonical_artist.INVALID_MBID,
                                canonical_artist.CONFLICTING_MBIDS, canonical_artist.FOLDER_MBID_CONFLICT})


class ConsolidationError(Exception):
    """The inventory could not be built safely; nothing was planned."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _adapter(adapter: Any = None) -> Any:
    if adapter is not None:
        return adapter
    from backend.beets_adapter import beets_adapter  # at call time, so tests can patch it
    return beets_adapter


def _store(store: Optional[TransactionStore] = None) -> TransactionStore:
    if store is not None:
        return store
    from backend.app_runtime import transactions
    return transactions


def _key(path: Any) -> str:
    return os.path.normcase(os.path.abspath(_s(path)))


def _under(path: str, folder: str) -> bool:
    return _key(path).startswith(_key(folder) + os.sep)


def _sha256(path: str) -> str:
    st = os.stat(path)
    return _sha256_of(path, st.st_size, st.st_mtime_ns)


@functools.lru_cache(maxsize=100_000)
def _sha256_of(path: str, _size: int, _mtime_ns: int) -> str:
    """Keyed on size and mtime, so an unchanged file is hashed once per
    process. The plugin re-hashes every file before it moves it, so a stale
    entry can only cause a refusal, never a wrong move."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_audio(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in AUDIO_EXTS


def _walk_files(folder: str) -> Tuple[List[str], List[str]]:
    """(files, dirs) below ``folder``, sorted; dirs deepest first. A symlink
    anywhere raises ConsolidationError (never followed, never moved)."""
    files, dirs = [], []
    for cur, subdirs, names in os.walk(folder, followlinks=False):
        for name in subdirs + names:
            if os.path.islink(os.path.join(cur, name)):
                raise ConsolidationError(SYMLINK, f"symlink inside {folder}")
        dirs.extend(os.path.join(cur, d) for d in subdirs)
        files.extend(os.path.join(cur, n) for n in names)
    dirs.sort(key=lambda d: (-d.count(os.sep), d))
    return sorted(files), dirs


# ---------------------------------------------------------------- settings

def resolver_settings(adapter: Any = None) -> Dict[str, Any]:
    """The user's Beets path settings as ``canonical_artist.resolve`` kwargs,
    from the plugin (the same values the ``$canonical_artist`` path field
    passes). Raises ConsolidationError when Beets cannot answer: building
    names with other settings would make the folders churn."""
    try:
        res = _adapter(adapter).path_settings()
        replace = [(re.compile(p), r) for p, r in res["replace"]]
        return {"replacements": replace, "asciify": bool(res["asciify_paths"]),
                "max_length": int(res["max_filename_length"]), "sep_replace": _s(res["path_sep_replace"]) or "_",
                "drive_sep_replace": _s(res.get("drive_sep_replace")) or "_"}
    except Exception as exc:
        raise ConsolidationError("path_settings_unavailable",
                                 "Beets did not report its path settings (webmanager plugin 1.34.0 needed)") from exc


def _read_tags(path: str) -> Dict[str, Any]:
    from mediafile import MediaFile  # Beets' own tag reader
    mf = MediaFile(path)
    return {"mb_albumartistids": list(mf.mb_albumartistids or []), "mb_albumartistid": _s(mf.mb_albumartistid),
            "albumartist": _s(mf.albumartist), "mb_releasegroupid": _s(mf.mb_releasegroupid).lower(),
            "mb_trackid": _s(mf.mb_trackid).lower(), "disc": int(mf.disc or 1), "track": int(mf.track or 0),
            "format": _s(mf.format), "bitrate": int(mf.bitrate or 0)}


def _multi(value: Any) -> Tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(_s(v).strip().lower() for v in value)
    text = _s(value).strip()
    sep = "\0" if "\0" in text else (";" if ";" in text else None)
    return tuple(p.strip().lower() for p in (text.split(sep) if sep else [text])) if text else ()


# ---------------------------------------------------------------- inventory

def _lidarr_paths(mbids: List[str], lidarr_snapshot: Callable,
                  lidarr_root: Callable) -> Tuple[Dict[str, Dict[str, Any]], str, Dict[str, str]]:
    """({wm artist folder key: lidarr row}, status, {mbid: unmapped lidarr path}).
    status "" = ok. Fails closed: a Lidarr artist whose path does not map
    onto the music root is returned as unmapped (its MBID gets no batch),
    and when no Lidarr path maps at all the whole preview is refused."""
    # Every Lidarr artist, not only the audited MBIDs: a folder Lidarr keeps
    # under another MBID (a MusicBrainz merge, a hand-edited path) is still Lidarr's.
    snap = lidarr_snapshot(mbids, all_artists=True)
    if not snap.get("ok"):
        if snap.get("outcome") in SKIPPED_OUTCOMES:
            return {}, "not_configured", {}
        raise ConsolidationError("lidarr_unavailable",
                                 f"Lidarr could not be read ({snap.get('outcome')}); folders cannot be classified safely")
    rows = list((snap.get("artists") or {}).values())
    if not rows:
        return {}, "", {}
    try:
        root, why = lidarr_root()
    except Exception as exc:
        raise ConsolidationError("lidarr_unavailable", "Lidarr's music root could not be read") from exc
    if not root:
        raise ConsolidationError("lidarr_root_unknown", why or "set LIDARR_MUSIC_ROOT")
    out: Dict[str, Dict[str, Any]] = {}
    unmapped: Dict[str, str] = {}
    for row in rows:
        try:
            wm = library_reconcile.from_lidarr_path(row.get("path"), root)
        except Exception:
            wm = ""
        if wm:
            out[_key(wm)] = row
        else:
            unmapped[_s(row.get("mbid")).strip().lower()] = _s(row.get("path"))
    if unmapped and not out:
        raise ConsolidationError(LIDARR_PATH_UNMAPPED,
                                 f"None of Lidarr's {len(rows)} artist path(s) lie under its music root "
                                 f"{root}; check LIDARR_MUSIC_ROOT")
    audited = set(mbids)  # other artists outside the root (another root folder) do not block these
    unmapped = {m: p for m, p in unmapped.items() if m in audited}
    return out, "", unmapped


def _album_identity(folder: str, files: List[str], tracked: Dict[str, Dict[str, Any]],
                    cancel_event: Any = None) -> Dict[str, Any]:
    """Identity of one album folder: every audio file's (tracked: Beets row;
    untracked: its tags) artist MBIDs must agree."""
    audio, idents, rgs = [], set(), set()
    for f in files:
        if not _is_audio(f):
            continue
        _check_cancel(cancel_event)
        row = tracked.get(_key(f))
        try:
            tags = dict(row) if row else _read_tags(f)
        except Exception:
            return {"review": UNREADABLE, "detail": {"path": f}}
        ids = _multi(tags.get("mb_albumartistids"))
        single = _s(tags.get("mb_albumartistid")).strip().lower()
        idents.add((ids, single, _s(tags.get("albumartist"))))
        rgs.add(_s(tags.get("mb_releasegroupid")).strip().lower())
        audio.append({"path": f, "tracked": bool(row), "item_id": int(row["id"]) if row else None,
                      "album_id": int(row["album_id"]) if row and row.get("album_id") else None,
                      "mb_trackid": _s(tags.get("mb_trackid")).lower(),
                      "disc": int(tags.get("disc") or 1), "track": int(tags.get("track") or 0)})
    if not audio:
        return {"review": NO_AUDIO, "detail": {"path": folder}}
    if len({(i, s) for i, s, _ in idents}) > 1 or len(rgs) > 1:
        return {"review": MIXED_ALBUM_IDENTITY, "detail": {"path": folder}}
    ids, single, credit = next(iter(idents))
    return {"audio": audio, "mb_albumartistids": list(ids), "mb_albumartistid": single,
            "albumartist": credit, "rg": next(iter(rgs))}


def _folder_rg(folder: str, tracked: Dict[str, Dict[str, Any]]) -> str:
    m = _RG_SUFFIX_RE.search(os.path.basename(folder))
    if m:
        return m.group(1).lower()
    try:
        files, _ = _walk_files(folder)
    except ConsolidationError:
        return ""
    for f in files:
        if _is_audio(f):
            row = tracked.get(_key(f))
            try:
                return _s((row or _read_tags(f)).get("mb_releasegroupid")).lower()
            except Exception:
                return ""
    return ""


def preview(root: Optional[str] = None, *, artist_mbid: str = "", adapter: Any = None,
            store: Optional[TransactionStore] = None, resolve: Callable = canonical_artist.resolve,
            lidarr_snapshot: Callable = library_reconcile.lidarr_snapshot,
            lidarr_root: Callable = library_reconcile.lidarr_music_root,
            proof: Optional[Callable] = None, create_transactions: bool = True,
            name_fetched_at: Optional[Callable[[str], Optional[float]]] = None,
            log: Optional[List[str]] = None, cancel_event: Any = None) -> Dict[str, Any]:
    """Inventory, resolve and plan. Returns the preview (see module doc and
    docs/ARCHITECTURE.md "Artist-folder consolidation"). ``artist_mbid``
    scopes the run to folders whose name carries that MBID (the pilot).
    With ``create_transactions`` each batch is saved as a Preview
    transaction (``operation_id``); nothing in the library changes."""
    log = log if log is not None else []
    ad = _adapter(adapter)
    root = os.path.abspath(root or _cfg_music_root())
    scope = _s(artist_mbid).strip().lower()
    if scope and not canonical_artist._MB_UUID_RE.match(scope):
        raise ConsolidationError("invalid_artist_mbid", "artist_mbid must be a MusicBrainz artist ID")
    if not os.path.isdir(root):
        raise ConsolidationError("music_root_missing", "the music root is not a folder")
    settings = resolver_settings(ad)
    proof = proof or same_audio_proof
    fetched_at = name_fetched_at or _cached_name_fetched_at

    items = ad.get_fields("item", _ITEM_FIELDS)
    if any(not r.get("path") for r in items):
        # Without every path a tracked folder would look untracked.
        raise ConsolidationError("item_paths_unavailable", "Beets did not return every item's path")
    tracked = {_key(r.get("path")): r for r in items if r.get("path")}
    artpaths = {int(a["id"]): _s(a.get("artpath")) for a in ad.get_fields("album", _ALBUM_FIELDS) if a.get("artpath")}

    names, unresolved = [], []
    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        if entry.is_symlink():
            unresolved.append({"path": entry.path, "reason": SYMLINK, "detail": {}})
        elif entry.is_dir(follow_symlinks=False):
            names.append(entry.name)
    groups, unparsed = canonical_artist.group_folders_by_mbid(names)
    if scope:
        groups = {m: v for m, v in groups.items() if m == scope}
        unparsed = []
    lidarr_by_path, lidarr_status, lidarr_unmapped = _lidarr_paths(sorted(groups), lidarr_snapshot, lidarr_root)
    in_flight = _in_flight(_store(store), set(groups)) if create_transactions else {}

    root_key = _key(root) + os.sep
    tracked_tops = {k[len(root_key):].split(os.sep, 1)[0] for k in tracked if k.startswith(root_key)}

    def manager(path: str) -> Tuple[str, bool]:
        beets = os.path.basename(_key(path)) in tracked_tops
        lidarr = _key(path) in lidarr_by_path
        return ("both" if beets and lidarr else "beets" if beets else "lidarr" if lidarr else "none"), beets

    folders: List[Dict[str, Any]] = []
    for name in unparsed:
        path = os.path.join(root, name)
        mgr, beets = manager(path)
        folders.append({"name": name, "path": path, "mbid": None, "manager": mgr, "tracked": beets})
        unresolved.append({"path": path, "reason": NO_FOLDER_MBID, "detail": {"manager": mgr}})

    batches: List[Dict[str, Any]] = []
    for mbid in sorted(groups):
        _check_cancel(cancel_event)
        group_folders = []
        for name in sorted(groups[mbid]):
            path = os.path.join(root, name)
            mgr, beets = manager(path)
            group_folders.append({"name": name, "path": path, "mbid": mbid, "manager": mgr, "tracked": beets})
        folders.extend(group_folders)
        if mbid in lidarr_unmapped:
            # Lidarr manages this artist somewhere Web Manager cannot see:
            # moving any of its folders could move files out from under Lidarr.
            for f in group_folders:
                unresolved.append({"path": f["path"], "reason": LIDARR_PATH_UNMAPPED,
                                   "detail": {"lidarr_path": lidarr_unmapped[mbid]}})
            continue
        if mbid in in_flight:
            for f in group_folders:
                unresolved.append({"path": f["path"], "reason": BATCH_IN_FLIGHT,
                                   "detail": {"operation_id": in_flight[mbid]}})
            continue
        refresh = _name_is_stale(fetched_at, mbid)
        batch = _plan_artist(root, mbid, group_folders, tracked, artpaths, lidarr_by_path, settings,
                             resolve=resolve, proof=proof, unresolved=unresolved, log=log, refresh=refresh,
                             cancel_event=cancel_event)
        if batch and batch["steps"]:
            batches.append(batch)

    _check_cancel(cancel_event)
    report = _report(folders, groups, batches, unresolved)
    if create_transactions:
        report["review_list"] = record_review(root, unresolved, scope)
        st = _store(store)
        for batch in batches:
            batch["operation_id"] = _save_batch(st, root, batch)
        report["superseded"] = _supersede(st, set(groups), {b["operation_id"] for b in batches})
    log.append(f"Artist folders: {report['artist_folders']} ({report['artists_audited']} artist MBIDs audited); "
               f"{len(batches)} artist(s) to consolidate; {report['unresolved']} unresolved.")
    return {"ok": True, "root": root, "scope": {"artist_mbid": scope or None}, "lidarr": lidarr_status or "ok",
            "report": report, "batches": [_public(b) for b in batches], "unresolved": unresolved,
            "folders": folders}


# ---------------------------------------------------------------- review list

REVIEW_FILENAME = "artist_consolidation_review.json"
#: reason -> (what it means, what to do). Unknown codes get a generic line.
_REVIEW_TEXT = {
    NO_FOLDER_MBID: ("The artist folder name carries no Artist MBID.",
                     "Tag the albums with MusicBrainz IDs, then run Clean All again."),
    canonical_artist.MISSING_MBID: ("The album has no Album Artist MBID in its tags or Beets row.",
                                    "Match the album against MusicBrainz, then run Clean All again."),
    canonical_artist.INVALID_MBID: ("The album's Album Artist MBID is not a valid MusicBrainz ID.",
                                    "Re-match the album against MusicBrainz."),
    canonical_artist.CONFLICTING_MBIDS: ("The album's artist MBID fields disagree with each other.",
                                         "Check the album's credits in MusicBrainz and re-match it."),
    canonical_artist.FOLDER_MBID_CONFLICT: ("The album belongs to a different artist than the folder's MBID.",
                                            "Move or re-tag it by hand after checking who the first credited artist is."),
    canonical_artist.MBID_NOT_FOUND: ("MusicBrainz does not know this Artist MBID.",
                                      "Re-match the album; the ID may have been deleted."),
    canonical_artist.MBID_REDIRECTED: ("MusicBrainz merged this artist into another MBID.",
                                       "Re-match the album so its tags carry the current MBID."),
    canonical_artist.MB_NAME_MISSING: ("MusicBrainz returned no name for this artist.", "Try again later."),
    canonical_artist.FOLDER_NAME_TOO_LONG: ("The canonical folder name is longer than Beets allows.",
                                            "Raise max_filename_length or rename by hand."),
    canonical_artist.PROVIDER_UNAVAILABLE: ("MusicBrainz could not be reached.", "Run Clean All again later."),
    canonical_artist.PROVIDER_RATE_LIMITED: ("MusicBrainz rate-limited the lookup.", "Run Clean All again later."),
    canonical_artist.NOT_CACHED: ("The artist name was not cached and was not looked up.", "Run Clean All again."),
    MIXED_ALBUM_IDENTITY: ("The files in this album folder disagree on artist or release group.",
                           "Split or re-match the folder so every file belongs to one release."),
    LIDARR_PATH_DIFFERS: ("Lidarr keeps this artist in a different folder than the canonical one.",
                          "Change the artist's path in Lidarr to the canonical folder, then run Clean All again."),
    BATCH_IN_FLIGHT: ("A consolidation of this artist is being applied, or stopped part-way and needs recovery.",
                      "Open the transaction named in operation_id in History: if it is Running, wait for it; if it is "
                      "Recovery Required, apply it again to finish or roll it back. Then run Clean All again."),
    NAME_REFRESH_FAILED: ("The cached artist name is old and MusicBrainz could not confirm it.",
                          "Run Clean All again when MusicBrainz is reachable."),
    KEEP_IS_DROPPED: ("Two copies of a duplicate would each be kept in place of the other.",
                      "Compare the copies and keep one by hand."),
    LIDARR_PATH_UNMAPPED: ("Lidarr's path for this artist is not under the music root Web Manager sees.",
                           "Check LIDARR_MUSIC_ROOT and the artist's path in Lidarr."),
    LIDARR_OWNED_SOURCE: ("The album sits in a folder Lidarr manages, so it is not moved out of it.",
                          "Change the artist's path in Lidarr, or leave it where it is."),
    ALBUM_FOLDER_RG_MISMATCH: ("The {Release Group} in the folder name does not match the files.",
                               "Re-match the album or fix the folder name."),
    DESTINATION_NAME_TAKEN: ("A different folder with the same name is already in the canonical folder.",
                             "Compare the two folders and merge them by hand."),
    DESTINATION_RG_AMBIGUOUS: ("The canonical folder holds this release group more than once.",
                               "Merge the copies in the canonical folder first."),
    BATCH_RG_DUPLICATE: ("Two source folders hold the same release group.",
                         "Keep one copy; run Clean All again after the other is gone."),
    DUPLICATE_UNPROVEN: ("A copy of this album is already in the canonical folder, but the audio is not proven the same.",
                         "Listen to both, then keep one by hand."),
    DUPLICATE_AMBIGUOUS: ("A track matches more than one file in the canonical copy.", "Compare the copies by hand."),
    BOTH_TRACKED: ("Both copies of a track are in Beets.", "Remove the duplicate album through Beets first."),
    FILE_NAME_COLLISION: ("A file name in the canonical copy is taken by different audio.",
                          "Compare the two files and rename one."),
    LOOSE_AUDIO: ("An audio file sits directly in the artist folder, outside any album.",
                  "Import it or move it into an album folder."),
    SYMLINK: ("A symlink is in the way; links are never followed or moved into.", "Replace the link with a real folder."),
    UNREADABLE: ("A file's tags could not be read.", "Check the file; it may be damaged."),
}
_REVIEW_FALLBACK = ("This folder needs a person to decide.", "Check the folder and run Clean All again.")


def review_path() -> Optional[str]:
    data_dir = os.environ.get("WEB_MANAGER_DATA_DIR", "").strip()
    return os.path.join(data_dir, REVIEW_FILENAME) if data_dir else None


def _row_mbids(root: str, row: Dict[str, Any]) -> List[str]:
    out = []
    rel = os.path.relpath(_s(row.get("path")), root)
    parsed = canonical_artist.parse_folder_name(rel.split(os.sep, 1)[0]) if not rel.startswith("..") else None
    if parsed:
        out.append(parsed[1])
    detail_mbid = _s((row.get("detail") or {}).get("mbid")).lower()
    if detail_mbid and detail_mbid not in out:
        out.append(detail_mbid)
    return out


def load_review(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """The persisted review list (read-only view; empty when none)."""
    path = path or review_path()
    rows = load_json_object(Path(path)).get("entries") if path else None
    return rows if isinstance(rows, list) else []


def record_review(root: str, unresolved: List[Dict[str, Any]], scope: str = "",
                  path: Optional[str] = None, now: Optional[float] = None) -> str:
    """Persist what the preview could not resolve, deduped by path+reason.
    A full run (no scope) rewrites the list; a scoped run replaces only the
    entries of that MBID. first_seen survives while the entry keeps recurring.
    Returns "saved", "unavailable" (no data dir) or "write_failed"; a failure
    never stops the preview."""
    path = path or review_path()
    if not path:
        return "unavailable"
    now = int(now if now is not None else time.time())
    old = {(e.get("path"), e.get("reason")): e for e in load_review(path) if isinstance(e, dict)}
    fresh: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in unresolved:
        key = (_s(row.get("path")), _s(row.get("reason")))
        if key in fresh:
            continue
        text, step = _REVIEW_TEXT.get(key[1], _REVIEW_FALLBACK)
        fresh[key] = {"path": key[0], "artist_mbids": _row_mbids(root, row), "reason": key[1],
                      "reason_text": text, "next_step": step,
                      "first_seen": int((old.get(key) or {}).get("first_seen") or now), "last_seen": now}
        if (row.get("detail") or {}).get("operation_id"):  # the transaction the next step refers to
            fresh[key]["operation_id"] = _s(row["detail"]["operation_id"])
    if scope:
        kept = {k: e for k, e in old.items() if scope not in (e.get("artist_mbids") or [])}
        kept.update(fresh)
        fresh = kept
    entries = sorted(fresh.values(), key=lambda e: (e["path"], e["reason"]))
    try:
        atomic_write_json(Path(path), {"version": 1, "updated_at": now, "entries": entries}, ensure_ascii=False)
    except OSError:
        return "write_failed"
    return "saved"


def _public(batch: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in batch.items() if k != "steps"} | {"step_count": len(batch["steps"])}


def _report(folders, groups, batches, unresolved) -> Dict[str, Any]:
    dup = [f for f in folders if f["mbid"] and len(groups.get(f["mbid"]) or []) > 1]
    moves = [m for b in batches for m in b["moves"]]
    col = [c for b in batches for c in b["collisions"]]
    return {
        "artist_folders": len(folders),
        "artists_audited": len(groups),
        "managers": {k: sum(1 for f in folders if f["manager"] == k) for k in ("beets", "lidarr", "both", "none")},
        "duplicate_folders": {"total": len(dup), "tracked": sum(1 for f in dup if f["tracked"]),
                              "untracked": sum(1 for f in dup if not f["tracked"])},
        "artists_to_consolidate": len(batches),
        "album_moves": len(moves),
        "files_to_move": sum(m["files"] for m in moves),
        "db_records_to_correct": sum(m["tracked_files"] for m in moves),
        "folders_to_remove": sum(len(b["folders_removed"]) for b in batches),
        "collisions": {"quarantine": sum(1 for c in col if c["action"] == "quarantine"),
                       "move_beside": sum(1 for c in col if c["action"] == "move_beside"),
                       "review": sum(1 for b in batches for r in b["review"] if r.get("collision"))},
        "leftovers": sum(len(b["leftovers"]) for b in batches),
        "unresolved": len(unresolved),
    }


def _cached_name_fetched_at(mbid: str) -> Optional[float]:
    try:
        entry = canonical_artist.default_cache().get(mbid)
    except Exception:
        return None
    return float(entry.get("fetched_at") or 0) if entry else None


def _name_is_stale(fetched_at: Callable[[str], Optional[float]], mbid: str) -> bool:
    """Refresh from MusicBrainz only when the cached name is old. A miss
    needs no refresh flag: resolve() looks a missing name up anyway."""
    when = fetched_at(mbid)
    return when is not None and time.time() - when > NAME_REFRESH_SECONDS


def _supersede(st: TransactionStore, mbids: set, keep: set) -> List[str]:
    """Cancel older Preview batches for the artists this preview audited, so
    only the newest plan for an artist can be applied."""
    out: List[str] = []
    offset = 0
    while True:
        rows, total = st.list(offset=offset, limit=500, status="Preview", operation="Merge Artist")
        for row in rows:
            if row["id"] in keep:
                continue
            try:
                meta = st.get(row["id"]).get("metadata") or {}
            except KeyError:
                continue
            if meta.get("mutation_family") == FAMILY and _s(meta.get("mbid")).lower() in mbids:
                if st.transition(row["id"], "Preview", "Cancelled", metadata={"superseded": True},
                                 append_logs=["Superseded by a newer preview; apply the newest one."]):
                    out.append(row["id"])
        offset += len(rows)
        if not rows or offset >= total:
            return out


def _in_flight(st: TransactionStore, mbids: set) -> Dict[str, str]:
    """{mbid: operation id} of batches that may be moving files right now."""
    out: Dict[str, str] = {}
    for status in _IN_FLIGHT:
        offset = 0
        while True:
            rows, total = st.list(offset=offset, limit=500, status=status, operation="Merge Artist")
            for row in rows:
                try:
                    meta = st.get(row["id"]).get("metadata") or {}
                except KeyError:
                    continue
                mbid = _s(meta.get("mbid")).lower()
                if meta.get("mutation_family") == FAMILY and mbid in mbids:
                    out.setdefault(mbid, row["id"])
            offset += len(rows)
            if not rows or offset >= total:
                break
    return out


def _kept_copy_is_dropped(steps: List[Dict[str, Any]]) -> bool:
    """True when a copy one step keeps is a copy another step quarantines."""
    drops = {_key(s.get("path") or s.get("source")) for s in steps if s["op"] in ("quarantine", "repoint")}
    keeps = {_key(s.get("kept") or s.get("target")) for s in steps if s["op"] in ("quarantine", "repoint")}
    return bool(drops & keeps)


def _audio_info(path: str, tracked: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Format and bitrate, for the person comparing two copies."""
    row = tracked.get(_key(path))
    try:
        tags = row if row else _read_tags(path)
    except Exception:
        return {"format": "", "bitrate": 0}
    return {"format": _s(tags.get("format")), "bitrate": int(tags.get("bitrate") or 0)}


def _check_cancel(cancel_event: Any) -> None:
    """Stop a preview at the next artist or album folder. Raised before
    anything is saved, superseded or written to the review list."""
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("cancelled")


def _plan_artist(root, mbid, group_folders, tracked, artpaths, lidarr_by_path, settings, *,
                 resolve, proof, unresolved, log, refresh=False, cancel_event=None) -> Optional[Dict[str, Any]]:
    """One batch for one artist MBID (all its folders)."""
    first = [refresh]
    resolved_name: Dict[str, str] = {}
    review: List[Dict[str, Any]] = []
    albums: List[Tuple[Dict[str, Any], str, Dict[str, Any]]] = []  # (folder, album dir, identity)
    loose: List[Tuple[Dict[str, Any], str]] = []                    # artist-level files and no-audio dirs
    blocked = ""                                                     # a failed name refresh stops the artist

    def flag(path, reason, detail=None, **extra):
        row = {"path": path, "reason": reason, "detail": detail or {}, **extra}
        review.append(row)
        unresolved.append(row)

    for folder in group_folders:
        for entry in sorted(os.scandir(folder["path"]), key=lambda e: e.name):
            if entry.is_symlink():
                flag(entry.path, SYMLINK)
                continue
            if not entry.is_dir(follow_symlinks=False):
                if _is_audio(entry.name):
                    flag(entry.path, LOOSE_AUDIO)
                else:
                    loose.append((folder, entry.path))
                continue
            _check_cancel(cancel_event)
            try:
                files, _dirs = _walk_files(entry.path)
            except ConsolidationError as exc:
                flag(entry.path, exc.code)
                continue
            ident = _album_identity(entry.path, files, tracked, cancel_event=cancel_event)
            if blocked and not ident.get("review"):
                flag(entry.path, NAME_REFRESH_FAILED, {"reason": blocked}, retryable=True)
                continue
            if ident.get("review") == NO_AUDIO:
                loose.append((folder, entry.path))
                continue
            if ident.get("review"):
                flag(entry.path, ident["review"], ident.get("detail"))
                continue
            asked_refresh = first[0]
            res = resolve(ident["mb_albumartistids"], ident["albumartist"], mb_albumartistid=ident["mb_albumartistid"],
                          folder_mbid=mbid, refresh=asked_refresh, **settings)
            if asked_refresh and isinstance(res, canonical_artist.NeedsReview) and res.retryable:
                # The stale name could not be re-checked: plan nothing for this
                # artist rather than build folders from a name that may be old.
                blocked = res.reason
            if isinstance(res, canonical_artist.Resolved) or res.reason not in _NO_LOOKUP_REASONS:
                first[0] = False  # MusicBrainz was asked (or the cache answered): refresh at most once per MBID
            if isinstance(res, canonical_artist.NeedsReview):
                flag(entry.path, res.reason, dict(res.detail), retryable=res.retryable)
                continue
            resolved_name[res.mbid] = res.folder_name
            if os.path.basename(folder["path"]) != res.folder_name:
                albums.append((folder, entry.path, {**ident, "resolved": res}))

    if blocked or not albums or not resolved_name:
        return None
    dest_name = resolved_name[mbid]
    dest = os.path.join(root, dest_name)
    canonical_name = albums[0][2]["resolved"].canonical_name
    batch = {"mbid": mbid, "canonical_name": canonical_name, "canonical_folder": dest,
             "canonical_folder_exists": os.path.isdir(dest),
             "folders": group_folders, "moves": [], "collisions": [], "review": review, "leftovers": [],
             "folders_removed": [], "lidarr_artist_path": "", "steps": []}
    owner = lidarr_by_path.get(_key(dest))
    if owner and _s(owner.get("mbid")).lower() != mbid:
        for _f, path, _i in albums:
            flag(path, LIDARR_PATH_DIFFERS, {"lidarr_path": _key(dest), "lidarr_mbid": owner.get("mbid"),
                                             "canonical_folder": dest})
        return batch
    lid = [row for k, row in lidarr_by_path.items() if _s(row.get("mbid")).lower() == mbid]
    if lid:
        lid_wm = next(k for k, row in lidarr_by_path.items() if row is lid[0])
        batch["lidarr_artist_path"] = lid_wm
        if lid_wm != _key(dest):
            for _f, path, _i in albums:
                flag(path, LIDARR_PATH_DIFFERS, {"lidarr_path": lid_wm, "canonical_folder": dest})
            batch["moves"] = []
            return batch
    if os.path.islink(dest) or (os.path.lexists(dest) and not os.path.isdir(dest)):
        # Never move into a link (it could point anywhere) or onto a file.
        for _f, path, _i in albums:
            flag(path, SYMLINK, {"canonical_folder": dest})
        batch["moves"] = []
        return batch
    steps = batch["steps"]
    if not os.path.isdir(dest):
        steps.append({"op": "create_dir", "path": dest})
    dest_rgs: Dict[str, List[str]] = {}
    if os.path.isdir(dest):
        for entry in os.scandir(dest):
            _check_cancel(cancel_event)
            if entry.is_dir(follow_symlinks=False):
                dest_rgs.setdefault(_folder_rg(entry.path, tracked), []).append(entry.path)
    planned_rgs: Dict[str, str] = {}
    moved_out: Dict[str, set] = {}

    for folder, album_dir, ident in albums:
        _check_cancel(cancel_event)
        if _key(folder["path"]) in lidarr_by_path:
            flag(album_dir, LIDARR_OWNED_SOURCE, {"folder": folder["path"]})
            continue
        rg = ident["rg"]
        suffix = _RG_SUFFIX_RE.search(os.path.basename(album_dir))
        if suffix and rg and suffix.group(1).lower() != rg:
            flag(album_dir, ALBUM_FOLDER_RG_MISMATCH, {"folder_rg": suffix.group(1).lower(), "album_rg": rg})
            continue
        if rg and rg in planned_rgs:
            flag(album_dir, BATCH_RG_DUPLICATE, {"rg": rg, "other": planned_rgs[rg]}, collision=True)
            continue
        existing = [p for p in dest_rgs.get(rg, [])] if rg else []
        target_new = os.path.join(dest, os.path.basename(album_dir))
        if len(existing) > 1:
            flag(album_dir, DESTINATION_RG_AMBIGUOUS, {"rg": rg, "existing": existing}, collision=True)
            continue
        if existing:
            planned = _plan_collision(album_dir, existing[0], ident, tracked, artpaths, proof,
                                      cancel_event=cancel_event)
            if planned.get("review"):
                flag(album_dir, planned["review"], planned.get("detail"), collision=True)
                continue
        else:
            if os.path.islink(target_new):
                flag(album_dir, SYMLINK, {"existing": target_new})
                continue
            if os.path.lexists(target_new):
                flag(album_dir, DESTINATION_NAME_TAKEN, {"existing": target_new}, collision=True)
                continue
            planned = _plan_new(album_dir, target_new, ident, tracked, artpaths, cancel_event=cancel_event)
        if rg:
            planned_rgs[rg] = album_dir
        steps.extend(planned["steps"])
        batch["collisions"].extend(planned.get("collisions") or [])
        batch["leftovers"].extend(planned.get("leftovers") or [])
        moved_out.setdefault(folder["path"], set())
        if not planned.get("leftovers"):  # the album folder itself goes away
            moved_out[folder["path"]].add(_key(album_dir))
        batch["moves"].append({
            "source": album_dir, "destination": planned["destination"], "mbid": mbid,
            "verified_mbid": ident["resolved"].mbid, "manager": folder["manager"],
            "tracked": any(a["tracked"] for a in ident["audio"]),
            "tracked_files": sum(1 for a in ident["audio"] if a["tracked"]),
            "files": planned["file_count"], "audio_files": len(ident["audio"]),
            "albums": sorted({a["album_id"] for a in ident["audio"] if a["album_id"]}),
            "release_group": rg, "collision": planned.get("collision")})

    # Artist-level files/no-audio folders, then the now-empty source folders.
    for folder in group_folders:
        fpath = folder["path"]
        if _key(fpath) == _key(dest) or fpath not in moved_out:
            continue
        children = {_key(e.path) for e in os.scandir(fpath)}
        remaining = children - moved_out[fpath]
        for owner, extra in loose:
            if owner is not folder:
                continue
            target = os.path.join(dest, os.path.basename(extra))
            if os.path.isdir(extra):
                try:
                    files, _ = _walk_files(extra)
                except ConsolidationError:
                    continue
                if not files:
                    steps.append({"op": "remove_empty_dir", "path": extra})
                    remaining.discard(_key(extra))
                elif not os.path.lexists(target) and not any(_key(f) in tracked for f in files):
                    steps.append({"op": "rename_dir", "source": extra, "target": target})
                    remaining.discard(_key(extra))
                continue
            plan = _plan_extra_file(extra, target)
            if plan:
                steps.append(plan)
                remaining.discard(_key(extra))
        if remaining:
            batch["leftovers"].extend({"path": p, "reason": "kept_in_source_folder"} for p in sorted(remaining))
        else:
            steps.append({"op": "remove_empty_dir", "path": fpath})
            batch["folders_removed"].append(fpath)
    if _kept_copy_is_dropped(steps):
        for move in batch["moves"]:
            flag(move["source"], KEEP_IS_DROPPED, {}, collision=True)
        batch["moves"] = []
    if not batch["moves"]:
        batch["steps"] = []
    log.append(f"{canonical_name} ({mbid}): {len(batch['moves'])} album move(s), "
               f"{len(batch['review'])} for review.")
    return batch


def _plan_extra_file(path: str, target: str) -> Optional[Dict[str, Any]]:
    """A non-audio file (artwork, NFO, log): moved when the name is free,
    quarantined when the destination already has the same bytes, else kept."""
    if not os.path.lexists(target):
        st = os.stat(path)
        return {"op": "move_untracked", "source": path, "target": target, "size": st.st_size}
    if os.path.isfile(target) and not os.path.islink(target) and _sha256(path) == _sha256(target):
        sha = _sha256(path)
        return {"op": "quarantine", "path": path, "sha256": sha, "kept": target, "kept_sha256": sha,
                "proof": "bytes"}
    return None


def _art_step(album_ids: Iterable[int], artpaths: Dict[int, str], old: str, new: str) -> List[Dict[str, Any]]:
    return [{"op": "set_artpath", "album_id": aid, "old": old, "new": new}
            for aid in sorted(set(album_ids)) if _key(artpaths.get(aid, "")) == _key(old)]


def _plan_new(album_dir, target, ident, tracked, artpaths, cancel_event=None) -> Dict[str, Any]:
    files, dirs = _walk_files(album_dir)
    album_ids = [a["album_id"] for a in ident["audio"] if a["album_id"]]
    if not any(_key(f) in tracked for f in files):
        return {"destination": target, "file_count": len(files),
                "steps": [{"op": "rename_dir", "source": album_dir, "target": target, "files": files}]}
    steps: List[Dict[str, Any]] = [{"op": "create_dir", "path": target}]
    steps += [{"op": "create_dir", "path": os.path.join(target, os.path.relpath(d, album_dir))}
              for d in sorted(dirs, key=lambda d: (d.count(os.sep), d))]
    for f in files:
        _check_cancel(cancel_event)  # before each file's hash
        dst = os.path.join(target, os.path.relpath(f, album_dir))
        row = tracked.get(_key(f))
        if row:
            steps.append({"op": "move_tracked", "item_id": int(row["id"]), "source": f, "target": dst,
                          "sha256": _sha256(f)})
        else:
            steps.append({"op": "move_untracked", "source": f, "target": dst, "size": os.path.getsize(f)})
            steps += _art_step(album_ids, artpaths, f, dst)
    steps += [{"op": "remove_empty_dir", "path": d} for d in dirs] + [{"op": "remove_empty_dir", "path": album_dir}]
    return {"destination": target, "file_count": len(files), "steps": steps}


def _plan_collision(album_dir, existing, ident, tracked, artpaths, proof, cancel_event=None) -> Dict[str, Any]:
    """The destination already holds this release group. Per file: the same
    audio (bytes or AcoustID proof) is quarantined (a tracked duplicate's row
    is re-pointed at the existing file first); a track the destination lacks
    moves in beside it; anything else sends the whole album to review."""
    files, dirs = _walk_files(album_dir)
    try:
        dest_files, _ = _walk_files(existing)
    except ConsolidationError as exc:
        return {"review": exc.code}
    dest_audio = []
    for f in dest_files:
        if _is_audio(f):
            _check_cancel(cancel_event)
            row = tracked.get(_key(f))
            try:
                tags = dict(row) if row else _read_tags(f)
            except Exception:
                return {"review": UNREADABLE, "detail": {"path": f}}
            dest_audio.append({"path": f, "tracked": bool(row), "mb_trackid": _s(tags.get("mb_trackid")).lower(),
                               "disc": int(tags.get("disc") or 1), "track": int(tags.get("track") or 0)})
    by_path = {_key(a["path"]): a for a in ident["audio"]}
    album_ids = [a["album_id"] for a in ident["audio"] if a["album_id"]]
    steps: List[Dict[str, Any]] = []
    collisions: List[Dict[str, Any]] = []
    leftovers: List[Dict[str, Any]] = []
    new_dirs = set()
    for f in files:
        _check_cancel(cancel_event)  # before each file's hash
        dst = os.path.join(existing, os.path.relpath(f, album_dir))
        src = by_path.get(_key(f))
        if src is None:  # non-audio
            plan = _plan_extra_file(f, dst)
            if plan is None:
                leftovers.append({"path": f, "reason": "artwork_name_collision", "existing": dst})
                continue
            if plan["op"] == "move_untracked" and not os.path.isdir(os.path.dirname(dst)):
                new_dirs.add(os.path.dirname(dst))
            steps.append(plan)
            steps += _art_step(album_ids, artpaths, f, dst)
            continue
        cands = [d for d in dest_audio if (src["mb_trackid"] and d["mb_trackid"] == src["mb_trackid"])
                 or (not (src["mb_trackid"] and d["mb_trackid"]) and (d["disc"], d["track"]) == (src["disc"], src["track"]))]
        if len(cands) > 1:
            return {"review": DUPLICATE_AMBIGUOUS, "detail": {"path": f, "candidates": [c["path"] for c in cands]}}
        if not cands:
            if os.path.lexists(dst):
                return {"review": FILE_NAME_COLLISION, "detail": {"path": f, "existing": dst}}
            if not os.path.isdir(os.path.dirname(dst)):
                new_dirs.add(os.path.dirname(dst))
            if src["tracked"]:
                steps.append({"op": "move_tracked", "item_id": src["item_id"], "source": f, "target": dst,
                              "sha256": _sha256(f)})
            else:
                steps.append({"op": "move_untracked", "source": f, "target": dst, "size": os.path.getsize(f)})
            collisions.append({"path": f, "existing": None, "action": "move_beside", "destination": dst})
            continue
        keep = cands[0]
        if src["tracked"] and keep["tracked"]:
            return {"review": BOTH_TRACKED, "detail": {"path": f, "existing": keep["path"]}}
        sha, keep_sha = _sha256(f), _sha256(keep["path"])
        if sha != keep_sha:
            _check_cancel(cancel_event)  # before the (AcoustID) proof
        evidence = {"proven": True, "kind": "bytes"} if sha == keep_sha else proof(f, keep["path"], src["mb_trackid"])
        if not evidence.get("proven"):
            return {"review": DUPLICATE_UNPROVEN, "detail": {"path": f, "existing": keep["path"],
                                                             "reason": evidence.get("reason", "")}}
        if src["tracked"]:
            steps.append({"op": "repoint", "item_id": src["item_id"], "source": f, "sha256": sha,
                          "target": keep["path"], "target_sha256": keep_sha, "proof": evidence.get("kind")})
        else:
            steps.append({"op": "quarantine", "path": f, "sha256": sha, "kept": keep["path"],
                          "kept_sha256": keep_sha, "proof": evidence.get("kind")})
        collisions.append({"path": f, "existing": keep["path"], "action": "quarantine",
                           "proof": evidence.get("kind"), "tracked": src["tracked"],
                           "copy": _audio_info(f, tracked), "kept_copy": _audio_info(keep["path"], tracked)})
    pre = [{"op": "create_dir", "path": d} for d in sorted(new_dirs, key=lambda d: (d.count(os.sep), d))]
    tail = [] if leftovers else ([{"op": "remove_empty_dir", "path": d} for d in dirs]
                                 + [{"op": "remove_empty_dir", "path": album_dir}])
    return {"destination": existing, "file_count": len(files), "steps": pre + steps + tail,
            "collisions": collisions, "leftovers": leftovers,
            "collision": {"existing": existing, "rg": ident["rg"]}}


def same_audio_proof(drop: str, keep: str, recording_id: str = "") -> Dict[str, Any]:
    """AcoustID proof that two files are the same recording (the same rule
    duplicate cleanup uses: both CONFIRMED for one recording)."""
    from backend.acoustid_service import same_recording_proof
    try:
        res = same_recording_proof(drop, keep, recording_id)
    except Exception:
        return {"proven": False, "kind": "acoustid", "reason": "fingerprint_unavailable"}
    return {"proven": bool(res.get("proven")), "kind": "acoustid", "reason": _s(res.get("reason")),
            "recording_id": _s(res.get("recording_id"))}


def _save_batch(st: TransactionStore, root: str, batch: Dict[str, Any]) -> str:
    keys = sorted({f"artist-folder:{_key(f['path'])}" for f in batch["folders"]} | {f"artist-folder:{_key(batch['canonical_folder'])}"})
    tx = st.create(
        operation_type="Merge Artist", status="Preview", source="clean_all_artist_consolidation",
        summary=(f"Consolidate {len(batch['moves'])} album folder(s) into "
                 f"{os.path.basename(batch['canonical_folder'])}"),
        changes=[{"source": m["source"], "destination": m["destination"], "tracked": m["tracked"],
                  "files": m["files"]} for m in batch["moves"]],
        rollback_available=False,
        metadata={"mutation_family": FAMILY, "root": root, "mbid": batch["mbid"], "steps": batch["steps"],
                  "preview": _public(batch), "resource_keys": keys, "done": [], "batch_state": {}},
    )
    return tx["id"]


# ---------------------------------------------------------------- apply

def _moves_map(steps: List[Dict[str, Any]], done: Iterable[int]) -> Dict[str, str]:
    """{old audio path: new path} for Plex, from the steps that ran."""
    out: Dict[str, str] = {}
    for i in done:
        s = steps[i]
        if s["op"] in ("move_tracked", "move_untracked") and _is_audio(s["source"]):
            out[s["source"]] = s["target"]
        elif s["op"] == "rename_dir":
            for f in s.get("files") or []:
                if _is_audio(f):
                    out[f] = os.path.join(s["target"], os.path.relpath(f, s["source"]))
        elif s["op"] == "repoint" or (s["op"] == "quarantine" and _is_audio(s["path"])):
            out[s.get("source") or s["path"]] = s.get("target") or s["kept"]
    return out


def _source_folders(steps: List[Dict[str, Any]]) -> List[str]:
    """Source album and artist folders the batch empties or moves from."""
    out = set()
    for s in steps:
        if s["op"] == "remove_empty_dir":
            out.add(s["path"])
        elif s["op"] in ("rename_dir", "move_tracked", "move_untracked", "repoint"):
            out.add(os.path.dirname(s["source"]))
            if s["op"] == "rename_dir":
                out.add(s["source"])
    return sorted(out)


def _step_key(operation_id: str, phase: str, index: int) -> str:
    return f"{operation_id}:{phase}:{index}"


def _call_folder(ad, key: str, op: str, **paths: str) -> Optional[str]:
    from backend.transaction_engine import _folder_step
    return _folder_step(ad, key, op, **paths)


def _ok(res: Any) -> bool:
    return isinstance(res, dict) and (res.get("success") is True or res.get("status") == "succeeded")


def _run_step(ad, key: str, step: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:
    """Run one step inside Beets. (error or None, result to record)."""
    op = step["op"]
    try:
        if op == "create_dir":
            return _call_folder(ad, key, "create_dir", path=step["path"]), {}
        if op == "remove_empty_dir":
            if not os.path.isdir(step["path"]):
                return None, {"already": True}
            return _call_folder(ad, key, "remove_empty_dir", path=step["path"]), {}
        if op in ("rename_dir", "move_untracked"):
            if not os.path.lexists(step["source"]) and os.path.lexists(step["target"]):
                return None, {"already": True}  # a resumed step that landed before the crash
            if op == "move_untracked" and os.path.getsize(step["source"]) != step.get("size", -1):
                return "SOURCE_CHANGED", {}
            return _call_folder(ad, key, "rename_dir" if op == "rename_dir" else "move_file",
                                source=step["source"], target=step["target"]), {}
        if op == "move_tracked":
            res = ad.restore_item_paths([{"id": step["item_id"], "path": step["target"], "sha256": step["sha256"]}],
                                        idempotency_key=key)
            if not _ok(res) or (res or {}).get("failed"):
                return "MOVE_FAILED", {}
            live = ad.get_item(int(step["item_id"])) or {}
            if _key(live.get("path")) != _key(step["target"]):
                return "ROW_NOT_UPDATED", {}
            return None, {}
        if op == "repoint":
            res = ad.untracked_repoint(step["item_id"], step["source"], step["sha256"], step["target"],
                                       step["target_sha256"], idempotency_key=key)
            if not _ok(res):
                return "REPOINT_FAILED", {}
            return None, {"record_id": res.get("record_id")}
        if op == "quarantine":
            entry = {"path": step["path"], "sha256": step["sha256"]}
            if step.get("kept_sha256"):  # the plugin checks the kept copy is still there, unchanged
                entry.update(keep_path=step["kept"], keep_sha256=step["kept_sha256"])
            res = ad.untracked_quarantine([entry], idempotency_key=key)
            if not _ok(res):
                return "QUARANTINE_FAILED", {}
            return None, {"record_id": res.get("record_id")}
        if op == "set_artpath":
            res = ad.modify({"artpath": step["new"]}, album_ids=[int(step["album_id"])], write=False, move=False)
            if not _ok(res) or int((res or {}).get("modified_albums") or 0) != 1:
                return "ARTPATH_NOT_SET", {}
            return None, {}
    except Exception as exc:
        return _s(getattr(exc, "error_code", "") or type(exc).__name__), {}
    return "UNKNOWN_STEP", {}


def _reconcile(tx_meta: Dict[str, Any], moves: Dict[str, str], *, lidarr_rescan: Callable, plex_rescan: Callable,
               plex_snapshot: Callable) -> Dict[str, Any]:
    """Lidarr rescan + Plex partial scan for one batch; ``ok`` False stops the run.
    Each integration is skipped only when it is not configured."""
    state = tx_meta.get("batch_state") or {}
    steps = tx_meta.get("steps") or []
    out: Dict[str, Any] = {"ok": True, "stops": []}
    lid_before = state.get("lidarr_before") or {}
    if lid_before.get("outcome") in SKIPPED_OUTCOMES:
        out["lidarr"] = {"skipped": "not_configured"}
    else:
        res = lidarr_rescan([tx_meta.get("mbid")], before=lid_before, extra_folders=_source_folders(steps))
        out["lidarr"] = res
        if not res.get("ok"):
            out["stops"].append({"integration": "lidarr", "outcome": res.get("outcome"), "error": res.get("error")})
    plex_before = state.get("plex_before") or {}
    if plex_before.get("outcome") in SKIPPED_OUTCOMES:
        out["plex"] = {"skipped": "not_configured"}
    elif moves:
        res = plex_rescan(moves, before=plex_before)
        if res.get("ok") and res.get("stale_old_paths"):
            res = plex_rescan(moves, before=plex_before)  # one re-check: Plex may drop the old path late
            res["rechecked"] = True
        out["plex"] = res
        if not res.get("ok"):
            out["stops"].append({"integration": "plex", "outcome": res.get("outcome"), "error": res.get("error")})
        elif res.get("stale_old_paths"):
            out["stops"].append({"integration": "plex", "outcome": "stale_old_paths",
                                 "error": f"Plex still lists {len(res['stale_old_paths'])} old path(s) after a re-check"})
    else:
        out["plex"] = {"skipped": "no_audio_moved"}
    out["ok"] = not out["stops"]
    return out


def apply_batch(operation_id: str, *, adapter: Any = None, store: Optional[TransactionStore] = None,
                lidarr_snapshot: Callable = library_reconcile.lidarr_snapshot,
                lidarr_rescan: Callable = library_reconcile.rescan_artists,
                plex_snapshot: Callable = library_reconcile.plex_snapshot,
                plex_rescan: Callable = library_reconcile.plex_rescan_folders,
                progress: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Run (or resume) one batch. The transaction is the checkpoint: the
    snapshots, every finished step and the reconcile result are stored in
    it as they happen."""
    if not _TRANSACTION_ID_RE.match(_s(operation_id)):
        return {"ok": False, "code": "invalid_id", "operation_id": operation_id}
    st, ad = _store(store), _adapter(adapter)
    note = progress or (lambda _m: None)
    with _get_apply_lock(operation_id):
        try:
            tx = st.get(operation_id)
        except KeyError:
            return {"ok": False, "code": "not_found", "operation_id": operation_id}
        meta = tx.get("metadata") or {}
        if meta.get("mutation_family") != FAMILY:
            return {"ok": False, "code": "family_mismatch", "operation_id": operation_id}
        status = tx.get("status")
        state = dict(meta.get("batch_state") or {})
        if meta.get("rollback_started"):
            # A rollback began (and may have been cut short): only finishing
            # the rollback is safe, never running the moves again.
            return {"ok": False, "code": "rollback_in_progress", "operation_id": operation_id, "status": status,
                    "error": "This consolidation is being rolled back; roll it back again to finish."}
        if meta.get("superseded"):
            return {"ok": False, "code": "superseded", "operation_id": operation_id, "status": status,
                    "error": "A newer preview replaced this one; apply the newest preview."}
        if status == "Completed" and state.get("phase") == "done":
            return {"ok": True, "operation_id": operation_id, "status": status, "idempotent": True,
                    "reconcile": state.get("reconcile")}
        if status == "Preview":
            if st.transition(operation_id, "Preview", "Approved", append_logs=["Approved by the apply request."]) is None:
                return {"ok": False, "code": "not_applicable", "operation_id": operation_id,
                        "error": "The preview changed (superseded or cancelled) before it could be approved."}
            status = "Approved"
        if status not in ("Approved", "Running", "Recovery Required", "Completed"):
            return {"ok": False, "code": "not_applicable", "operation_id": operation_id, "status": status,
                    "error": f"A {status} consolidation cannot be applied."}
        steps = meta.get("steps") or []
        with _lock_resources(meta.get("resource_keys") or []):
            if not state.get("phase"):
                folders = sorted({os.path.dirname(p) for p in _moves_map(steps, range(len(steps)))})
                state = {"phase": "snapshotted", "lidarr_before": lidarr_snapshot([meta.get("mbid")]),
                         "plex_before": plex_snapshot(folders), "plex_folders": folders}
                st.update(operation_id, metadata={"batch_state": state})
                for name in ("lidarr_before", "plex_before"):
                    snap = state[name]
                    if not snap.get("ok") and snap.get("outcome") not in SKIPPED_OUTCOMES:
                        # Nothing moved: back to Preview, so the plan is neither stuck
                        # Approved nor in the way of a newer preview.
                        log_line = f"Stopped before any move: {name} {snap.get('outcome')}; back to Preview."
                        if status != "Approved" or st.transition(
                                operation_id, "Approved", "Preview", metadata={"batch_state": {}},
                                append_logs=[log_line]) is None:
                            st.update(operation_id, metadata={"batch_state": {**state, "phase": ""}},
                                      append_logs=[log_line])
                        return {"ok": False, "code": "snapshot_failed", "operation_id": operation_id,
                                "integration": name.split("_")[0], "outcome": snap.get("outcome"),
                                "error": snap.get("error"), "mutated": False}
            done = list(meta.get("done") or [])
            if state.get("phase") == "snapshotted":
                if status != "Running":
                    st.update(operation_id, status="Running", metadata={"mutation_started": True})
                results = dict(meta.get("step_results") or {})
                for index, step in enumerate(steps):
                    if index in done:
                        continue
                    note(f"step {index + 1}/{len(steps)}: {step['op']}")
                    err, res = _run_step(ad, _step_key(operation_id, "apply", index), step)
                    if err:
                        st.update(operation_id, status="Failed",
                                  rollback={"available": bool(done), "reason": "Roll back to undo the recorded steps."},
                                  append_logs=[f"Step {index + 1} ({step['op']}) failed: {err}"])
                        return {"ok": False, "code": "step_failed", "operation_id": operation_id, "step": index,
                                "op": step["op"], "error_code": err, "mutated": bool(done), "status": "Failed"}
                    done.append(index)
                    if res:
                        results[str(index)] = res
                    st.update(operation_id, metadata={"done": done, "step_results": results,
                                                      "engine_result": {"done": len(done)}})
                state["phase"] = "moved"
                st.update(operation_id, status="Completed", metadata={"batch_state": state, "completed_at": _now()},
                          rollback={"available": True, "reason": ""},
                          append_logs=[f"All {len(steps)} step(s) done."])
            moves = _moves_map(steps, done)
            rec = _reconcile({**meta, "batch_state": state}, moves, lidarr_rescan=lidarr_rescan,
                             plex_rescan=plex_rescan, plex_snapshot=plex_snapshot)
            state.update(phase="done" if rec["ok"] else "reconcile_failed", reconcile=rec)
            st.update(operation_id, metadata={"batch_state": state},
                      append_logs=["Lidarr and Plex verified." if rec["ok"] else
                                   "Stopped: " + "; ".join(f"{s['integration']} {s['outcome']}" for s in rec["stops"])])
            return {"ok": rec["ok"], "operation_id": operation_id, "status": "Completed", "mutated": bool(done),
                    "steps_done": len(done), "reconcile": rec,
                    "code": "" if rec["ok"] else "reconcile_failed", "stops": rec["stops"]}


def apply_batches(operation_ids: List[str], log: List[str], cancel_event: Any = None,
                  update_state: Optional[Callable] = None, **kw: Any) -> Dict[str, Any]:
    """The job body: batches in order; the first that is not ``ok`` stops the run."""
    results = []
    for n, op in enumerate(operation_ids, 1):
        if cancel_event is not None and cancel_event.is_set():
            log.append("Cancelled before the next batch.")
            break
        if update_state:
            update_state({"current_task": f"Batch {n}/{len(operation_ids)}", "total_count": len(operation_ids),
                          "scanned_count": n - 1})
        res = apply_batch(op, progress=lambda m: None, **kw)
        results.append(res)
        log.append(f"Batch {n}/{len(operation_ids)} {op}: {'ok' if res.get('ok') else 'STOPPED: ' + _s(res.get('code'))}")
        for stop in res.get("stops") or []:
            log.append(f"  {stop['integration']}: {stop['outcome']} - {stop.get('error') or ''}")
        if not res.get("ok"):
            break
    return {"ok": all(r.get("ok") for r in results) and len(results) == len(operation_ids),
            "batches": results, "stopped": next((r for r in results if not r.get("ok")), None)}


# ---------------------------------------------------------------- rollback

def _undo_step(ad, key: str, step: Dict[str, Any], result: Dict[str, Any]) -> Optional[str]:
    op = step["op"]
    try:
        if op == "create_dir":
            if not os.path.isdir(step["path"]):
                return None
            return _call_folder(ad, key, "remove_empty_dir", path=step["path"])
        if op == "remove_empty_dir":
            return None if os.path.isdir(step["path"]) else _call_folder(ad, key, "create_dir", path=step["path"])
        if op in ("rename_dir", "move_untracked"):
            if os.path.lexists(step["source"]) and not os.path.lexists(step["target"]):
                return None
            return _call_folder(ad, key, "rename_dir" if op == "rename_dir" else "move_file",
                                source=step["target"], target=step["source"])
        if op == "move_tracked":
            live = ad.get_item(int(step["item_id"])) or {}
            if _key(live.get("path")) == _key(step["source"]) and os.path.isfile(step["source"]):
                return None
            res = ad.restore_item_paths([{"id": step["item_id"], "path": step["source"], "sha256": step["sha256"]}],
                                        idempotency_key=key)
            return None if _ok(res) and not res.get("failed") else "RESTORE_FAILED"
        if op in ("repoint", "quarantine"):
            rid = _s(result.get("record_id"))
            if not rid:
                return "RECORD_MISSING"
            res = ad.untracked_rollback(rid, idempotency_key=key)
            return None if _ok(res) or (res or {}).get("replayed") else "UNDO_FAILED"
        if op == "set_artpath":
            res = ad.modify({"artpath": step["old"]}, album_ids=[int(step["album_id"])], write=False, move=False)
            return None if _ok(res) and int((res or {}).get("modified_albums") or 0) == 1 else "ARTPATH_NOT_RESTORED"
    except Exception as exc:
        return _s(getattr(exc, "error_code", "") or type(exc).__name__)
    return "UNKNOWN_STEP"


ROLLBACK_FROM = frozenset({"Completed", "Failed", "Recovery Required", "Partially Rolled Back"})


def rollback(operation_id: str, *, adapter: Any = None, store: Optional[TransactionStore] = None,
             lidarr_snapshot: Callable = library_reconcile.lidarr_snapshot,
             lidarr_rescan: Callable = library_reconcile.rescan_artists,
             plex_snapshot: Callable = library_reconcile.plex_snapshot,
             plex_rescan: Callable = library_reconcile.plex_rescan_folders) -> Dict[str, Any]:
    """Undo every recorded step in reverse, then rescan Lidarr and Plex for
    the paths that moved back. A step that cannot be undone is reported and
    the transaction ends Partially Rolled Back (a retry resumes)."""
    if not _TRANSACTION_ID_RE.match(_s(operation_id)):
        return {"ok": False, "code": "invalid_id", "operation_id": operation_id}
    st, ad = _store(store), _adapter(adapter)
    with _get_apply_lock(operation_id):
        try:
            tx = st.get(operation_id)
        except KeyError:
            return {"ok": False, "code": "not_found", "operation_id": operation_id}
        meta = tx.get("metadata") or {}
        status = tx.get("status")
        if meta.get("mutation_family") != FAMILY:
            return {"ok": False, "code": "family_mismatch", "operation_id": operation_id}
        done = list(meta.get("done") or [])
        if status not in ROLLBACK_FROM or not done:
            return {"ok": False, "code": "rollback_not_eligible", "operation_id": operation_id, "status": status,
                    "mutated": False, "error": "Nothing applied to roll back."}
        if st.transition(operation_id, status, "Running", metadata={"rollback_started": True}) is None:
            return {"ok": False, "code": "rollback_not_eligible", "operation_id": operation_id, "mutated": False}
        steps, results = meta.get("steps") or [], meta.get("step_results") or {}
        reverse = {v: k for k, v in _moves_map(steps, done).items()}
        lid_before = lidarr_snapshot([meta.get("mbid")])
        plex_before = plex_snapshot(sorted({os.path.dirname(p) for p in reverse}))
        attempt = f"rollback{int(_now() * 1000)}"
        undone, problems = list(meta.get("undone") or []), []
        with _lock_resources(meta.get("resource_keys") or []):
            # Cover paths last: Beets stores an artpath only for a file that exists.
            order = sorted(done, key=lambda i: (steps[i]["op"] == "set_artpath", -i))
            for index in order:
                if index in undone:
                    continue
                err = _undo_step(ad, _step_key(operation_id, attempt, index), steps[index], results.get(str(index)) or {})
                if err:
                    problems.append(f"step {index + 1} ({steps[index]['op']}): {err}")
                    break  # later (earlier-applied) steps depend on this one
                undone.append(index)
                st.update(operation_id, metadata={"undone": undone})
        ok = not problems
        rec = _reconcile({"mbid": meta.get("mbid"), "steps": steps,
                          "batch_state": {"lidarr_before": lid_before, "plex_before": plex_before}},
                         {k: v for k, v in reverse.items()} if ok else {},
                         lidarr_rescan=lidarr_rescan, plex_rescan=plex_rescan, plex_snapshot=plex_snapshot)
        final = "Rolled Back" if ok else "Partially Rolled Back"
        st.update(operation_id, status=final, metadata={"rollback_reconcile": rec, "rolled_back_at": _now()},
                  rollback={"available": not ok, "reason": "" if ok else "; ".join(problems)},
                  append_logs=[f"Rollback {final}: {len(undone)} of {len(done)} step(s) undone."] + problems)
        return {"ok": ok and rec["ok"], "operation_id": operation_id, "status": final, "mutated": bool(undone),
                "undone": len(undone), "problems": problems, "reconcile": rec,
                "code": "" if ok and rec["ok"] else ("rollback_incomplete" if not ok else "reconcile_failed")}


def start_rollback_job(operation_id: str) -> Dict[str, Any]:
    """Generic rollback route entry: the rollback waits on Lidarr and Plex
    scans, so it runs as a job."""
    from backend.app_runtime import jobs
    job = jobs.start_python(lambda log, cancel_event=None: rollback(operation_id),
                            label=f"Roll back artist consolidation {operation_id}",
                            metadata={"type": "artist-consolidation-rollback", "transaction_id": operation_id,
                                      "dedupe_key": f"artist-consolidation:{operation_id}"})
    return {"ok": True, "operation_id": operation_id, "job_id": job.job_id}


__all__ = ["FAMILY", "ConsolidationError", "preview", "apply_batch", "apply_batches", "rollback",
           "start_rollback_job", "resolver_settings", "same_audio_proof", "load_review", "record_review"]
