"""Process-wide Library payload cache and playlist library index (ARCH-001).

These were module globals in app.py that several functions rebound with
`global`. Rebinding cannot cross module boundaries (a re-exported name is a
snapshot), so the state lives on one shared object that every service module
reads, stores and invalidates in place.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple


class LibraryCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.payload: Optional[dict] = None
        self.ts: float = 0.0
        self.generation: int = 1
        # Engine-only tree served while the cache is cold (library_service).
        # Dropped by store()/invalidate(), so it never outlives the generation
        # it was built for.
        self.fast: Optional[dict] = None
        self._fast_build_lock = threading.Lock()
        self.playlist_index_lock = threading.Lock()
        self.playlist_index: Dict[str, Any] = {"generation": 0, "mtime": 0.0, "index": None}

    def snapshot(self) -> Tuple[Optional[dict], float]:
        with self._lock:
            return self.payload, self.ts

    def store(self, payload: dict) -> None:
        with self._lock:
            self.payload = payload
            self.ts = time.time()
            self.generation += 1
            self.fast = None

    def fast_tree(self, build: Callable[[], dict]) -> dict:
        """The cold-cache fast tree, built at most once per generation. Page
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

    def invalidate(self) -> None:
        with self._lock:
            self.payload = None
            self.ts = 0.0
            self.generation += 1
            self.fast = None
        with self.playlist_index_lock:
            self.playlist_index = {"generation": 0, "mtime": 0.0, "index": None}


library_cache = LibraryCache()
