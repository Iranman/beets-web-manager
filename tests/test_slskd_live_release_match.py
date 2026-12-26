"""QA #953 F1: a "(Live)" Soulseek file fills a live release's missing track,
never a studio release's. Live status comes from the MusicBrainz release
group's secondary types only. Synthetic data only."""
import unittest
from unittest import mock

import backend.acquisition_service as acq
from backend.slskd_service import _normalise_wanted_tracks, _slskd_file_wanted_match_score

_LIVE_FILE = "01 - Kryptonite (Live).flac"


def _want(live=False):
    track = {"disc": 1, "track": 1, "title": "Kryptonite"}
    if live:
        track["release_live"] = True
    return [track]


class MatcherTests(unittest.TestCase):
    def test_live_file_fills_a_live_release_slot(self):
        self.assertTrue(_slskd_file_wanted_match_score(_LIVE_FILE, _want(live=True))["ok"])

    def test_live_file_never_fills_a_studio_slot(self):
        self.assertFalse(_slskd_file_wanted_match_score(_LIVE_FILE, _want())["ok"])

    def test_other_versions_still_rejected_on_a_live_release(self):
        self.assertFalse(_slskd_file_wanted_match_score(
            "01 - Kryptonite (Instrumental).flac", _want(live=True))["ok"])
        self.assertFalse(_slskd_file_wanted_match_score(
            "01 - Kryptonite (Live) (Remix).flac", _want(live=True))["ok"])

    def test_plain_file_still_fills_a_live_release_slot(self):
        self.assertTrue(_slskd_file_wanted_match_score("01 - Kryptonite.flac", _want(live=True))["ok"])


class FlagSourceTests(unittest.TestCase):
    def test_flag_survives_normalisation(self):
        self.assertTrue(_normalise_wanted_tracks(_want(live=True))[0].get("release_live"))

    def test_client_cannot_set_the_flag(self):
        req = acq._album_download_request({"artist": "A", "album": "B", "missing_tracks": _want(live=True)})
        self.assertNotIn("release_live", req.wanted_tracks[0])

    def _run(self, secondary_types):
        req = mock.Mock(mb_albumid="11111111-1111-1111-1111-111111111111", auto_import=False,
                        artist="A", album="B", year="", track_count=1, wanted_tracks=[])
        run = acq._AlbumDownloadRun(req, [], None)
        mb = {"ok": True, "tracks": [{"track": 1, "title": "Kryptonite"}], "release_group": "",
              "release_group_secondary_types": secondary_types}
        with mock.patch.object(acq, "_resolve_album_release_for_import", return_value=req.mb_albumid), \
                mock.patch.object(acq, "_fetch_mb_release_tracklist", return_value=mb):
            run._resolve_release()
        seen = {}

        def _search(*a, wanted_tracks=None, **kw):
            seen["tracks"] = wanted_tracks
            raise RuntimeError("stop")

        with mock.patch.object(acq, "_slskd_search_and_queue", side_effect=_search), \
                mock.patch.object(run, "report"):
            with self.assertRaises(RuntimeError):
                run._download_slskd_selection(_want(), 1)
        return seen["tracks"]

    def test_live_release_group_stamps_the_download_selection(self):
        tracks = self._run(["Live"])
        self.assertTrue(_slskd_file_wanted_match_score(_LIVE_FILE, tracks)["ok"])

    def test_studio_release_group_does_not(self):
        tracks = self._run([])
        self.assertFalse(_slskd_file_wanted_match_score(_LIVE_FILE, tracks)["ok"])


if __name__ == "__main__":
    unittest.main()
