"""Beets item paths versus the mounted music folder (community report C7).

A Beets database created on another machine stores that machine's paths
(``/home/x/Music/Artist/Album/01.flac``) while this container mounts the same
files at MUSIC_ROOT (``/music/Artist/Album/01.flac``). Without this, the
library walk listed every file twice: once as "not imported" (the disk file
matched no Beets path) and once as "missing" (the Beets path did not exist),
so a 12-track album showed 24 tracks.

PathRootResolver finds where such a stored path's file is under MUSIC_ROOT,
read-only: it never changes a Beets path. Callers show the row as one track
whose stored path is unavailable (status "path_unavailable", reason
"outside_music_root") and report the foreign root in diagnostics. Pure
filesystem code: no Beets, no app imports.
"""
from __future__ import annotations

import os
import unicodedata
from collections import Counter
from typing import Callable, Dict, List, Tuple

# Statuses of rows that are not "on disk but not imported".
_NOT_LEFTOVER_STATUSES = frozenset({"path_unavailable", "missing_file", "other_album", "expected_missing"})


def _slashes(text: str) -> str:
    """'/' separators (a string edit, not a filesystem rename)."""
    return (text or "").replace(os.sep, "/")


def path_key(path: str) -> str:
    """Lookup key for a path: '/' separators and NFC Unicode, so a macOS-made
    NFD database path matches the NFC name a Linux directory listing returns."""
    return unicodedata.normalize("NFC", _slashes(path))


def _norm_root(root: str) -> str:
    text = _slashes(str(root)).rstrip("/")
    return text or "/"


def is_not_imported(track: Dict) -> bool:
    """A disk file with no Beets item: the one row that counts as not imported."""
    return (not track.get("ok") and not track.get("missing")
            and track.get("status") not in _NOT_LEFTOVER_STATUSES)


def is_file_present(track: Dict) -> bool:
    """The audio is on disk (imported, imported elsewhere, or found under the
    music folder while Beets stores another path): nothing to download."""
    return bool(track.get("ok") and not track.get("missing")) or track.get("status") == "path_unavailable"


class PathRootResolver:
    """Map Beets paths stored outside MUSIC_ROOT onto files under it.

    One instance per build or request: directory answers are cached for its
    lifetime only, so a folder created later is seen by the next one.
    ``dir_exists``/``file_exists`` let the library walk reuse its own cached
    directory listings instead of extra stat calls."""

    def __init__(self, music_root: str,
                 dir_exists: Callable[[str], bool] = os.path.isdir,
                 file_exists: Callable[[str], bool] = os.path.isfile,
                 max_probes: int = 500) -> None:
        self.root = _norm_root(music_root)
        self._dir_exists = dir_exists
        self._file_exists = file_exists
        self._probes_left = max_probes
        self._dirs: Dict[str, Tuple[str, str]] = {}   # stored dir -> (mounted dir, foreign root)
        self.found_by_root: Counter = Counter()       # foreign root -> files found under MUSIC_ROOT
        self.unresolved_by_root: Counter = Counter()  # top folders of stored paths with no file found
        self.outside_root = 0

    def absolute(self, raw: str) -> str:
        """The stored path made absolute against MUSIC_ROOT (Beets' own rule)."""
        raw = _slashes(raw)
        if raw and not raw.startswith("/") and not (len(raw) > 1 and raw[1] == ":"):
            return f"{self.root}/{raw}"
        return raw

    def under_root(self, abs_path: str) -> bool:
        p = path_key(abs_path)
        root = path_key(self.root)
        return root == "/" or p == root or p.startswith(root + "/")

    def locate(self, abs_path: str) -> str:
        """The file's path under MUSIC_ROOT when Beets stores it outside it,
        else ''. Paths already under MUSIC_ROOT return '' (nothing to map)."""
        abs_path = _slashes(abs_path)
        if not abs_path or self.under_root(abs_path):
            return ""
        self.outside_root += 1
        parent, _sep, name = abs_path.rpartition("/")
        if parent not in self._dirs:
            self._dirs[parent] = self._map_dir(parent)
        mounted, foreign = self._dirs[parent]
        if mounted and self._file_exists(f"{mounted}/{name}"):
            self.found_by_root[foreign] += 1
            return f"{mounted}/{name}"
        self.unresolved_by_root["/".join(parent.split("/")[:4]) or "/"] += 1
        return ""

    def _map_dir(self, parent: str) -> Tuple[str, str]:
        for foreign in self.found_by_root:  # a root already seen: one check, no probing
            if parent == foreign or parent.startswith(foreign.rstrip("/") + "/"):
                cand = self.root + parent[len(foreign.rstrip("/")):]
                return (cand, foreign) if self._dir_exists(cand) else ("", "")
        if self._probes_left <= 0:
            return ("", "")
        self._probes_left -= 1
        parts = parent.split("/")
        # Longest suffix first: /home/x/Music/A/B tries /music/x/Music/A/B,
        # /music/Music/A/B, then /music/A/B. At least one folder is kept.
        for k in range(1, len(parts)):
            cand = "/".join([self.root, *parts[k:]])
            if self._dir_exists(cand):
                return cand, ("/".join(parts[:k]) or "/")
        return ("", "")

    def stored_candidates(self, mounted_path: str) -> List[str]:
        """Stored-path spellings of a file under MUSIC_ROOT, for each foreign root seen."""
        mounted_path = _slashes(mounted_path)
        if not mounted_path.startswith(self.root + "/"):
            return []
        rel = mounted_path[len(self.root):]
        return [foreign.rstrip("/") + rel for foreign in self.found_by_root]

    def summary(self) -> Dict:
        """Diagnostics: what failed, why, and how to fix it."""
        found = sum(self.found_by_root.values())
        unresolved = sum(self.unresolved_by_root.values())
        roots = [{"root": r, "items": n} for r, n in self.found_by_root.most_common(5)]
        lost = [{"root": r, "items": n} for r, n in self.unresolved_by_root.most_common(5)]
        message = ""
        if roots:
            top = roots[0]["root"]
            message = (
                f"Your Beets database stores {found} track path(s) under {top}, but Web Manager reads "
                f"music from {self.root}, where the same files are. Beets cannot open a file at a path "
                f"that does not exist in this container, so these tracks show as unavailable. Fix: "
                f"mount your music folder in the container at {top} and set MUSIC_ROOT={top} (and "
                f"Beets' directory: to the same path), then recreate the container. Web Manager does "
                f"not rewrite your database paths."
            )
        elif lost:
            message = (
                f"{unresolved} track path(s) in your Beets database are outside the music folder "
                f"{self.root} (for example under {lost[0]['root']}) and no matching file was found "
                f"under {self.root}. Mount the folder that holds them, or point MUSIC_ROOT at it."
            )
        return {
            "ok": not (found or unresolved),
            "music_root": self.root,
            "outside_root_items": self.outside_root,
            "found_under_music_root": found,
            "unresolved_outside_root": unresolved,
            "foreign_roots": roots,
            "unresolved_roots": lost,
            "message": message,
        }


def diagnose_paths(paths, music_root: str, **kwargs) -> Dict:
    """summary() over a list of stored Beets paths (setup diagnostics)."""
    resolver = PathRootResolver(music_root, **kwargs)
    for raw in paths:
        resolver.locate(resolver.absolute(raw if isinstance(raw, str) else os.fsdecode(raw)))
    return resolver.summary()


__all__ = ["PathRootResolver", "diagnose_paths", "is_file_present", "is_not_imported", "path_key"]
