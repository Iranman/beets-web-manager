"""WB-01 T1.2: the Lidarr side of Find Music tells "Lidarr timed out / down"
apart from "Lidarr has zero wanted" and labels old results with their age.
Lidarr is faked; no network, no credentials."""

import socket
import unittest
import urllib.request
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.acquisition_service as acq
import backend.provider_boundary as pb
from backend.lidarr_service import LIDARR_WANTED_MAX_AGE, lidarr_wanted_status
from tests._lidarr_walk import isolate_lidarr_walk
from tests.test_integrations_reliability import _Resp

NOW = 2_000_000.0
TIMEOUT = "Lidarr did not respond in time (wanted list)"


class StatusContractTests(unittest.TestCase):
    def test_zero_wanted_is_a_real_zero(self):
        s = lidarr_wanted_status(error="", wanted_count=0, fetched_at=NOW - 5, now=NOW)
        self.assertEqual((s["state"], s["wanted_count"], s["age_seconds"]), ("available", 0, 5))

    def test_timeout_is_unknown_not_zero(self):
        s = lidarr_wanted_status(error=TIMEOUT, wanted_count=0, fetched_at=NOW, now=NOW)
        self.assertEqual(s["state"], "unavailable")
        self.assertIsNone(s["wanted_count"])
        self.assertEqual(s["error"], TIMEOUT)
        self.assertTrue(s["retryable"])

    def test_unavailable_keeps_the_last_good_count_with_its_age(self):
        s = lidarr_wanted_status(error=TIMEOUT, wanted_count=None, fetched_at=NOW,
                                 last_good_count=42, last_good_at=NOW - 2 * 86400, now=NOW)
        self.assertEqual(s["last_good"], {"wanted_count": 42, "fetched_at": NOW - 2 * 86400,
                                          "age_seconds": 2 * 86400})
        self.assertIsNone(s["wanted_count"])

    def test_old_success_is_stale_with_its_age(self):
        s = lidarr_wanted_status(error="", wanted_count=3, fetched_at=NOW - 2 * 86400, now=NOW)
        self.assertEqual((s["state"], s["wanted_count"], s["age_seconds"]), ("stale", 3, 2 * 86400))
        self.assertLess(LIDARR_WANTED_MAX_AGE, 2 * 86400)

    def test_not_configured_and_bad_inputs(self):
        s = lidarr_wanted_status(error="LIDARR_API_KEY not configured", wanted_count=0, fetched_at=NOW, now=NOW)
        self.assertEqual((s["state"], s["wanted_count"], s["retryable"]), ("not_configured", None, False))
        for bad in (None, -1, True, "3"):
            with self.subTest(bad=bad):
                s = lidarr_wanted_status(error="", wanted_count=bad, fetched_at=NOW, now=NOW)
                self.assertEqual((s["state"], s["wanted_count"]), ("unavailable", None))


def _wanted_page(ids, total):
    return _Resp({"totalRecords": total, "records": [
        {"id": i, "title": f"Album {i}", "releaseDate": "2001-01-01", "albumType": "Album",
         "foreignAlbumId": f"{i:08d}-0000-4000-8000-000000000000", "artist": {"artistName": f"Artist {i}"}}
        for i in ids]})


class LidarrOutageDuringBuildTests(unittest.TestCase):
    """Lidarr dies part-way through paging while the Find Music build runs:
    the local missing-track rows stay usable and the Lidarr count is unknown."""

    def setUp(self):
        pb.reset_provider_health()
        self.addCleanup(pb.reset_provider_health)
        isolate_lidarr_walk(self)
        library = {"ok": True, "library_version": 4, "artists": [
            {"name": "Local Artist", "albums": [
                {"albumartist": "Local Artist", "album": "Local Album", "year": 2002,
                 "album_id": 7, "aldir": "/m/Local Artist/Local Album", "track_count": 10,
                 "tracks": [], "mb_albumid": "bbbbbbbb-0000-4000-8000-000000000000",
                 "mb_releasegroupid": "aaaaaaaa-0000-4000-8000-000000000000"}]}]}
        for patcher in (mock.patch.object(acq, "LIDARR_KEY", "k"),
                        mock.patch.object(acq, "LIDARR_URL", "http://lidarr.test:8686"),
                        mock.patch.object(acq, "get_library_payload", return_value=library),
                        # No earlier list: a failed fetch has no last good Lidarr rows to keep.
                        mock.patch.dict(acq._acq_queue, {"snapshot": None, "loaded": True}),
                        mock.patch.dict(pb.POLICIES, {n: pb.ProviderPolicy(p.max_attempts, 0.0)
                                                      for n, p in pb.POLICIES.items()})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _build(self, effects):
        with mock.patch.object(urllib.request, "urlopen", side_effect=effects):
            payload = acq._build_acquisition_queue_payload()
        status = lidarr_wanted_status(error=payload["wanted_error"],
                                      wanted_count=None if payload["wanted_error"] else
                                      sum("lidarr" in r["sources"] for r in payload["items"]),
                                      fetched_at=NOW, now=NOW)
        return payload, status

    def test_timeout_on_a_later_page_keeps_local_rows_and_reports_unknown(self):
        page = acq._LIDARR_WANTED_PAGE_SIZE
        payload, status = self._build([_wanted_page(range(1, page + 1), page + 5)] + [socket.timeout("slow")] * 2)
        self.assertEqual(payload["wanted_error"], TIMEOUT)
        self.assertIn("Local Album", [r["album"] for r in payload["items"]])
        # The page read before the timeout is listed as partial: cached, never bulk-downloaded.
        lidarr_rows = [r for r in payload["items"] if "lidarr" in r["sources"]]
        self.assertEqual(len(lidarr_rows), page)
        self.assertTrue(all(r.get("lidarr_cached") for r in lidarr_rows))
        self.assertEqual(payload["lidarr_partial"], {"rows": page, "total": page + 5})
        self.assertEqual((status["state"], status["wanted_count"]), ("unavailable", None))

    def test_genuinely_empty_wanted_list_is_available_zero(self):
        payload, status = self._build([_wanted_page([], 0)])
        self.assertEqual(payload["wanted_error"], "")
        self.assertEqual((status["state"], status["wanted_count"]), ("available", 0))


if __name__ == "__main__":
    unittest.main()
