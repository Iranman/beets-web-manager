"""Read-only storage report for application-managed metadata (Phase 0 of the
local-first metadata store): what each metadata location holds, how big it
is, how much of it is byte-identical, and what is left over.

It is the before/after instrument for consolidating metadata storage, so it
only ever reads: it never writes, moves or deletes, never follows a symlink,
and never returns file contents. Paths in the report are relative to their
root. ``web_manager_data`` is scanned only through ``WEB_MANAGER_DATA_FILES``
(a fixed allowlist), so credential files there are never touched.

Duplicates are found by grouping on size first and hashing (sha256) only the
files whose size collides, so a cache without duplicates is never hashed.
Trash folders (files moved aside by earlier cleanups, not cached copies) are
counted only: never hashed, never listed.

Stdlib only; imports nothing from the application (lowest layer).
"""

from __future__ import annotations

import hashlib
import os
import stat
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

IMAGE_EXT = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp"})
JSON_EXT = frozenset({".json"})

#: Folders under the metadata cache root that hold real files moved aside by
#: art-rebuild and folder-cleanup runs. Counted, never hashed or listed.
TRASH_DIRS = frozenset({"album-art-rebuild-trash", "album-folder-cleanup-trash"})

#: The metadata-ish entries of WEB_MANAGER_DATA_DIR (files or folders),
#: relative to it. Everything else there (credentials, jobs, locks, ...) is
#: never opened or stat'ed.
WEB_MANAGER_DATA_FILES = (
    "canonical_artist_names.json",
    "acquisition_queue_cache.json",
    "lidarr_wanted_walk.json",
    "album_duplicate_analysis.json",
    "ai_match_history.json",
    "ai_review_decisions.json",
    "ai_pending_review.json",
    "recent_imports.json",
    "untracked_inventory",
    "ai_batch_jobs",
)

MAX_FILES = 2_000_000
_HASH_CHUNK = 1 << 20
_MAX_DUPLICATE_SAMPLES = 10
_MAX_SAMPLE_PATHS = 5
_ROOT_FILES = "(root files)"


