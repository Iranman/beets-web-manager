"""Deterministic identification of an import folder Beets skipped (Stage 2).

``identify_import_folder`` gathers evidence for one folder, evaluates every
candidate release with the canonical album decision, ranks Release Groups
deterministically and decides whether a Stage 2b pinned re-import is
allowed. It reads files and asks MusicBrainz/AcoustID, but never writes and
never calls AI: ``ai_rank`` is always ``None`` here and AI may only fill it
later, on the review row.

Layering: a workflow helper above ``library_service`` (it reuses the folder
evidence builder there). Only layer-5 workflows and routes may import it.
"""

from __future__ import annotations

import logging
import math
import os
import re
import stat as stat_mod
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.acoustid_service import _acoustid_lookup_cached_outcome, _read_file_media_tags, acoustid_failure_status
from backend.app_runtime import AUDIO_EXT, _MB_UUID_RE, _app_logger, _s
from backend.library_service import _build_folder_evidence
from backend.matching.folder_identity import (
    HARD_CONFLICTS, confirmed_recording, decide_auto_import, file_conflicts, rank_folder_candidates,
)
from backend.matching.edition_layout import beets_merge_groups, classify_unit, disc_numbers, part_kind
from backend.matching.normalize import lookup_title, normalize_artist, normalize_title
from backend.matching.track_alignment import _hit_recording_id
from backend.matching_service import _compact_preflight, _folder_release_preflight
from backend.musicbrainz_service import _mb_release_search_by_folder_tracks
from helpers_mb import _mb_release_search, _mb_releases_for_edition_keys, _resolve_release_group_to_release

#: Upper bound on releases evaluated per folder (each costs one cached
#: MusicBrainz tracklist fetch and a preflight).
MAX_RELEASES = 10

# Directory entries the (diagnostic) symlink-target probe may visit per folder (#381).
_LINKED_AUDIO_PROBE_MAX_ENTRIES = 20_000

_EMBEDDED_KEYS = {
    "mb_trackid": "musicbrainz_trackid",
    "mb_albumid": "musicbrainz_albumid",
    "mb_releasegroupid": "musicbrainz_releasegroupid",
}


def _uuid(value: Any) -> str:
    text = _s(value).strip().lower()
    return text if _MB_UUID_RE.match(text) else ""


def _embedded_mb_ids(path: str) -> Dict[str, str]:
    """Embedded MusicBrainz IDs (tier-1 evidence) from one audio file."""
    try:
        import mutagen
        media = mutagen.File(path, easy=True)
    except Exception:
        media = None
    out = {}
    for field, key in _EMBEDDED_KEYS.items():
        try:
            values = media.get(key) if media is not None else None
        except Exception:
            values = None
        out[field] = _uuid(values[0]) if values else ""
    return out


#: EasyID3/Vorbis tag names for the edition-disambiguation keys. ``label`` is
#: ``label`` in Vorbis comments (FLAC/OGG) and ``organization`` in EasyID3.
_EDITION_TAG_KEYS = {
    "barcode": ("barcode",),
    "catalog_number": ("catalognumber",),
    "label": ("label", "organization"),
    "isrc": ("isrc",),
}


def _embedded_edition_keys(path: str) -> Dict[str, str]:
    """Edition-disambiguation tags embedded in one audio file: barcode,
    catalogue number, label and ISRC (supporting edition-level evidence only,
    never identity). Returns each key as a stripped string, "" when the file
    does not carry it -- an absent tag is a clean no-op downstream. Reading is
    best-effort (FLAC/OGG Vorbis comments and MP3 EasyID3); an unreadable file
    or a format without these tags yields all-empty."""
    try:
        import mutagen
        media = mutagen.File(path, easy=True)
    except Exception:
        media = None
    out = {key: "" for key in _EDITION_TAG_KEYS}
    if media is None:
        return out
    for key, names in _EDITION_TAG_KEYS.items():
        for name in names:
            try:
                values = media.get(name)
            except Exception:
                values = None
            if values:
                out[key] = _s(values[0]).strip()
                break
    return out


def _aggregate_edition_keys(rows: List[Dict[str, str]]) -> Dict[str, Any]:
    """Fold per-file edition tags into one folder-level set of lookup keys.

    Barcode, catalogue number and label are album-level: a value is used only
    when the files that carry it AGREE on a single value (a mixed folder yields
    "" -- a clean no-op rather than a lookup on a stray tag). ISRCs are
    per-track, so every distinct code is collected."""
    def _single(key: str) -> str:
        values = {_s(r.get(key)).strip() for r in rows if _s(r.get(key)).strip()}
        return next(iter(values)) if len(values) == 1 else ""

    isrcs = sorted({_s(r.get("isrc")).strip() for r in rows if _s(r.get("isrc")).strip()})
    return {
        "barcode": _single("barcode"),
        "catalog_number": _single("catalog_number"),
        "label": _single("label"),
        "isrcs": isrcs,
    }


