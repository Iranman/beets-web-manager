"""QA #921: edge cases for the snapshot-served Lidarr wanted list.

Rate limited, cancelled, imported-since, repeated failures, unmonitored-since
and concurrent GETs. Lidarr and the library are faked.
"""
import threading
import unittest

import tests.test_acquisition_queue_cache as base
from tests.test_acquisition_queue_cache import _CacheCase, _wanted

RATE = "Lidarr is rate limiting requests"
TIMEOUT = "Lidarr did not respond in time (wanted list)"


def setUpModule():
    base.setUpModule()


def _complete_album(i):
    w = _wanted(i)
    return {"albumartist": w["artist"], "album": w["album"], "year": 2001, "album_id": 100 + i,
            "aldir": f"/m/{i}", "track_count": 2, "expected_track_count": 2,
            "mb_albumid": f"{i:08d}-1111-4000-8000-000000000000",
            "mb_releasegroupid": w["mb_releasegroupid"],
            "tracks": [{"ok": True, "missing": False, "tracktotal": 2, "disc": 1},
                       {"ok": True, "missing": False, "tracktotal": 2, "disc": 1}]}


class Qa921EdgeTests(_CacheCase):
    def setUp(self):
        super().setUp()
        import routes_lidarr
        from unittest import mock
        p = mock.patch.object(routes_lidarr, "_lidarr_config_error", return_value="")
        p.start()
        self.addCleanup(p.stop)
        self.acq = base.acq

    def _wanted_get(self):
        res = self.client.get("/api/wanted/lidarr")
        return res.status_code, res.get_json()

    def test_rate_limited_keeps_last_good_and_is_labelled(self):
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        self.wanted_error = RATE
        job = self._build(force=True)
        self.assertEqual(job.status, "success", job.log)
        status, body = self._wanted_get()
        self.assertEqual((status, body["total"], body["stale"], body["error"]), (200, 3, True, RATE))
        self.assertEqual(body["lidarr"]["state"], "unavailable")
        q = self._get("?limit=50")[1]
        self.assertIsNone(q["counts"]["lidarr"])
        self.assertTrue(q["lidarr"]["rows_from_last_good"])

    def test_rate_limit_text_maps_from_a_429(self):
        import urllib.error
        exc = urllib.error.HTTPError("http://lidarr.test/x", 429, "Too Many", {}, None)
        self.assertEqual(self.acq._lidarr_wanted_error(exc), RATE)

    def test_cancelled_build_keeps_previous_snapshot_untouched(self):
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        before = self.acq._acq_queue["snapshot"]
        self.wanted_error = self.acq.LIDARR_WANTED_CANCELLED
        job = self._build(force=True)
        self.assertNotEqual(job.status, "success")
        self.assertIs(self.acq._acq_queue["snapshot"], before)
        self.assertFalse(before.get("lidarr_rows_cached"))
        status, body = self._wanted_get()
        self.assertEqual((status, body["total"], body["stale"]), (200, 3, False))

    def test_album_imported_since_last_good_is_not_resurrected(self):
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        self.library = {"ok": True, "library_version": 9, "artists": [
            {"name": "Artist 001", "albums": [_complete_album(1)]}]}
        self.wanted_error = TIMEOUT
        self._build(force=True)
        body = self._get("?limit=50")[1]
        self.assertEqual(sorted(r["album"] for r in body["items"]), ["Album 002", "Album 003"])

    def test_repeated_failures_keep_rows_and_original_last_good_time(self):
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        good_at = self.acq._acq_queue["snapshot"]["lidarr_fetched_at"]
        self.wanted_error = TIMEOUT
        self._build(force=True)
        self._build(force=True)
        status, body = self._wanted_get()
        self.assertEqual((status, body["total"], body["stale"]), (200, 3, True))
        self.assertEqual(body["lidarr"]["last_good"]["fetched_at"], good_at)

    def test_concurrent_gets_start_one_build(self):
        release = self._hold_builds()
        results = []

        def hit():
            results.append(self._wanted_get())

        threads = [threading.Thread(target=hit) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        ids = {body["lidarr"]["job_id"] for _, body in results}
        self.assertEqual(len(results), 8)
        self.assertEqual({s for s, _ in results}, {202})
        self.assertEqual(len(ids), 1, ids)
        release.set()
        self.store.get(ids.pop())._thread.join(10)
        self.assertEqual(len(self.fetch_calls), 1)


if __name__ == "__main__":
    unittest.main()
