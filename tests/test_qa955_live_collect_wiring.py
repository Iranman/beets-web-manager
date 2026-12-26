"""QA #955: on a live release the flagged selection reaches the queued-name
check and the downloaded-file filter, not only the search. Synthetic data only."""
import unittest
from unittest import mock

import backend.acquisition_service as acq
from backend.slskd_service import _slskd_file_wanted_match_score

_LIVE_FILE = "01 - Kryptonite (Live).flac"


def _collect(secondary_types):
    req = mock.Mock(mb_albumid="11111111-1111-1111-1111-111111111111", auto_import=False,
                    artist="A", album="B", year="", track_count=1, wanted_tracks=[])
    run = acq._AlbumDownloadRun(req, [], None)
    mb = {"ok": True, "tracks": [{"track": 1, "title": "Kryptonite"}], "release_group": "",
          "release_group_secondary_types": secondary_types}
    with mock.patch.object(acq, "_resolve_album_release_for_import", return_value=req.mb_albumid), \
            mock.patch.object(acq, "_fetch_mb_release_tracklist", return_value=mb):
        run._resolve_release()
    seen = {}

    def _find(*a, wanted_tracks=None, **kw):
        seen["filter"] = wanted_tracks
        return "/dl", ["/dl/" + _LIVE_FILE]

    with mock.patch.object(acq, "_slskd_search_and_queue", return_value=("u", [_LIVE_FILE], 1, "r")), \
            mock.patch.object(acq, "_slskd_wait_downloads", return_value=("/dl", {})), \
            mock.patch.object(acq, "_find_slskd_downloaded_files", side_effect=_find), \
            mock.patch.object(acq.time, "sleep"), mock.patch.object(run, "report"):
        dl = run._download_slskd_selection([{"disc": 1, "track": 1, "title": "Kryptonite"}], 1)
    return seen["filter"], dl["wanted_tracks"]


class LiveCollectWiringTests(unittest.TestCase):
    def test_live_release_flag_reaches_download_filter(self):
        filt, wanted = _collect(["Live"])
        self.assertTrue(_slskd_file_wanted_match_score(_LIVE_FILE, filt)["ok"])
        self.assertEqual([t["track"] for t in wanted], [1])

    def test_studio_release_filter_still_rejects_live_file(self):
        filt, _ = _collect([])
        self.assertFalse(_slskd_file_wanted_match_score(_LIVE_FILE, filt)["ok"])


if __name__ == "__main__":
    unittest.main()