def is_hidden_entry(name: str) -> bool:
    """F4: the one hidden-entry policy of every layout count (discovery, the
    qBittorrent source, Stage 1, the preview): a dot-name is skipped, as
    Beets' default ``ignore: [".*", ...]`` skips it on import."""
    return str(name).startswith(".")


# S4 / N2: a walk a request can reach stops here and reports itself
# incomplete; the caller refuses rather than guess.
def _env_number(raw: Optional[str], default: float, minimum: float) -> float:
    """A positive number setting from its raw environment value; a missing,
    invalid or non-finite value is the default."""
    try:
        value = float(raw or default)
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= minimum else default


# #894 QA F1: well above a real downloads root (the owner's is ~19k entries)
# while still bounded; IMPORT_SCAN_MAX_ENTRIES / IMPORT_SCAN_MAX_SECONDS raise
# or lower them (docs/CONFIGURATION.md).
WALK_MAX_ENTRIES = int(_env_number(os.environ.get("IMPORT_SCAN_MAX_ENTRIES"), 250000, 1000))
WALK_MAX_DEPTH = 32
WALK_MAX_SECONDS = _env_number(os.environ.get("IMPORT_SCAN_MAX_SECONDS"), 120.0, 5.0)


class WalkBudget:
    """Entry, depth and time caps (S4) shared by every walk made with this
    budget (#894 QA F3: one budget for all siblings of a folder, never one
    per walk). ``incomplete`` is True once a cap stopped a walk; ``seen``
    counts the entries covered."""

    def __init__(self) -> None:
        self.entries, self.depth, self.seconds = WALK_MAX_ENTRIES, WALK_MAX_DEPTH, WALK_MAX_SECONDS
        self.incomplete = False
        self.seen = 0
        self.deadline = time.monotonic() + self.seconds

    def walk(self, base: Any, onerror: Any = None):
        """``os.walk(base)`` until a cap is reached."""
        top = len(Path(base).parts)
        for dirpath, dirnames, filenames in os.walk(base, onerror=onerror):
            self.seen += 1 + len(dirnames) + len(filenames)
            if (self.seen > self.entries or len(Path(dirpath).parts) - top > self.depth
                    or time.monotonic() > self.deadline):
                self.incomplete = True
                return
            yield dirpath, dirnames, filenames


class AudioTree(dict):
    """An ``audio_tree`` result. ``unreadable``: folders below the base that
    could not be listed (B1). ``incomplete``: the walk stopped at a budget
    cap or its top folder changed during it (S3/S4); callers refuse it."""
    unreadable: set
    incomplete: bool