def _kind(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in JSON_EXT:
        return "json"
    return "other"


def _orphan(name: str, size: int) -> Optional[str]:
    """Leftovers determinable from the file alone: an interrupted atomic
    write (``*.tmp``) or an empty file."""
    if name.endswith(".tmp") or ".tmp." in name:
        return "temp_files"
    if size == 0:
        return "empty_files"
    return None


def _new_store(name: str, kind: str) -> Dict[str, Any]:
    return {"name": name, "kind": kind, "present": True, "files": 0, "bytes": 0,
            "oldest_mtime": None, "newest_mtime": None,
            "by_type": {k: {"files": 0, "bytes": 0} for k in ("image", "json", "other")},
            "orphans": {"temp_files": 0, "empty_files": 0},
            "duplicate_files": 0, "symlinks_skipped": 0, "unreadable": 0}


def _take(budget: List[int]) -> bool:
    """Spend one file of ``budget`` ([remaining, skipped]); False (and
    ``skipped`` set) when it is spent, so the file is not scanned."""
    if budget[0] <= 0:
        budget[1] = 1
        return False
    budget[0] -= 1
    return True


def _walk(top: Path, store: Dict[str, Any], budget: List[int]) -> Iterable[Tuple[str, int, float]]:
    """Yield (absolute path, size, mtime) of every regular file under
    ``top`` (or ``top`` itself when it is a file), without following
    symlinks. Counts symlinks and unreadable entries on ``store``."""
    def onerror(_exc: OSError) -> None:
        store["unreadable"] += 1

    try:
        top_st = os.lstat(top)
    except FileNotFoundError:
        store["present"] = False
        return
    except OSError:
        store["unreadable"] += 1
        return
    if stat.S_ISLNK(top_st.st_mode):
        store["symlinks_skipped"] += 1
        return
    if stat.S_ISREG(top_st.st_mode):
        if _take(budget):
            yield str(top), top_st.st_size, top_st.st_mtime
        return
    for dirpath, dirnames, filenames in os.walk(top, onerror=onerror, followlinks=False):
        kept = []
        for d in dirnames:
            if os.path.islink(os.path.join(dirpath, d)):
                store["symlinks_skipped"] += 1
            else:
                kept.append(d)
        dirnames[:] = kept
        for fname in filenames:
            path = os.path.join(dirpath, fname)
            try:
                st = os.lstat(path)
            except OSError:
                store["unreadable"] += 1
                continue
            if stat.S_ISLNK(st.st_mode):
                store["symlinks_skipped"] += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if not _take(budget):
                return
            yield path, st.st_size, st.st_mtime


def _tally(store: Dict[str, Any], name: str, size: int, mtime: float) -> None:
    store["files"] += 1
    store["bytes"] += size
    bucket = store["by_type"][_kind(name)]
    bucket["files"] += 1
    bucket["bytes"] += size
    if store["oldest_mtime"] is None or mtime < store["oldest_mtime"]:
        store["oldest_mtime"] = mtime
    if store["newest_mtime"] is None or mtime > store["newest_mtime"]:
        store["newest_mtime"] = mtime
    orphan = _orphan(name, size)
    if orphan:
        store["orphans"][orphan] += 1


def _sha256(path: str) -> Optional[str]:
    digest = hashlib.sha256()
    try:
        # O_NOFOLLOW where the platform has it: a file swapped for a symlink
        # after the walk is still never followed.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as fh:
            for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _duplicates(abs_root: str, candidates: List[Tuple[str, str, str, int]], stores: Dict[str, Dict[str, Any]],
                cancel: Any = None) -> Dict[str, Any]:
    """candidates: (path relative to ``abs_root``, store name, kind, size)
    of image/JSON files. Hashes only files whose size collides."""
    by_size: Dict[Tuple[str, int], List[Tuple[str, str]]] = {}
    for rel, store, kind, size in candidates:
        if size > 0:
            by_size.setdefault((kind, size), []).append((rel, store))
    groups: Dict[Tuple[str, str, int], List[Tuple[str, str]]] = {}
    hashed = unhashable = 0
    for (kind, size), members in by_size.items():
        if len(members) < 2:
            continue
        for rel, store in members:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("cancelled")
            digest = _sha256(os.path.join(abs_root, rel))
            hashed += 1
            if digest is None:
                unhashable += 1
                continue
            groups.setdefault((kind, digest, size), []).append((rel, store))
    out: Dict[str, Any] = {"hashed_files": hashed, "unhashable": unhashable}
    samples = []
    for kind in ("image", "json"):
        dup = {k: v for k, v in groups.items() if k[0] == kind and len(v) > 1}
        out[kind] = {"groups": len(dup),
                     "redundant_files": sum(len(v) - 1 for v in dup.values()),
                     "redundant_bytes": sum(k[2] * (len(v) - 1) for k, v in dup.items()),
                     "cross_store_groups": sum(1 for v in dup.values() if len({s for _r, s in v}) > 1)}
        for (_kind_, digest, size), v in dup.items():
            for _rel, store in v:
                stores[store]["duplicate_files"] += 1
            samples.append({"type": kind, "sha256": digest[:16], "copies": len(v), "bytes_each": size,
                            "paths": sorted(r.replace(os.sep, "/") for r, _s in v)[:_MAX_SAMPLE_PATHS]})
    samples.sort(key=lambda d: d["bytes_each"] * (d["copies"] - 1), reverse=True)
    out["largest_groups"] = samples[:_MAX_DUPLICATE_SAMPLES]
    return out


def scan_location(name: str, root: Path, entries: Optional[Iterable[str]] = None, *,
                  trash: Iterable[str] = (), cancel: Any = None, max_files: int = MAX_FILES) -> Dict[str, Any]:
    """Report one metadata location. Each top-level child of ``root`` is a
    store (loose top-level files share one), or only ``entries`` (relative
    names) when given. Children named in ``trash`` are counted only."""
    trash = frozenset(trash)
    root = Path(root)
    # The configured root itself is trusted (an operator may mount it via a
    # link); nothing below it is followed.
    report: Dict[str, Any] = {"name": name, "present": root.is_dir(), "stores": []}
    if not report["present"]:
        return report
    abs_root = str(root)
    if entries is None:
        try:
            with os.scandir(root) as it:
                children = sorted(e.name for e in it)
        except OSError:
            report["unreadable"] = True
            return report
    else:
        children = list(entries)
    stores: Dict[str, Dict[str, Any]] = {}
    candidates: List[Tuple[str, str, str, int]] = []
    budget = [max_files, 0]
    for child in children:
        child_path = root / child
        is_dir = child_path.is_dir() and not child_path.is_symlink()
        linked_dir = child_path.is_symlink() and child_path.is_dir()  # reported, never entered
        store_name = child if (is_dir or linked_dir or entries is not None) else _ROOT_FILES
        kind = "trash" if child in trash else "cache"
        store = stores.get(store_name)
        if store is None:
            store = stores[store_name] = _new_store(store_name, kind)
            store["present"] = False
        found = False
        for path, size, mtime in _walk(child_path, store, budget):
            found = True
            if cancel is not None and cancel.is_set():
                raise RuntimeError("cancelled")
            fname = os.path.basename(path)
            _tally(store, fname, size, mtime)
            ftype = _kind(fname)
            if kind != "trash" and ftype != "other":
                candidates.append((os.path.relpath(path, abs_root), store_name, ftype, size))
        if found or child_path.exists() or child_path.is_symlink():
            store["present"] = True
        if kind == "trash" and is_dir:
            try:
                with os.scandir(child_path) as it:
                    store["batches"] = sum(1 for e in it if e.is_dir(follow_symlinks=False))
            except OSError:
                store["unreadable"] += 1
    report["truncated"] = bool(budget[1])
    report["duplicates"] = _duplicates(abs_root, candidates, stores, cancel)
    for store in stores.values():
        if store["kind"] == "trash":
            store.pop("duplicate_files", None)
        report["stores"].append(store)
    report["files"] = sum(s["files"] for s in report["stores"])
    report["bytes"] = sum(s["bytes"] for s in report["stores"])
    return report


def scan_storage(locations: Dict[str, Tuple[Path, Optional[Iterable[str]], Iterable[str]]], *,
                 cancel: Any = None) -> Dict[str, Any]:
    """``locations``: name -> (root, entries or None, trash names)."""
    started = time.time()
    out = [scan_location(name, root, entries, trash=trash, cancel=cancel)
           for name, (root, entries, trash) in locations.items()]
    return {"generated_at": started, "duration_seconds": round(time.time() - started, 3),
            "locations": out,
            "totals": {"files": sum(loc.get("files", 0) for loc in out),
                       "bytes": sum(loc.get("bytes", 0) for loc in out)}}


# -- the last report (in memory; a scan is cheap to repeat) ------------------

_LOCK = threading.Lock()
_STATE: Dict[str, Any] = {"report": None, "job_id": None}


def last_report() -> Optional[Dict[str, Any]]:
    with _LOCK:
        return _STATE["report"]


def remember(report: Dict[str, Any]) -> None:
    with _LOCK:
        _STATE["report"] = report


def job_id(value: Optional[str] = None) -> Optional[str]:
    with _LOCK:
        if value is not None:
            _STATE["job_id"] = value
        return _STATE["job_id"]
