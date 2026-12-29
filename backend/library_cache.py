"""Process-wide Library payload cache and playlist library index (ARCH-001).

These were module globals in app.py that several functions rebound with
`global`. Rebinding cannot cross module boundaries (a re-exported name is a
snapshot), so the state lives on one shared object that every service module
reads, stores and invalidates in place.

The payload is the Library snapshot (backend/library_snapshot.py): it is kept
while a library change is applied in the background. A change calls
``mark_changed`` (never ``invalidate``), which records which folders it
touched; the snapshot job takes those with ``take_pending`` and updates only
them. ``invalidate`` drops everything and is only for tests and resets.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Iterable, Optional, Set, Tuple


class LibraryCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.payload: Optional[dict] = None
        self.ts: float = 0.0
        self.generation: int = 1
        # Engine-only tree served while there is no snapshot yet (library_service).
        # Dropped by store()/invalidate()/mark_changed(), so it never outlives the
        # generation it was built for.
        self.fast: Optional[dict] = None
        self._fast_build_lock = threading.Lock()
        self.playlist_index_lock = threading.Lock()
        self.playlist_index: Dict[str, Any] = {"generation": 0, "mtime": 0.0, "index": None}
        # Changes not yet applied to the snapshot: ``_pending`` is set by any
        # change, ``_pending_paths`` holds the paths a caller named (a change
        # with no paths is found from Beets and the folder dates instead).
        self._pending = False
        self._pending_paths: Set[str] = set()

    def snapshot(self) -> Tuple[Optional[dict], float]:
        with self._lock:
            return self.payload, self.ts

    def store(self, payload: dict, ts: Optional[float] = None) -> None:
        """Make ``payload`` the served snapshot. ``ts`` is when it was built
        (a snapshot loaded from disk keeps its own time)."""
        with self._lock:
            self.payload = payload
            self.ts = time.time() if ts is None else float(ts)
            self.generation += 1
            self.fast = None

    def fast_tree(self, build: Callable[[], dict]) -> dict:
        """The no-snapshot fast tree, built at most once per generation. Page
        loads that arrive while it is building wait for that build instead of
        each starting their own (the second Library open after a cold start or
        an import used to rebuild the whole tree again, #C2)."""
        with self._fast_build_lock:
            with self._lock:
                if self.fast is not None:
                    return self.fast
                generation = self.generation
            payload = build()
            with self._lock:
                if self.generation == generation:  # not stored/invalidated meanwhile
                    self.fast = payload
            return payload

    def _reset_playlist_index(self) -> None:
        with self.playlist_index_lock:
            self.playlist_index = {"generation": 0, "mtime": 0.0, "index": None}

    def mark_changed(self, paths: Optional[Iterable[Any]] = None) -> None:
        """A library change: keep serving the snapshot and queue a targeted
        update. ``paths`` (files or folders) name what changed on disk, when
        the caller knows; anything else is found by the update itself."""
        with self._lock:
            self.generation += 1
            self.fast = None
            self._pending = True
            for p in paths or ():
                text = str(p or "").strip()
                if text:
                    self._pending_paths.add(text)
        self._reset_playlist_index()

    def has_pending(self) -> bool:
        with self._lock:
            return self._pending

    def take_pending(self) -> Tuple[bool, Set[str]]:
        """Claim every change recorded so far: ``(any_change, named_paths)``.
        A change recorded after this call stays pending for the next update."""
        with self._lock:
            pending, paths = self._pending, self._pending_paths
            self._pending, self._pending_paths = False, set()
            return pending, paths

    def requeue(self, paths: Iterable[str]) -> None:
        """Put back changes an update claimed but could not apply."""
        with self._lock:
            self._pending = True
            self._pending_paths.update(paths)

    def invalidate(self) -> None:
        """Drop the snapshot and every pending change (tests and resets only)."""
        with self._lock:
            self.payload = None
            self.ts = 0.0
            self.generation += 1
            self.fast = None
            self._pending = False
            self._pending_paths = set()
        self._reset_playlist_index()


library_cache = LibraryCache()