def _dir_identity(path: Any) -> Optional[Tuple[int, int]]:
    """``(st_dev, st_ino)`` of a real folder (not a link or junction), else None."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat_mod.S_ISDIR(st.st_mode) or os.path.isjunction(path):
        return None
    return st.st_dev, st.st_ino


def audio_tree(base: Any, on_error: Any = None, prune: Any = None,
               linked: Optional[List[Path]] = None,
               budget: Optional[WalkBudget] = None) -> AudioTree:
    """F4: ``{folder: (audio files directly in it, [subfolder names])}`` for
    ``base`` and every folder below it, the one walk every layout count uses.
    Hidden entries (``is_hidden_entry``) are skipped. A link (file or folder)
    is never followed: a linked folder or linked audio file counts as one
    audio file of its folder, so that folder stays one unit Stage 1 refuses
    as ``symlinked_audio``; each is appended to ``linked``. ``prune(path)``
    True drops a subfolder (app-managed downloads). ``on_error`` is
    ``os.walk``'s.

    B1: a folder below ``base`` that cannot be listed stays in the tree as
    one audio file with no subfolders, and is in ``tree.unreadable``, so its
    parent is never split around it. S3: when ``base`` is a link, or is not
    the same folder (``st_dev``, ``st_ino``) after the walk, the result is
    discarded (empty, ``incomplete``); so is a top folder that cannot be
    listed (#894 F4/F6). S4: ``budget`` caps the walk."""
    tree = AudioTree()
    tree.unreadable, tree.incomplete = set(), False
    base_path = Path(base)

    def _error(exc: OSError) -> None:
        if exc.filename is not None:
            tree.unreadable.add(Path(exc.filename))
        if on_error is not None:
            on_error(exc)

    before = _dir_identity(base_path)
    if before is None:
        # A link or non-folder top is discarded (S3); a missing one is empty.
        tree.incomplete = os.path.lexists(base_path)
        return tree
    walk = budget.walk(base, onerror=_error) if budget is not None else os.walk(base, onerror=_error)
    for dirpath, dirnames, filenames in walk:
        here = Path(dirpath)
        kept = [d for d in sorted(dirnames) if not is_hidden_entry(d) and not (prune and prune(here / d))]
        link_dirs = [here / d for d in kept if (here / d).is_symlink() or os.path.isjunction(here / d)]
        audio = [f for f in filenames if not is_hidden_entry(f) and Path(f).suffix.lower() in AUDIO_EXT]
        if linked is not None:
            linked.extend(link_dirs + [here / f for f in audio if (here / f).is_symlink()])
        dirnames[:] = [d for d in kept if here / d not in link_dirs]
        tree[here] = (len(audio) + len(link_dirs), list(dirnames))
    if ((budget is not None and budget.incomplete) or _dir_identity(base_path) != before
            or base_path in tree.unreadable):
        tree.clear()
        tree.incomplete = True
        return tree
    tree.unreadable = {p for p in tree.unreadable if p != base_path and p.parent in tree}
    for p in tree.unreadable:
        tree[p] = (1, [])
    return tree


def tree_layout(tree: Dict[Path, Tuple[int, List[str]]], folder: Path,
                totals: Optional[Dict[Path, int]] = None) -> Dict[str, Any]:
    """``classify_unit`` for ``folder`` from an ``audio_tree``."""
    totals = totals if totals is not None else tree_totals(tree)
    loose, kids = tree[folder]
    inner = {k: (tree[folder / k][0], {g: totals.get(folder / k / g, 0) for g in tree[folder / k][1]})
             for k in kids if folder / k in tree}
    return classify_unit(loose, {k: totals.get(folder / k, 0) for k in kids}, inner)


def tree_totals(tree: Dict[Path, Tuple[int, List[str]]]) -> Dict[Path, int]:
    """Recursive audio count of every folder of an ``audio_tree``."""
    totals: Dict[Path, int] = {}
    for d in sorted(tree, key=lambda p: len(p.parts), reverse=True):
        loose, kids = tree[d]
        totals[d] = loose + sum(totals.get(d / k, 0) for k in kids)
    return totals


def folder_edition_layout(folder: str) -> Optional[Dict[str, Any]]:
    """Q1b-D06 / INVARIANT D: the layout of ``folder`` as ONE import unit
    (``tree_layout`` over ``audio_tree``, exactly what batch discovery
    uses) when Stage 1 must refuse it (``mixed_editions`` or
    ``ambiguous_layout``), else None. A walk that did not finish (the folder
    or a subfolder could not be read, the S4 budget, or the folder changed
    during it) is ``unverifiable_folder``; a folder that does not exist here
    reads as None (other checks refuse it). A multi-disc set whose album
    relationship is not proven (``verify_disc_set``) is ``ambiguous_layout``."""
    base = Path(folder)
    tree = audio_tree(base, budget=WalkBudget())
    if tree.incomplete or tree.unreadable:
        why = ("part of the folder could not be read" if tree.unreadable else
               "the folder could not be read completely, is too large to check, or changed while it was "
               "checked")
        return {"action": "unit", "conflict": "unverifiable_folder", "mixed": True, "parts": [],
                "root_audio_files": 0, "kinds": [], "path": str(folder),
                "part_paths": sorted(str(p) for p in tree.unreadable)[:50],
                "reason": f"Web Manager could not check this folder ({why}), so it was not imported."}
    if base not in tree:
        return None
    layout = tree_layout(tree, base)
    if not layout["mixed"] and layout.get("verify"):
        refused = verify_disc_set(base, layout)
        if refused:
            layout = {**layout, "conflict": "ambiguous_layout", "mixed": True, "reason": refused}
    if not layout["mixed"]:
        return None
    return {**layout, "path": str(folder),
            "part_paths": [str(base / str(p["name"])) for p in layout["parts"]]}


def _tag_int(value: Any) -> int:
    """``3`` from ``3``, ``"3"`` or ``"3/12"``; 0 when absent or not a number."""
    text = str(value or "").split("/")[0].strip()
    # #894 N2: tags are untrusted; "²" passes isdigit() and int() rejects it.
    return int(text) if re.fullmatch(r"[0-9]{1,6}", text) else 0


def verify_disc_set(base: Path, layout: Dict[str, Any], budget: Optional[WalkBudget] = None) -> str:
    """#894 F2: "" when the disc folders of ``layout`` (``disc_numbers``) are
    proven to be ONE album, else a plain reason to review it. Every audio
    file's tags are read (never a network call):

    - the files must not disagree: one album title, one album artist and
      one MusicBrainz release group among the files that carry them;
    - a disc number in the tags must match the folder's disc number, and no
      two files may claim the same disc and track;
    - titled disc folders (``verify == "evidence"``: "CD1 - Early Years",
      "Cd 2 Remixes") also need positive proof: every file carries the same
      album title, or every file the same release group. Plain disc names
      ("CD1" + "CD2") are proven by their names.

    Tags are untrusted: a file that cannot be read or parsed, or running out
    of ``budget`` (each file read counts as one entry), is a reason to
    review, never an exception (#894 N2/N4)."""
    budget = budget or WalkBudget()
    try:
        return _verify_disc_set(base, layout, budget)
    except Exception as ex:  # noqa: BLE001 - untrusted files must never crash discovery
        return f"The disc folders' tags could not be read ({type(ex).__name__}), so the album could not be checked."


# N-1: "The Wall (Disc 1)" / "The Wall [CD 2]" / "The Wall - Disc 2 of 2" name one album.
_ALBUM_DISC_SUFFIX_RE = re.compile(
    r"[\s\-_:,]*[(\[]?\s*(?:dis[ck]|cd)\s*[0-9]{1,3}(?:\s*of\s*[0-9]{1,3})?\s*[)\]]?\s*$",
    re.IGNORECASE | re.ASCII)


def _album_key(value: Any) -> str:
    text = str(value or "").strip()
    return (_ALBUM_DISC_SUFFIX_RE.sub("", text) or text).strip().casefold()


def _verify_disc_set(base: Path, layout: Dict[str, Any], budget: WalkBudget) -> str:
    numbers: Dict[str, int] = dict(layout.get("disc_numbers") or {})
    evidence = layout.get("verify") == "evidence"
    missing_disc_tag = False
    title_discs: Dict[str, set] = {}
    albums: set = set()
    album_artists: set = set()
    groups: set = set()
    positions: set = set()
    files = with_album = with_group = 0
    for name in sorted(numbers):
        disc = numbers[name]
        try:
            entries = sorted(os.scandir(base / name), key=lambda e: e.name)
        except OSError:
            return f"The disc folder {name} could not be read, so the album could not be checked."
        for entry in entries:
            if is_hidden_entry(entry.name) or Path(entry.name).suffix.lower() not in AUDIO_EXT:
                continue
            if not entry.is_file(follow_symlinks=False):  # N3: never open a FIFO or device
                return (f"{entry.name} in the disc folder {name} is not a regular file, so the album "
                        "could not be checked.")
            budget.seen += 1
            if budget.seen > budget.entries or time.monotonic() > budget.deadline:
                budget.incomplete = True
                return "There were too many files to check these disc folders' tags in time."
            files += 1
            tags = _read_file_media_tags(entry.path)
            album = _album_key(tags.get("album"))
            album_artist = str(tags.get("albumartist") or "").strip().casefold()
            group = str(tags.get("mb_releasegroupid") or "").strip().lower()
            if album:
                albums.add(album)
                with_album += 1
            if album_artist:
                album_artists.add(album_artist)
            if group:
                groups.add(group)
                with_group += 1
            tag_disc, track = _tag_int(tags.get("disc")), _tag_int(tags.get("track"))
            if tag_disc and tag_disc != disc:
                return (f"The folder {name} is disc {disc} by its name, but its file {entry.name} says disc "
                        f"{tag_disc}, so it is not clear which disc is which.")
            if not tag_disc:
                # #894 B-1: a titled folder name alone never proves which disc a
                # file is ("CD1 - Original" + "CD2 - Remastered" are two editions).
                if evidence:
                    return (f"The file {entry.name} in {name} has no disc number, so it is not proven that "
                            "these folders are discs of one album rather than separate editions. Check them "
                            "in Review and import the right release.")
                missing_disc_tag = True
            title = normalize_title(str(tags.get("title") or ""))
            if title:
                title_discs.setdefault(title, set()).add(disc)
            if track:
                if (disc, track) in positions:
                    return (f"Two files claim disc {disc}, track {track}, so these folders may hold more "
                            "than one copy or edition of a disc.")
                positions.add((disc, track))
    # B-1: without disc tags, the same song on two discs means two copies or
    # editions. Plain disc names restart track numbers on every disc, so only
    # titles are compared there; titled sets already need every disc tag.
    if missing_disc_tag and any(len(d) > 1 for d in title_discs.values()):
        return ("The same song title appears on more than one disc and the files have no disc numbers, so "
                "these folders may be copies or editions of one disc. Check them in Review.")
    if len(groups) > 1 or len(albums) > 1 or len(album_artists) > 1:
        return ("These disc folders' tags name different albums, so they may be different releases. "
                "Check them in Review and import the right release.")
    if layout.get("verify") == "evidence" and not (
            (files and with_album == files) or (files and with_group == files)):
        return ("These folders look like discs of one album, but their tags do not prove it (every file "
                "needs the same album title or MusicBrainz release group). Check them in Review and "
                "import the right release.")
    return ""


SIBLING_MEDIA_REASON = (
    "This folder is one disc, medium or format of a release whose other parts sit beside it, so "
    "importing it alone would split the release. Import the folder that holds all of them, or move "
    "the other parts out, then import it again.")


def _holds_audio(path: str, budget: WalkBudget) -> bool:
    """True as soon as one non-hidden audio file is found below ``path``;
    also True (fail closed) when part of it cannot be read or ``budget``
    runs out."""
    failed: List[OSError] = []
    for _dirpath, dirnames, filenames in budget.walk(path, onerror=failed.append):
        dirnames[:] = [d for d in dirnames if not is_hidden_entry(d)]
        if failed or any(not is_hidden_entry(f) and Path(f).suffix.lower() in AUDIO_EXT for f in filenames):
            return True
    return bool(failed) or budget.incomplete


def sibling_media_folders(folder: Any, cache: Optional[Dict[Path, Any]] = None) -> List[str]:
    """N-h / #894 F4: other parts of the same release with audio beside
    ``folder`` on disk, when ``folder`` is itself a part: a medium or format
    folder ("CD1" of "Album/{CD1, Vinyl 1}"), or a disc of a set Beets merges
    ("CD1 - Early Years" beside "CD2 - Greatest Hits"). Importing it alone
    would split the release.

    One scan per parent folder, with ONE walk budget for all its siblings
    (#894 QA F3: was a fresh budget and full walk per sibling, O(n^2));
    ``cache`` (parent -> scan) shares it across a discovery. A parent that
    cannot be listed fails closed (the parent is returned)."""
    path = Path(folder)
    parent = path.parent
    scan = cache.get(parent) if cache is not None else None
    if scan is None:
        try:
            names = sorted(e.name for e in os.scandir(parent)
                           if not is_hidden_entry(e.name) and e.is_dir(follow_symlinks=False))
            # #894 N1: the groups and candidate sets once per parent, not per call.
            group_of: Dict[str, frozenset] = {}
            for g in beets_merge_groups(names):
                discs = frozenset(g) if disc_numbers(g) else frozenset()
                for n in g:
                    group_of[n] = discs
            media = frozenset(n for n in names if part_kind(n) != "folder")
            scan = {"names": names, "group_of": group_of, "media": media, "audio": {}, "budget": WalkBudget()}
        except OSError:
            scan = {"names": None}
        if cache is not None:
            cache[parent] = scan
    if scan["names"] is None:
        return [str(parent)]
    candidates = set(scan["group_of"].get(path.name, ()))
    if part_kind(path.name) != "folder":
        candidates |= scan["media"]
    candidates.discard(path.name)
    found: List[str] = []
    for name in sorted(candidates):
        if name not in scan["audio"]:
            scan["audio"][name] = _holds_audio(str(parent / name), scan["budget"])
        if scan["audio"][name]:
            found.append(str(parent / name))
    return found


def _recursive_audio(folder: str) -> Tuple[List[str], bool]:
    """Audio files under the resolved folder, recursively, so conflict scans
    cover nested files too. Like ``_build_folder_evidence``, a symlinked file
    (or one reached through a symlinked directory) is not evidence; the flag
    reports that one exists, because a pinned Beets import would still pick
    it up unproven (``beets.util.sorted_walk`` follows symlinked directories).
    Any linked file counts, whatever its name, and so does every linked or
    junction directory, empty target included: Beets recognises audio by
    content, and a target can be filled or re-pointed before Beets walks it
    (QA394-B1, N8). What a linked target holds is only logged (debug).
    A folder or subfolder that cannot be resolved or listed also sets the
    flag (fail closed): what it holds cannot be verified."""
    def is_link(p: Path) -> bool:
        return p.is_symlink() or os.path.isjunction(p) or p.resolve() != p

    budget = [_LINKED_AUDIO_PROBE_MAX_ENTRIES]

    def has_audio(top: Path) -> bool:  # follows links; `seen` guards loops
        # Diagnostics only (N8): a target too big for the shared entry budget,
        # or unreadable, reports as holding files (#381).
        seen = set()

        def _raise(exc: OSError) -> None:
            raise exc

        try:
            for dirpath, dirnames, filenames in os.walk(top, followlinks=True, onerror=_raise):
                real = os.path.realpath(dirpath)
                if real in seen:
                    dirnames[:] = []
                    continue
                seen.add(real)
                budget[0] -= 1 + len(dirnames) + len(filenames)
                if budget[0] < 0:
                    return True
                # Any file at all (QA394-B1): Beets sniffs content, so a
                # linked "cover.jpg" or extensionless file may be audio.
                if filenames:
                    return True
        except OSError:
            return True
        return False

    walk_failed = []

    try:
        root = Path(folder).resolve(strict=True)
        files, linked = [], False
        # Fails closed like has_audio (QA394-F4): a folder or subfolder this
        # process cannot list may still hold a link Beets would follow.
        for dirpath, dirnames, filenames in os.walk(root, onerror=walk_failed.append):  # never descends links
            here = Path(dirpath)
            for name in list(dirnames):
                if is_link(here / name):
                    dirnames.remove(name)
                    linked = True  # whatever the target holds (N8)
                    if _app_logger.isEnabledFor(logging.DEBUG):
                        _app_logger.debug("Linked folder %s: target %s", here / name,
                                          "holds files (or is too large or unreadable to list)"
                                          if has_audio(here / name) else "is empty")
            for name in filenames:
                p = here / name
                # Every linked file, before the extension filter (QA394-B1):
                # Beets identifies audio by content, not by name.
                if is_link(p):
                    linked = True
                    continue
                if p.suffix.lower() not in AUDIO_EXT:
                    continue
                if p.is_file():
                    files.append(str(p))
        return sorted(files, key=str.lower), linked or bool(walk_failed)
    except OSError:
        return [], True


def _acoustid_capability(statuses: Counter, files: int) -> str:
    if not files:
        return "no_audio"
    for failure in ("not_configured", "auth_failed"):
        if statuses.get(failure):
            return failure
    if statuses.get("lookup_failed") == files:
        return "lookup_failed"
    return "partial" if statuses.get("lookup_failed") else "available"


def _top(counter: Counter, limit: int) -> List[str]:
    return [key for key, _ in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]


#: Clean-then-retry usable floor (matching-roadmap). ``0`` (default) retries
#: only when the raw tag cascade found nothing; a positive MusicBrainz
#: relevance score also retries when every raw hit scores below it. At most one
#: extra MB search per folder regardless.
try:
    _MB_TEXT_USABLE_SCORE = max(0, int(os.environ.get("MB_TEXT_USABLE_SCORE", "0") or "0"))
except ValueError:
    _MB_TEXT_USABLE_SCORE = 0


def _mb_text_usable(found: List[Dict[str, Any]]) -> bool:
    """Whether the raw text cascade is usable without a cleaned retry: any
    candidate when no score floor is configured, else at least one scoring at
    or above ``MB_TEXT_USABLE_SCORE``."""
    if not found:
        return False
    if _MB_TEXT_USABLE_SCORE <= 0:
        return True
    return any(int(c.get("score") or 0) >= _MB_TEXT_USABLE_SCORE for c in found)


def _mb_clean_retry_query(album: str, artist: str) -> Optional[Tuple[str, str]]:
    """Cleaned ``(album, artist)`` for ONE bounded MusicBrainz retry, or
    ``None`` when cleaning changes nothing a plain case/whitespace fold already
    would (the retry would just repeat the same query).

    Reuses the existing ``lookup_title`` / ``normalize_artist`` cleaners, which
    strip bracketed junk ("[Explicit]", "(Remastered 2009)", "(Deluxe
    Edition)"), ``feat.`` credits and trailing version words; folding also
    drops the Lucene-breaking punctuation a raw phrase search would otherwise
    quote verbatim. QUERY-only -- the original tags still carry identity and
    scoring downstream."""
    c_album, c_artist = lookup_title(album), normalize_artist(artist)
    if not c_album:
        return None
    if (c_album, c_artist) == (normalize_title(album), normalize_title(artist)):
        return None
    return c_album, c_artist


def _text_search(ev: Dict[str, Any], folder: str, log: List[str]) -> List[str]:
    """MusicBrainz text search, same cascade as the folder suggestion path
    (tier-5 evidence: it only proposes releases; the decision comes from
    the per-release evaluation)."""
    album, artist = ev.get("guessed_album", ""), ev.get("guessed_artist", "")
    kwargs = dict(limit=8, year=ev.get("guessed_year", ""), track_count=int(ev.get("folder_track_count") or 0),
                  artist_mbid=ev.get("guessed_artist_mbid", ""), log=log)
    found = _mb_release_search(album, artist, **kwargs)
    if not found and artist:
        found = _mb_release_search(album, "", **kwargs)
    if not found and album:
        found = _mb_release_search(" ".join(album.split()[:3]), artist, **kwargs)
    # Clean-then-retry (matching-roadmap): when the raw tag cascade is unusable,
    # widen the net with ONE more search built from a cleaned query. Purely
    # supplemental -- the extra releases are seeded as tier-5 candidates that
    # pass the SAME ranking/acceptance gates, so they can never change the
    # Release Group identity or auto-accept. Bounded to a single extra MB
    # search per folder.
    if not _mb_text_usable(found):
        retry = _mb_clean_retry_query(album, artist)
        if retry is not None:
            extra = _mb_release_search(retry[0], retry[1], **kwargs) or []
            if log is not None and extra:
                log.append(f"  Clean-retry widened text search: {len(extra)} more candidate(s)")
            found = (found or []) + extra
    if not found:
        found = _mb_release_search_by_folder_tracks(folder, artist=artist, log=log, limit=8)
    seen: set = set()
    out: List[str] = []
    for c in found or []:
        u = _uuid(c.get("mb_albumid"))
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def identify_import_folder(folder: str, skip_reason: str = "") -> Dict[str, Any]:
    """Identify one folder Beets skipped. Returns a FolderIdentity dict::

        {
          "folder": str, "skip_reason": str,
          "candidates": [{"release_group_id", "representative_release_id",
                          "matching_decision", "deterministic_rank", "ai_rank": None,
                          "evidence": {...}}],
          "auto_import": {"eligible", "release_group_id", "release_id",
                          "reasons": [...], "post_conditions": [...]},
          "conflicts": [...],
          "evidence_capabilities": {"acoustid", "fingerprinted_files", "audio_files",
                                    "embedded_id_files", "musicbrainz"},
          "warnings": [...],
          "ai_state": {"status": "not_run"},
        }

    ``auto_import.eligible`` is the Stage 2b gate; the caller must still
    honor ``post_conditions`` after the pinned import.
    """
    folder = _s(folder).strip()
    skip_reason = _s(skip_reason).strip()
    log: List[str] = []
    warnings: List[str] = []

    ev = _build_folder_evidence(folder)
    audio_files: List[str] = list(ev.get("audio_files") or [])
    linked_audio = False
    if audio_files:  # the evidence builder already validated the folder
        scanned, linked_audio = _recursive_audio(folder)
        audio_files = scanned or audio_files

    # Per-file evidence: embedded IDs (tier 1) and AcoustID (tier 3).
    files: List[Dict[str, Any]] = []
    edition_rows: List[Dict[str, str]] = []  # per-file barcode/catno/label/ISRC tags
    statuses: Counter = Counter()
    release_hits: Counter = Counter()
    group_hits: Counter = Counter()
    confirmed_files = 0
    for path in audio_files:
        try:
            outcome = _acoustid_lookup_cached_outcome(path)
            hits = list(outcome.data or []) if outcome.answered else None
            statuses[acoustid_failure_status(outcome) or "answered"] += 1
        except Exception as ex:
            _app_logger.warning("AcoustID lookup failed during folder identification: %s", type(ex).__name__)
            hits = None
            statuses["lookup_failed"] += 1
        row = {"path": path, "acoustid_hits": hits, **_embedded_mb_ids(path)}
        files.append(row)
        edition_rows.append(_embedded_edition_keys(path))
        recording = confirmed_recording(hits)
        if not recording:
            continue
        file_releases, file_groups = set(), set()
        for hit in hits or []:
            if _hit_recording_id(hit) == recording:
                file_releases |= {_uuid(r) for r in hit.get("mb_albumids") or []}
                file_groups |= {_uuid(g) for g in hit.get("mb_releasegroupids") or [hit.get("mb_releasegroupid")]}
        confirmed_files += 1
        release_hits.update(file_releases - {""})  # counts files, not hits
        group_hits.update(file_groups - {""})

    embedded_releases = Counter(f["mb_albumid"] for f in files if f["mb_albumid"])
    embedded_groups = Counter(f["mb_releasegroupid"] for f in files if f["mb_releasegroupid"])
    capability = _acoustid_capability(statuses, len(audio_files))
    if capability != "available" and audio_files:
        warnings.append(f"fingerprint_{capability}")

    # Release seeds, strongest evidence first; each source is recorded.
    seeds: Dict[str, List[str]] = {}

    def _seed(release_id: str, source: str) -> None:
        if release_id and (release_id in seeds or len(seeds) < MAX_RELEASES):
            seeds.setdefault(release_id, [])
            if source not in seeds[release_id]:
                seeds[release_id].append(source)

    track_count = int(ev.get("folder_track_count") or len(audio_files))
    year = _s(ev.get("guessed_year"))
    for rid in _top(embedded_releases, MAX_RELEASES):  # every one; any left out blocks Stage 2b
        _seed(rid, "embedded_release_id")
    for rg in _top(embedded_groups, 2):
        _seed(_resolve_release_group_to_release(rg, log, year=year, track_count=track_count), "embedded_release_group_id")
    for rg in _top(group_hits, 3):
        _seed(_resolve_release_group_to_release(rg, log, year=year, track_count=track_count), "acoustid_release_group")
    for rid in _top(release_hits, 2):
        _seed(rid, "acoustid_release")
    musicbrainz = "ok"
    if audio_files:
        try:
            for rid in _text_search(ev, folder, log):
                _seed(rid, "musicbrainz_search")
        except Exception as exc:  # any search failure fails closed with a warning
            musicbrainz = "unavailable"
            warnings.append("musicbrainz_unavailable")
            _app_logger.warning("MusicBrainz search failed during folder identification: %s", type(exc).__name__)
    if any("musicbrainz" in line.lower() and "fail" in line.lower() for line in log):
        musicbrainz = "unavailable"
        if "musicbrainz_unavailable" not in warnings:
            warnings.append("musicbrainz_unavailable")

    # Edition-level SUPPORTING evidence (barcode / catalogue number+label /
    # ISRC the local files carry): ask MusicBrainz for the exact EDITIONS these
    # tags name and seed them so the right edition within a Release Group is
    # evaluated. These seeds pass the same identity gate as any text seed, so
    # edition tags can never by themselves decide a Release Group (ADR-0002);
    # ``edition_release_ids`` only lets ``rank_folder_candidates`` prefer the
    # matching edition within an already-chosen group and surfaces it as
    # evidence. An absent tag or an empty/failed lookup is a clean no-op.
    edition_release_ids: set = set()
    edition_keys = _aggregate_edition_keys(edition_rows)
    if audio_files and (edition_keys["barcode"] or edition_keys["catalog_number"] or edition_keys["isrcs"]):
        try:
            edition_map = _mb_releases_for_edition_keys(
                barcode=edition_keys["barcode"], catalog_number=edition_keys["catalog_number"],
                label=edition_keys["label"], isrcs=edition_keys["isrcs"], log=log)
        except Exception as exc:  # defensive: the helper already fails closed to {}
            _app_logger.warning("Edition-key lookup failed during folder identification: %s", type(exc).__name__)
            edition_map = {}
        for rid, kinds in edition_map.items():
            rid_u = _uuid(rid)
            if not rid_u:
                continue
            edition_release_ids.add(rid_u)
            for kind in kinds:
                _seed(rid_u, f"edition_{kind}")

    releases: List[Dict[str, Any]] = []
    audio_count = len(audio_files)
    for release_id, sources in seeds.items():
        try:
            pre = _folder_release_preflight(folder, release_id, log=log, fingerprint_evidence=True)
        except Exception as ex:
            _app_logger.warning("Folder preflight failed: %s", type(ex).__name__)
            pre = {"error": "Preflight failed to run."}
        audio_count = max(audio_count, int(pre.get("audio_count") or 0))
        decision = pre.get("matching_decision") or {}
        releases.append({
            "release_id": release_id,
            "release_group_id": _uuid(pre.get("release_group") or decision.get("release_group_id")),
            "track_count": int(pre.get("expected") or 0),
            "sources": sources,
            "preflight": _compact_preflight(pre) or {},
            "matching_decision": decision,
            "error": _s(pre.get("error")) if not decision else "",
        })

    # An embedded Release ID names its Release Group too.
    tagged_groups = set(embedded_groups) | {
        r["release_group_id"] for r in releases
        if "embedded_release_id" in r["sources"] and r["release_group_id"]}
    candidates = rank_folder_candidates(releases, track_count, tagged_groups, edition_release_ids)
    folder_level = file_conflicts(files)
    if len(tagged_groups) > 1:
        folder_level.append("embedded_release_group_conflict")
    if linked_audio:
        folder_level.append("symlinked_audio_file")
    failed = sum(1 for r in releases if r["error"])
    auto = decide_auto_import(candidates, skip_reason=skip_reason, audio_count=audio_count,
                              folder_conflicts=folder_level, fingerprint_groups=group_hits,
                              unconfirmed_files=audio_count - confirmed_files,
                              failed_lookups=failed, embedded_releases=embedded_releases.keys())
    conflicts = sorted(set(folder_level) | {c for cand in candidates[:1] for c in cand["evidence"]["conflicts"] if c in HARD_CONFLICTS})
    if failed:
        warnings.append(f"release_lookup_failed:{failed}")
    if not audio_files:
        warnings.append("no_audio_files")
    return {
        "folder": folder,
        "skip_reason": skip_reason,
        "candidates": candidates,
        "auto_import": auto,
        "conflicts": conflicts,
        "evidence_capabilities": {
            "acoustid": capability,
            "fingerprinted_files": statuses.get("answered", 0),
            "audio_files": len(audio_files),
            "embedded_id_files": sum(1 for f in files if f["mb_trackid"] or f["mb_albumid"] or f["mb_releasegroupid"]),
            "musicbrainz": musicbrainz,
        },
        "warnings": warnings,
        "ai_state": {"status": "not_run"},
    }
