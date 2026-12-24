"""The Lidarr wanted list never holds a request thread, and a slow or failed
Lidarr keeps its last good list (labelled) instead of showing an empty one.

Production showed "Lidarr wanted-list fetch exceeded its 600s budget" while
waitress queued requests. GET /api/wanted/lidarr ran the whole paged fetch
(up to LIDARR_WANTED_DEADLINE_SECONDS plus one page's retry) on the request
thread, and a failed Find Music build dropped every Lidarr-only album.
Lidarr is faked: success, slow/timeout, provider down and bad data.
"""
import threading
import time
import unittest
from unittest import mock

import tests.test_acquisition_queue_cache as base
from tests._batch_slot import free_download_all_slot
from tests.test_acquisition_queue_cache import _CacheCase, _wanted

LOCAL_LIBRARY = {"ok": True, "library_version": 4, "artists": [
    {"name": "Local Artist", "albums": [
        {"albumartist": "Local Artist", "album": "Local Album", "year": 2002,
         "album_id": 7, "aldir": "/m/Local Artist/Local Album", "track_count": 10,
         "tracks": [], "mb_albumid": "bbbbbbbb-0000-4000-8000-000000000000",
         "mb_releasegroupid": "aaaaaaaa-0000-4000-8000-000000000000"}]}]}

TIMEOUT = "Lidarr did not respond in time (wanted list)"
DOWN = "Could not reach Lidarr"
BAD = "Lidarr returned an unexpected response"


def setUpModule():
    base.setUpModule()


def _acq():
    return base.acq


class WantedRouteDoesNotHoldARequestThreadTests(_CacheCase):
    def setUp(self):
        super().setUp()
        import routes_lidarr
        patcher = mock.patch.object(routes_lidarr, "_lidarr_config_error", return_value="")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _wanted_get(self):
        res = self.client.get("/api/wanted/lidarr")
        return res.status_code, res.get_json()

    def test_success_is_served_from_the_snapshot(self):
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        calls = len(self.fetch_calls)
        status, body = self._wanted_get()
        self.assertEqual((status, body["ok"], body["total"], body["stale"]), (200, True, 3, False))
        self.assertEqual([row["lidarr_id"] for row in body["missing"]], [1, 2, 3])
        self.assertEqual(body["lidarr"]["state"], "available")
        self.assertEqual(len(self.fetch_calls), calls)  # the request did not fetch

    def test_slow_lidarr_does_not_hold_the_request_thread(self):
        # Before: the route itself paged Lidarr, so it took as long as the fetch.
        self.wanted = [_wanted(1)]
        self._build()
        release = threading.Event()
        self.addCleanup(release.set)
        slow = self._fetch

        def blocking_fetch(**kwargs):
            release.wait(10)  # a Lidarr that does not answer
            return slow(**kwargs)

        _acq()._acq_fetch_lidarr_wanted.side_effect = blocking_fetch
        snap = dict(_acq()._acq_queue["snapshot"])
        snap["built_at"] = snap["lidarr_fetched_at"] = 1.0  # stale: the GET starts a background rebuild
        _acq()._acq_queue["snapshot"] = snap
        started = time.monotonic()
        status, body = self._wanted_get()
        held = time.monotonic() - started
        self.assertLess(held, 2.0)
        self.assertEqual((status, body["total"], body["stale"]), (200, 1, True))
        self.assertTrue(body["lidarr"]["refreshing"])
        self.assertTrue(body["lidarr"]["job_id"])
        release.set()
        self.store.get(body["lidarr"]["job_id"])._thread.join(10)

    def test_nothing_fetched_yet_is_pending_not_an_empty_list(self):
        release = self._hold_builds()
        status, body = self._wanted_get()
        self.assertEqual((status, body["ok"], body["pending"], body["total"]), (202, False, True, None))
        self.assertTrue(body["lidarr"]["job_id"])
        release.set()
        self.store.get(body["lidarr"]["job_id"])._thread.join(10)

    def test_failure_without_a_good_fetch_is_a_fixed_error(self):
        for reason in (TIMEOUT, DOWN, BAD):
            with self.subTest(reason=reason):
                _acq()._acq_queue.update(snapshot=None, loaded=True)
                self.wanted_error = reason
                self._build(force=True)
                status, body = self._wanted_get()
                self.assertEqual((status, body["ok"], body["error"], body["total"]), (502, False, reason, 0))

    def test_failure_after_a_good_fetch_serves_it_labelled_stale(self):
        for reason in (TIMEOUT, DOWN, BAD):
            with self.subTest(reason=reason):
                self.wanted_error = ""
                self.wanted = [_wanted(i) for i in range(1, 6)]
                self._build(force=True)
                good_at = _acq()._acq_queue["snapshot"]["lidarr_fetched_at"]
                self.wanted_error = reason
                self._build(force=True)
                status, body = self._wanted_get()
                self.assertEqual((status, body["ok"], body["total"], body["stale"], body["error"]),
                                 (200, True, 5, True, reason))
                self.assertEqual(body["lidarr"]["state"], "unavailable")
                self.assertTrue(body["lidarr"]["rows_from_last_good"])
                self.assertEqual(body["lidarr"]["last_good"]["fetched_at"], good_at)

    def test_reconstructed_rows_are_reported_stale(self):  # QA #921 F4
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        snap = dict(_acq()._acq_queue["snapshot"])
        snap.pop("lidarr_rows")
        _acq()._acq_queue["snapshot"] = snap
        status, body = self._wanted_get()
        self.assertEqual((status, body["total"], body["stale"], body["lidarr"]["rows_reconstructed"]),
                         (200, 3, True, True))


