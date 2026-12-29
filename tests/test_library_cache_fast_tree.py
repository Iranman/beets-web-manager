"""C2: the cold-cache fast tree is built once per cache generation.

Before, every Library open on a cold cache (after a start or an import) rebuilt
the whole engine-only tree, so the second open, arriving while the background
reconcile was still running, paid the full build again (18 s at 50k tracks).
"""
import threading
import time
import unittest
from unittest import mock

import backend.library_service as ls
from backend.library_cache import LibraryCache


class FastTreeTests(unittest.TestCase):
    def test_built_once_until_store_or_invalidate(self):
        cache = LibraryCache()
        build = mock.Mock(side_effect=lambda: {"n": build.call_count})
        self.assertEqual(cache.fast_tree(build), {"n": 1})
        self.assertEqual(cache.fast_tree(build), {"n": 1})
        cache.invalidate()
        self.assertEqual(cache.fast_tree(build), {"n": 2})
        cache.store({"full": True})
        self.assertIsNone(cache.fast)  # memory released once the full tree lands
        self.assertEqual(build.call_count, 2)

    def test_concurrent_cold_loads_share_one_build(self):
        cache = LibraryCache()
        calls = []

        def build():
            calls.append(1)
            time.sleep(0.2)
            return {"ok": True}

        out = []
        threads = [threading.Thread(target=lambda: out.append(cache.fast_tree(build))) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(out, [{"ok": True}] * 4)

    def test_tree_built_across_an_invalidate_is_not_kept(self):
        cache = LibraryCache()

        def build():
            cache.invalidate()  # a mutation lands while the tree is building
            return {"stale": True}

        self.assertEqual(cache.fast_tree(build), {"stale": True})
        self.assertIsNone(cache.fast)

    def test_failed_build_is_not_cached(self):
        cache = LibraryCache()
        with self.assertRaises(RuntimeError):
            cache.fast_tree(mock.Mock(side_effect=RuntimeError("engine offline")))
        self.assertEqual(cache.fast_tree(lambda: {"ok": True}), {"ok": True})

    def test_page_load_reuses_the_cold_tree(self):
        cache = LibraryCache()
        fast = {"ok": True, "artists": [], "stats": {}, "reconciled": False, "reconciling": True}
        with mock.patch.object(ls, "library_cache", cache), \
             mock.patch.object(ls, "_build_library_payload_fast", return_value=fast) as build, \
             mock.patch.object(ls, "_start_library_snapshot_job") as start:
            ls._get_library_payload(block=False)
            ls._get_library_payload(block=False)
        self.assertEqual(build.call_count, 1)
        start.assert_not_called()  # the scheduler tick builds the snapshot, never a page load


if __name__ == "__main__":
    unittest.main()
