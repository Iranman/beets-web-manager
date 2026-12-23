"""0.7.0 Find Music follow-ups: the GET default page (#385 F3), no GET
refresh, and a finished download patching the snapshot instead of forcing a
full rebuild (F2, ARCH-028). Library and Lidarr are faked."""
import contextlib
import json
import threading
import unittest
from unittest import mock

import tests.test_acquisition_queue_cache as base
from tests.test_acquisition_queue_cache import _CacheCase, _wanted
from tests._batch_slot import free_download_all_slot


def setUpModule():
    base.setUpModule()


def _acq():
    return base.acq


def _builds(store):
    return [j for j in store.all() if j.metadata.get("type") == "acquisition-queue-build"]


class GetDefaultsTests(_CacheCase):
    def test_absent_limit_is_one_page_of_500(self):
        self.wanted = [_wanted(i) for i in range(1, 601)]
        self._build()
        status, body = self._get()
        self.assertEqual((status, len(body["items"]), body["limit"], body["total"]), (200, 500, 500, 600))
        _, rest = self._get("?offset=500")
        self.assertEqual(len(rest["items"]), 100)

    def test_get_refresh_param_starts_no_build(self):
        self._build()
        before = len(_builds(self.store))
        status, _ = self._get("?refresh=1&limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(_builds(self.store)), before)


class DownloadPatchTests(_CacheCase):
    def setUp(self):
        super().setUp()
        self.wanted = [_wanted(i) for i in range(1, 6)]
        self._build()
        self.rows = _acq().acquisition_queue_snapshot()[0]["items"]

    def _refresh(self, **body):
        res = self.client.post("/api/acquisition/queue/refresh", json=body)
        return res.status_code, res.get_json()

    def test_mark_done_drops_the_row_and_persists(self):
        row = self.rows[1]
        self.assertEqual(_acq().acquisition_queue_mark_done(mbid=row["mbid"].upper()), 1)
        snap = _acq().acquisition_queue_snapshot()[0]
        self.assertNotIn(row["key"], [r["key"] for r in snap["items"]])
        self.assertEqual(snap["counts"]["all"], 4)
        on_disk = json.loads(self.cache_file.read_text(encoding="utf-8"))
        self.assertEqual(len(on_disk["items"]), 4)
        self.assertEqual(self._get("?limit=10")[1]["total"], 4)

    def test_refresh_after_a_download_reuses_the_list_once(self):
        builds = len(_builds(self.store))
        _acq().acquisition_queue_mark_done(keys=[self.rows[0]["key"]])
        status, body = self._refresh(after_download=True)
        self.assertEqual((status, body["reused"], body["job_id"]), (200, True, None))
        self.assertEqual(len(_builds(self.store)), builds)
        # A second automatic refresh in the window rebuilds.
        status, body = self._refresh(after_download=True)
        self.assertEqual((status, body["reused"]), (202, False))
        self.store.get(body["job_id"])._thread.join(10)

    def test_a_user_refresh_in_the_window_always_builds(self):
        # QA #398 N5: only the automatic post-download refresh may reuse.
        _acq().acquisition_queue_mark_done(keys=[self.rows[0]["key"]])
        for body in ({}, {"after_download": "true"}, {"after_download": 1}):
            status, res = self._refresh(**body)
            self.assertEqual((status, res["reused"]), (202, False), body)
            self.store.get(res["job_id"])._thread.join(10)
            _acq().acquisition_queue_mark_done(keys=[self.rows[0]["key"]])

    def test_a_run_of_single_downloads_causes_no_rebuild(self):
        builds = len(_builds(self.store))
        for row in self.rows[:4]:
            _acq().acquisition_queue_mark_done(mbid=row["mbid"])
            self.assertEqual(self._refresh(after_download=True)[1]["reused"], True)
        self.assertEqual(len(_builds(self.store)), builds)
        self.assertEqual(len(_acq().acquisition_queue_snapshot()[0]["items"]), 1)

    def test_no_matching_row_does_not_swallow_a_refresh(self):
        _acq().acquisition_queue_mark_done(mbid="https://musicbrainz.org/release-group/none")
        status, body = self._refresh(after_download=True)
        self.assertEqual((status, body["reused"]), (202, False))
        self.store.get(body["job_id"])._thread.join(10)

    def test_build_running_during_the_download_does_not_bring_the_row_back(self):
        gate, release = threading.Event(), threading.Event()
        _acq().get_library_payload.side_effect = lambda **kw: (gate.set(), release.wait(10), self.library)[2]
        # The build revalidates a marked row with a fresh library read (#889
        # review round 8); here that read shows the album complete.
        complete = mock.patch.object(_acq(), "_acq_row_complete_now", return_value=True)
        complete.start()
        self.addCleanup(complete.stop)
        job_id, _ = _acq().start_acquisition_queue_build(force=True)
        gate.wait(5)
        _acq().acquisition_queue_mark_done(mbid=self.rows[2]["mbid"])
        release.set()
        self.store.get(job_id)._thread.join(10)
        keys = [r["key"] for r in _acq().acquisition_queue_snapshot()[0]["items"]]
        self.assertEqual(len(keys), 4)
        self.assertNotIn(self.rows[2]["key"], keys)
        # A build that starts after the download includes whatever the library says.
        self._build(force=True)
        self.assertEqual(len(_acq().acquisition_queue_snapshot()[0]["items"]), 5)

    def _build_paused_before_its_library_read(self):
        gate, release = threading.Event(), threading.Event()
        _acq().get_library_payload.side_effect = lambda **kw: (gate.set(), release.wait(10), self.library)[2]
        job_id, _ = _acq().start_acquisition_queue_build(force=True)
        self.assertTrue(gate.wait(5))
        return job_id, release

    def _library_after(self, row, missing):
        """The library as the build's revalidation reads it: album 13 holds the row's group."""
        rgid = row["wanted"]["mb_releasegroupid"]
        check = {"check": "verified", "expected": 10, "in_library": 10 - missing, "missing": [{}] * missing}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict",
                                              side_effect=lambda rg: [{"id": 13}] if rg == rgid else []))
        stack.enter_context(mock.patch.object(_acq(), "_acq_verify_in_library", return_value=check))

    def test_an_album_incomplete_again_stays_after_a_build_that_read_it_later(self):
        """#889 review round 8 (invariant II): a build pauses before its
        library read; the album completes (marker), then loses a track; the
        build resumes. Its row stays: only a read taken after the completion
        that shows it complete may remove it."""
        row = self.rows[2]
        job_id, release = self._build_paused_before_its_library_read()
        _acq().acquisition_queue_mark_done(mbid=row["mbid"])  # the download verified it complete
        self._library_after(row, missing=1)                    # then a track was deleted
        release.set()
        self.store.get(job_id)._thread.join(10)
        self.assertIn(row["key"], [r["key"] for r in _acq().acquisition_queue_snapshot()[0]["items"]])

    def test_a_marked_album_the_library_still_shows_complete_leaves_the_rebuilt_list(self):
        row = self.rows[2]
        job_id, release = self._build_paused_before_its_library_read()
        _acq().acquisition_queue_mark_done(mbid=row["mbid"])
        self._library_after(row, missing=0)
        release.set()
        self.store.get(job_id)._thread.join(10)
        self.assertNotIn(row["key"], [r["key"] for r in _acq().acquisition_queue_snapshot()[0]["items"]])

    def test_a_second_completion_after_an_incomplete_read_is_read_again(self):
        """#889 review round 10: the build reads a marked row while the album
        is still incomplete; a second verified completion arrives before the
        publish. The row must be read again, and leaves the list."""
        row = self.rows[2]
        job_id, release = self._build_paused_before_its_library_read()
        _acq().acquisition_queue_mark_done(mbid=row["mbid"])        # first completion marker
        reads = []

        def read(r):
            reads.append(r["key"])
            if len(reads) == 1:                                      # incomplete at this read...
                _acq().acquisition_queue_mark_done(keys=[row["key"]])  # ...then completed and verified
                return False
            return True
        with mock.patch.object(_acq(), "_acq_row_complete_now", side_effect=read):
            release.set()
            self.store.get(job_id)._thread.join(10)
        self.assertEqual(reads, [row["key"], row["key"]])
        self.assertNotIn(row["key"], [r["key"] for r in _acq().acquisition_queue_snapshot()[0]["items"]])

    def test_a_marker_at_the_publish_boundary_is_never_lost(self):
        """#889 review round 9: a completion marker that arrives right after
        the build's last "nothing left to check" pass must not slip past the
        publish. The queue lock is wrapped so the marker lands the moment the
        build first lets go of it after its library read."""
        row = self.rows[2]
        acq, real = _acq(), _acq()._acq_queue_lock
        state = {"read": False, "armed": True, "fired": False}
        main = threading.current_thread()

        class Boundary:
            def __enter__(self):
                real.acquire()
                return self

            def __exit__(self, *_exc):
                real.release()
                if state["read"] and state["armed"] and threading.current_thread() is not main:
                    state.update(armed=False, fired=True)
                    acq.acquisition_queue_mark_done(mbid=row["mbid"])  # verified complete just now
                return False
        _acq().get_library_payload.side_effect = lambda **kw: (state.update(read=True), self.library)[1]
        with mock.patch.object(acq, "_acq_queue_lock", Boundary()), \
                mock.patch.object(acq, "_acq_row_complete_now", return_value=True):
            self._build(force=True)
        self.assertTrue(state["fired"])
        self.assertNotIn(row["key"], [r["key"] for r in acq.acquisition_queue_snapshot()[0]["items"]])

    def test_download_job_wrapper_marks_only_an_album_that_entered_the_library(self):
        # QA #398 N6: shapes the download job returns. Only the reimport job's
        # album_ids prove the album is in the library; a Pending Review outcome
        # (the child raises, so no import_result), an in-place repair (None), an
        # already-complete album and "no useful missing tracks" do not.
        row = self.rows[0]
        not_entered = (
            {"aldir": "/d"},
            {"imported": True},
            {"imported": True, "already_complete": True, "existing_album_id": 3},
            {"imported": True, "import_result": None},
            {"imported": True, "import_result": {"status": "no_useful_missing_tracks", "existing_album_id": 3}},
            {"imported": True, "import_result": {"job_id": "c", "status": "success",
                                                 "result_inferred_from_log": True}},
            {"imported": True, "import_result": {"album_ids": [], "aldir": "/d"}},
        )
        for result in not_entered:
            wrapped = _acq()._mark_queue_done_after(lambda log, cancel=None, r=result: r, mbid=row["mbid"],
                                                    album_id=0)
            wrapped([])
            self.assertEqual(len(_acq().acquisition_queue_snapshot()[0]["items"]), 5, result)
        entered = {"imported": True, "import_result": {"album_ids": [7], "item_ids": [], "aldir": "/d",
                                                       "mb_albumid": row["mbid"], "existing_album_id": 0}}
        wrapped = _acq()._mark_queue_done_after(lambda log, cancel=None: entered, mbid=row["mbid"], album_id=0)
        # #889 review round 3: and only once the album reads back complete.
        with mock.patch.object(_acq(), "_acq_verify_in_library",
                               return_value={"check": "verified", "expected": 9, "in_library": 9, "missing": []}):
            wrapped([])
        self.assertEqual(len(_acq().acquisition_queue_snapshot()[0]["items"]), 4)

    def test_download_all_marks_its_successes(self):
        started = mock.Mock(return_value=mock.Mock(job_id="batch"))
        self.addCleanup(free_download_all_slot)  # in case the job body below never runs
        with mock.patch.object(base.routes.jobs, "start_python", started):
            res = self.client.post("/api/acquisition/download-all",
                                   json={"keys": [self.rows[0]["key"], self.rows[1]["key"],
                                                  self.rows[2]["key"]]})
        self.assertEqual(res.status_code, 200, res.get_json())
        job_fn = started.call_args.args[0]
        # Imported into the library; failed; succeeded but only went to Pending Review / repair.
        outcomes = iter([{"aldir": "/a", "imported": True, "import_result": {"album_ids": [9]}},
                         RuntimeError("no source"),
                         {"aldir": "/c", "imported": True, "import_result": None}])

        def wait(*_a, **_kw):
            out = next(outcomes)
            if isinstance(out, Exception):
                raise out
            return out
        with mock.patch.object(base.acq, "_acq_start_download_job", return_value="child"), \
                mock.patch.object(base.acq, "_wait_for_child_job", side_effect=wait), \
                mock.patch.object(base.acq, "_invalidate_lib_cache"), \
                mock.patch.object(base.acq, "_save_acq_download_all_last"), \
                mock.patch.object(base.acq, "_acq_verify_in_library",
                                  return_value={"check": "verified", "expected": 9, "in_library": 9,
                                                "missing": [], "error": ""}), \
                mock.patch.object(base.acq, "_acq_pending_review_for", return_value=None), \
                mock.patch.object(base.routes.job_contract, "enter"):
            totals = job_fn([], threading.Event(), lambda **kw: None)
        self.assertEqual((totals["success"], totals["failed"]), (2, 1))
        keys = [r["key"] for r in _acq().acquisition_queue_snapshot()[0]["items"]]
        self.assertNotIn(self.rows[0]["key"], keys)
        self.assertIn(self.rows[1]["key"], keys)
        self.assertIn(self.rows[2]["key"], keys)
        self.assertEqual(self._refresh(after_download=True)[1]["reused"], True)


if __name__ == "__main__":
    unittest.main()