class FindMusicKeepsTheLastGoodLidarrListTests(_CacheCase):
    def test_a_failed_fetch_keeps_the_lidarr_rows_and_labels_them(self):
        self.wanted = [_wanted(i) for i in range(1, 11)]
        self._build()
        for reason in (TIMEOUT, DOWN, BAD):
            with self.subTest(reason=reason):
                self.wanted_error = reason
                job = self._build(force=True)
                self.assertEqual(job.status, "success", job.log)
                self.assertTrue(any("keeping the last good Lidarr list (10 album(s))" in line for line in job.log))
                status, body = self._get("?limit=50")
                self.assertEqual((status, body["total"]), (200, 10))  # was 0: every Lidarr row dropped
                self.assertEqual(body["lidarr"]["state"], "unavailable")
                self.assertTrue(body["lidarr"]["rows_from_last_good"])
                self.assertEqual(body["lidarr"]["last_good"]["wanted_count"], 10)
                self.assertIsNone(body["counts"]["lidarr"])  # still unknown, not a fresh count

    def test_a_good_fetch_replaces_the_cached_rows(self):
        self.wanted = [_wanted(i) for i in range(1, 11)]
        self._build()
        self.wanted_error = TIMEOUT
        self._build(force=True)
        self.wanted_error = ""
        self.wanted = [_wanted(1)]
        self._build(force=True)
        body = self._get("?limit=50")[1]
        self.assertEqual((body["total"], body["lidarr"]["state"], body["lidarr"]["rows_from_last_good"]),
                         (1, "available", False))

    def test_a_snapshot_from_before_the_upgrade_still_falls_back(self):
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        snap = dict(_acq()._acq_queue["snapshot"])
        snap.pop("lidarr_rows")
        snap.pop("lidarr_rows_cached")
        _acq()._acq_queue["snapshot"] = snap
        self.wanted_error = TIMEOUT
        self._build(force=True)
        self.assertEqual(self._get("?limit=50")[1]["total"], 3)

    def test_cancel_and_not_configured_never_use_the_cache(self):
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        self.wanted_error = "LIDARR_API_KEY not configured"
        self._build(force=True)
        body = self._get("?limit=50")[1]
        self.assertEqual((body["total"], body["lidarr"]["state"]), (0, "not_configured"))


class DownloadAllSkipsCachedLidarrRowsTests(_CacheCase):
    """QA #921 F2: while Lidarr is unavailable, its last good rows are shown but never
    bulk-downloaded (Lidarr may have unmonitored or deleted them since)."""

    def setUp(self):
        super().setUp()
        import routes_acquisition as routes
        self.started = mock.Mock(return_value=mock.Mock(job_id="dl"))
        patcher = mock.patch.object(routes.jobs, "start_python", self.started)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(free_download_all_slot)
        self.library = LOCAL_LIBRARY
        self.wanted = [_wanted(i) for i in range(1, 4)]

    def _download_all(self, **body):
        res = self.client.post("/api/acquisition/download-all", json=body)
        return res.status_code, res.get_json()

    def test_fresh_lidarr_rows_and_library_rows_are_taken(self):
        self._build()
        status, body = self._download_all()
        self.assertEqual((status, body["count"], body["skipped_lidarr_cached"], body["notice"]), (200, 4, 0, ""))

    def test_cached_lidarr_only_rows_are_skipped_and_library_rows_kept(self):
        self._build()
        self.wanted_error = TIMEOUT
        self._build(force=True)
        items = _acq().acquisition_queue_snapshot()[0]["items"]
        self.assertEqual(sum(bool(row.get("lidarr_cached")) for row in items), 3)
        self.assertFalse(any(row.get("lidarr_cached") for row in items if row.get("local")))
        status, body = self._download_all()
        self.assertEqual((status, body["count"], body["skipped_lidarr_cached"]), (200, 1, 3))
        self.assertEqual(body["notice"],
                         "Lidarr is unavailable; 3 Lidarr album(s) from its last list were not included.")
        self.assertEqual(self.started.call_args.kwargs["metadata"]["count"], 1)

    def test_only_cached_rows_selected_says_why(self):
        self._build()
        self.wanted_error = DOWN
        self._build(force=True)
        key = next(row["key"] for row in _acq().acquisition_queue_snapshot()[0]["items"] if row.get("lidarr_cached"))
        status, body = self._download_all(keys=[key])
        self.assertEqual((status, body["skipped_lidarr_cached"]), (400, 1))
        self.assertIn("Lidarr is unavailable", body["error"])
        self.started.assert_not_called()

    def test_a_good_fetch_clears_the_mark(self):
        self._build()
        self.wanted_error = BAD
        self._build(force=True)
        self.wanted_error = ""
        self._build(force=True)
        self.assertFalse(any(row.get("lidarr_cached") for row in _acq().acquisition_queue_snapshot()[0]["items"]))


if __name__ == "__main__":
    unittest.main()
