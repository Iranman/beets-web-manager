"""Clean All "scan never finishes" regression (library-transaction safety).

Clean All's first scan tasks (library_health -> missing_files) decide which
Beets rows have a missing file by calling os.path.lexists on every library
item. Over the owner's network-mounted music root this ran as tens of thousands
of serial, un-timed syscalls, so a large/slow mount made the maintenance-runner
job hang in the stat loop and the run "never finished" -- no error, nothing in
the logs (consistent with a silent in-syscall stall).

The scan now runs through _missing_on_disk(), which bounds the whole pass to a
wall-clock budget. These tests pin the two properties that matter for safety:

  (a) a slow storm of stats does NOT run unbounded -- the scan stops at its
      budget instead of grinding through the whole (slow) library, and
  (b) a row not reached within the budget, or whose stat raises, is reported as
      NOT missing (fail-safe) -- a timeout must never flag a real file for
      removal.

Against the pre-fix un-timed serial comprehension, (a) has no ceiling. Temp
paths / fakes only; never the live library.
"""

import os
import time
import unittest
from unittest import mock

import backend.composite_workflows as cw


def _item(iid, path):
    return {"id": iid, "path": path, "album_id": 1, "title": f"t{iid}",
            "artist": "a", "album": "al"}


class BudgetParseTests(unittest.TestCase):
    def test_non_numeric_override_falls_back_to_default(self):
        """A bad WEBMANAGER_MISSING_SCAN_BUDGET_S must not crash import."""
        with mock.patch.dict(os.environ, {"WEBMANAGER_MISSING_SCAN_BUDGET_S": "soon"}):
            self.assertEqual(cw._missing_scan_budget_s(), 120.0)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WEBMANAGER_MISSING_SCAN_BUDGET_S", None)
            self.assertEqual(cw._missing_scan_budget_s(), 120.0)
        with mock.patch.dict(os.environ, {"WEBMANAGER_MISSING_SCAN_BUDGET_S": "30"}):
            self.assertEqual(cw._missing_scan_budget_s(), 30.0)


class MissingOnDiskBoundedTests(unittest.TestCase):
    def test_slow_storm_is_bounded_and_nothing_wrongly_missing(self):
        """A library of slow stats must stop at the budget, not grind through
        every row; rows beyond the budget are PRESENT, not missing."""
        def slow_present(_p):
            time.sleep(0.05)   # stand in for a slow network round-trip
            return True        # every reachable file is present

        items = [_item(i, f"/music/a{i}.mp3") for i in range(500)]  # ~25s if unbounded
        with mock.patch.object(cw.os.path, "lexists", side_effect=slow_present):
            started = time.monotonic()
            missing = cw._missing_on_disk(items, budget_s=0.3)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0, "scan did not honour its wall-clock budget")
        self.assertEqual(missing, [], "a present/unreached row was wrongly flagged missing")

    def test_rows_missing_but_past_the_budget_are_not_flagged(self):
        """Fail-safe: when the budget is spent before a row is reached, that row
        is treated as PRESENT even though its file is actually gone."""
        def slow_missing(_p):
            time.sleep(0.05)
            return False  # EVERY file is 'missing' on disk

        items = [_item(i, f"/music/gone{i}.mp3") for i in range(500)]
        with mock.patch.object(cw.os.path, "lexists", side_effect=slow_missing):
            started = time.monotonic()
            missing = cw._missing_on_disk(items, budget_s=0.3)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0)
        # Only the handful reached within 0.3s may be flagged; the rest -- though
        # genuinely missing -- must be left PRESENT rather than queued for removal.
        self.assertLess(len(missing), len(items),
                        "budget was not enforced: all rows got stat'd")

    def test_raising_stat_is_present_not_missing(self):
        """A stat that raises (flaky mount) is 'cannot tell' -> PRESENT."""
        def fake_lexists(p):
            if p == "/music/raises/x.mp3":
                raise OSError("stale NFS handle")
            return True
        items = [_item(1, "/music/raises/x.mp3"), _item(2, "/music/ok/y.mp3")]
        with mock.patch.object(cw.os.path, "lexists", side_effect=fake_lexists):
            missing = cw._missing_on_disk(items, budget_s=5)
        self.assertEqual(missing, [])

    def test_truly_missing_is_reported_and_result_is_idempotent(self):
        """A stat that cleanly returns False is the only thing flagged missing;
        the read-only scan yields the same set on a second run."""
        def fake_lexists(p):
            return not p.endswith("/gone.mp3")  # one real missing file
        items = [_item(1, "/music/here.mp3"),
                 _item(2, "/music/gone.mp3"),
                 _item(3, "/music/also_here.mp3")]
        with mock.patch.object(cw.os.path, "lexists", side_effect=fake_lexists):
            first = cw._missing_on_disk(items, budget_s=5)
            second = cw._missing_on_disk(items, budget_s=5)
        self.assertEqual([m["id"] for m in first], [2])
        self.assertEqual([m["id"] for m in first], [m["id"] for m in second])

    def test_item_without_path_is_present(self):
        items = [{"id": 1, "path": None}, {"id": 2, "path": ""}]
        with mock.patch.object(cw.os.path, "lexists", side_effect=AssertionError("must not stat")):
            self.assertEqual(cw._missing_on_disk(items, budget_s=5), [])


class _Adapter:
    """Minimal adapter for get_library_health: items + no albums."""
    def __init__(self, items):
        self._items = items

    def get_items(self, query=None):
        return list(self._items)

    def get_albums(self, query=None):
        return []


class GetLibraryHealthUsesBoundedScanTests(unittest.TestCase):
    def test_orphans_come_from_the_bounded_helper(self):
        """The real library_health scan site routes orphan detection through
        _missing_on_disk and reports only cleanly-missing rows."""
        def fake_lexists(p):
            return p != "/music/gone.mp3"
        items = [_item(1, "/music/present.mp3"),
                 _item(2, "/music/gone.mp3"),
                 _item(3, "/music/also_present.mp3")]
        with mock.patch.object(cw, "_music_root_usable", return_value=(True, "")), \
             mock.patch.object(cw.os.path, "lexists", side_effect=fake_lexists):
            report = cw.get_library_health(adapter=_Adapter(items))
        self.assertEqual(report["orphaned_item_count"], 1)
        self.assertEqual(report["orphaned_item_ids"], [2])

    def test_unusable_music_root_reports_no_orphans(self):
        """Mount gate: when the root is unusable no stat runs and nothing is
        called missing (a missing mount must not look like missing files)."""
        items = [_item(1, "/music/present.mp3")]
        with mock.patch.object(cw, "_music_root_usable", return_value=(False, "mount missing")), \
             mock.patch.object(cw.os.path, "lexists", side_effect=AssertionError("must not stat")):
            report = cw.get_library_health(adapter=_Adapter(items))
        self.assertEqual(report["orphaned_item_count"], 0)
        self.assertFalse(report["music_root_usable"])


if __name__ == "__main__":
    unittest.main()
