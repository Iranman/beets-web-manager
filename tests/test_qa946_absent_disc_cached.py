"""QA #946: a complete album widened only by Lidarr's *last good* (cached) wanted
row must not become Download All-eligible (PR #921 owner rule)."""
import unittest
from unittest import mock

import app as app_module  # noqa: F401
import backend.acquisition_service as acq
from tests.test_find_music_absent_disc import _album, _wanted, LOCAL_REL


class CachedWantedRowWideningTests(unittest.TestCase):
    def _queue_cached(self, album, wanted):
        library = {"ok": True, "artists": [{"name": "50 Cent", "albums": [album]}]}
        with mock.patch.object(acq, "get_library_payload", return_value=library), \
                mock.patch.object(acq, "settle_lidarr_search_claims"), \
                mock.patch.object(acq, "_acq_fetch_lidarr_wanted",
                                  return_value=([], "Lidarr returned an unexpected response")), \
                mock.patch.object(acq, "_acq_queue_load"), \
                mock.patch.object(acq, "_acq_cached_lidarr_rows", return_value=[wanted]):
            return acq._build_acquisition_queue_payload()["items"]

    def test_cached_row_does_not_make_a_complete_album_bulk_downloadable(self):
        items = self._queue_cached(_album(19), _wanted(41, release=LOCAL_REL))
        bulk = [i for i in items if i["actions"]["can_download"] and not i.get("lidarr_cached")]
        self.assertEqual(bulk, [], "a stale Lidarr count put a complete album into Download All")


if __name__ == "__main__":
    unittest.main()
