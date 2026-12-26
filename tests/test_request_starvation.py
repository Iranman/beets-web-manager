"""Request-worker starvation: handlers the UI polls must not do slow work
that a cached or narrower read answers.

* get_unmatched_review_items (Import's Missing IDs count, every 5 min, and the
  Review queue) read every field of every item: about 35 s for 19,200 items,
  holding the GIL. Album items are now a projected read; only singletons are
  read in full.
* _binary_status ran ``ffmpeg -version`` / ``ffprobe -version`` (5 s timeout
  each, twice per /api/ytdlp/status) on every call.
"""
import subprocess
import unittest
from unittest import mock

import backend.composite_workflows as cw
import backend.setup_service as setup_service


class _Adapter:
    """Refuses the unqualified full item read the old code made."""

    def __init__(self, items, albums):
        self.items, self.albums, self.calls = items, albums, []

    def get_items(self, query=None):
        self.calls.append(("get_items", query))
        if list(query or []) != ["singleton:true"]:
            raise AssertionError("full item read")
        return [dict(i) for i in self.items if i.get("album_id") is None]

    def get_fields(self, entity, fields):
        self.calls.append(("get_fields", entity, tuple(fields)))
        return [{k: i.get(k) for k in ("id", *fields)} for i in self.items]

    def get_albums(self, query=None):
        return [dict(a) for a in self.albums]


class UnmatchedReviewItemsReadTests(unittest.TestCase):
    def test_album_items_are_projected_and_singletons_full(self):
        items = [
            {"id": 1, "album_id": 1, "track": 2, "path": "A/X/02.flac", "title": "b", "comments": "x" * 1000},
            {"id": 2, "album_id": 1, "track": 1, "path": "A/X/01.flac", "title": "a"},
            {"id": 3, "album_id": 2, "track": 1, "path": "A/Y/01.flac"},
            {"id": 4, "album_id": None, "mb_trackid": "", "title": "Loose", "path": "L/1.mp3", "added": 2},
            {"id": 5, "album_id": None, "mb_trackid": "rec", "title": "Known", "path": "L/2.mp3", "added": 1},
        ]
        albums = [{"id": 1, "album": "X", "added": 5}, {"id": 2, "album": "Y", "mb_albumid": "r",
                                                         "mb_releasegroupid": "g", "added": 1}]
        ad = _Adapter(items, albums)
        out = cw.get_unmatched_review_items(adapter=ad, limit=0)
        self.assertEqual([(a["id"], a["first_item_id"], a["first_item_path"], a["tracks"]) for a in out["albums"]],
                         [(1, 2, "A/X/01.flac", 2)])
        self.assertEqual(out["singletons"], [items[3]])  # the full row, unchanged
        self.assertIn(("get_fields", "item", ("album_id", "track", "path")), ad.calls)


class BinaryStatusCacheTests(unittest.TestCase):
    def setUp(self):
        setup_service._binary_status_cache.clear()
        self.addCleanup(setup_service._binary_status_cache.clear)

    def test_probe_runs_once_per_ttl_including_failures(self):
        runs = []

        def slow(*a, **kw):
            runs.append(a[0])
            raise subprocess.TimeoutExpired(a[0], 5)

        clock = [1000.0]
        with mock.patch.object(setup_service.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                mock.patch.object(setup_service.subprocess, "run", side_effect=slow), \
                mock.patch.object(setup_service.time, "monotonic", side_effect=lambda: clock[0]):
            first = setup_service._binary_status("ffmpeg")
            second = setup_service._binary_status("ffmpeg")
            self.assertEqual(len(runs), 1)
            self.assertEqual(first, second)
            self.assertFalse(second["available"])
            second["available"] = True  # a caller's copy never changes the cache
            self.assertFalse(setup_service._binary_status("ffmpeg")["available"])
            clock[0] += setup_service._BINARY_STATUS_FAILURE_TTL_SECONDS + 1
            setup_service._binary_status("ffmpeg")
            self.assertEqual(len(runs), 2)

    def test_failure_is_cached_60_seconds_success_10_minutes(self):
        outcomes = [subprocess.TimeoutExpired("ffmpeg", 5),
                    mock.Mock(returncode=0, stdout="ffmpeg version 6.1", stderr="")]
        runs = []

        def run(*a, **kw):
            runs.append(a[0])
            out = outcomes[min(len(runs), len(outcomes)) - 1]
            if isinstance(out, Exception):
                raise out
            return out

        clock = [1000.0]
        with mock.patch.object(setup_service.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                mock.patch.object(setup_service.subprocess, "run", side_effect=run), \
                mock.patch.object(setup_service.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertFalse(setup_service._binary_status("ffmpeg")["available"])  # timed out
            clock[0] += 59
            self.assertFalse(setup_service._binary_status("ffmpeg")["available"])  # cached failure
            self.assertEqual(len(runs), 1)
            clock[0] += 2  # 61 s after the failure: probe again
            self.assertTrue(setup_service._binary_status("ffmpeg")["available"])
            self.assertEqual(len(runs), 2)
            clock[0] += 599  # a success is kept for 10 minutes
            self.assertTrue(setup_service._binary_status("ffmpeg")["available"])
            self.assertEqual(len(runs), 2)
            clock[0] += 2
            setup_service._binary_status("ffmpeg")
            self.assertEqual(len(runs), 3)


if __name__ == "__main__":
    unittest.main()
