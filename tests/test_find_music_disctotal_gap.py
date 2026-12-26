"""Find Music sees an absent disc from Beets' own disctotal, without Lidarr.

A local album holds only the discs it has files for, so its tracktotals cannot
see an absent disc 2. When every item agrees on disctotal, the row says which
disc is missing and keeps its gap download on the album's own release; the
download's library gate reads the exact missing tracks from MusicBrainz.
Doubtful tags (missing, 1, inconsistent, absurd) change nothing.
"""
import unittest
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.acquisition_service as acq
from tests.test_find_music_absent_disc import LOCAL_REL, _download_all_keys, _wanted


def _album(present=19, disctotal=2, discs=None, **extra):
    discs = discs or [1] * present
    tracks = [{"disc": d, "track": n, "tracktotal": 19 if d == 1 else discs.count(d), "disctotal": disctotal, "ok": True, "missing": False}
              for n, d in enumerate(discs, start=1)]
    album = {"albumartist": "50 Cent", "album": "Box", "year": 2003, "album_id": 5,
             "aldir": "/music/50 Cent/Box", "mb_albumid": LOCAL_REL,
             "mb_releasegroupid": "11111111-1111-1111-1111-111111111111",
             "track_count": len(tracks), "tracks": tracks}
    album.update(extra)
    return album


def _queue(album, wanted=None, error=acq._LIDARR_NOT_CONFIGURED):
    library = {"ok": True, "artists": [{"name": "50 Cent", "albums": [album]}]}
    rows = [wanted] if wanted else []
    with mock.patch.object(acq, "get_library_payload", return_value=library), \
            mock.patch.object(acq, "settle_lidarr_search_claims"), \
            mock.patch.object(acq, "_acq_fetch_lidarr_wanted", return_value=(rows, "" if wanted else error)):
        return acq._build_acquisition_queue_payload()["items"]


class DisctotalGapTests(unittest.TestCase):
    def test_absent_disc_two_is_missing_without_lidarr(self):
        items = _queue(_album(19))
        self.assertEqual(len(items), 1)
        row = items[0]
        self.assertEqual(row["sources"], ["beets"])
        self.assertEqual(row["local"]["health"]["absent_discs"], [2])
        self.assertEqual(row["local"]["health"]["label"], "Missing files")
        self.assertEqual(row["issue"], "1 disc(s) missing: disc 2 of 2")
        self.assertTrue(row["actions"]["can_download"])
        payload = acq._acq_download_payload(row, "slskd", False)
        self.assertEqual((payload["existing_album_id"], payload["mb_albumid"]), (5, LOCAL_REL))
        self.assertEqual(_download_all_keys(items), [row["key"]])

    def test_missing_tracks_and_an_absent_disc_are_both_named(self):
        items = _queue(_album(18, disctotal=3))
        self.assertEqual(items[0]["issue"], "1 missing track(s); 2 disc(s) missing: disc 2, 3 of 3")

    def test_lidarr_same_release_still_gives_the_exact_count(self):
        items = _queue(_album(19), _wanted(41, release=LOCAL_REL))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["local"]["health"]["missing"], 22)
        self.assertEqual(items[0]["issue"], "22 missing track(s)")

    def test_files_on_disk_not_imported_are_not_widened(self):  # R3
        album = _album(19, not_imported=3)
        self.assertEqual(acq._acq_absent_discs(album), [])
        self.assertEqual(_queue(album), [])  # leftover files: Review, as before
        disk_only = _album(19)
        disk_only["tracks"][0]["disk_only"] = True
        self.assertEqual(acq._acq_absent_discs(disk_only), [])

    def test_both_discs_present_is_complete(self):
        self.assertEqual(_queue(_album(discs=[1] * 19 + [2] * 9)), [])

    def test_bad_disctotal_changes_nothing(self):
        for album in (_album(disctotal=0), _album(disctotal=1), _album(disctotal=None),
                      _album(disctotal=51), _album(disctotal="two"), _album(mb_albumid="")):
            self.assertEqual(_queue(album), [], album["tracks"][0]["disctotal"])
        mixed = _album(19)
        mixed["tracks"][0]["disctotal"] = 3
        self.assertEqual(_queue(mixed), [])


if __name__ == "__main__":
    unittest.main()
