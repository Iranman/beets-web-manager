"""Find Music counts a disc with no local files (all-artist part A, item 4/5a).

A local album holds only the discs it has files for, so its own tracktotals
cannot see an absent disc 2. Lidarr's selected release knows the full count.
"""
import unittest
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.acquisition_service as acq

RG = "11111111-1111-1111-1111-111111111111"
LOCAL_REL = "22222222-2222-2222-2222-222222222222"
LIDARR_REL = "44444444-4444-4444-4444-444444444444"


def _album(present, tracktotal=19, **extra):
    tracks = [{"disc": 1, "track": n, "tracktotal": tracktotal, "ok": True, "missing": False}
              for n in range(1, present + 1)]
    album = {"albumartist": "50 Cent", "album": "Box", "year": 2003, "album_id": 5,
             "aldir": "/music/50 Cent/Box", "mb_albumid": LOCAL_REL, "mb_releasegroupid": RG,
             "track_count": present, "tracks": tracks}
    album.update(extra)
    return album


def _wanted(track_count=41, release=LIDARR_REL):
    return {"artist": "50 Cent", "album": "Box", "year": "2003", "lidarr_id": 2883, "mb_albumid": "",
            "mb_releasegroupid": RG, "mb_url": "", "monitored": True,
            "track_count": track_count, "mb_release_id": release}


def _queue(album, wanted):
    library = {"ok": True, "artists": [{"name": "50 Cent", "albums": [album]}]}
    with mock.patch.object(acq, "get_library_payload", return_value=library), \
            mock.patch.object(acq, "settle_lidarr_search_claims"), \
            mock.patch.object(acq, "_acq_fetch_lidarr_wanted", return_value=([wanted], "")):
        return acq._build_acquisition_queue_payload()["items"]


class WantedRowTrackCountTests(unittest.TestCase):
    def _row(self, **rec):
        base = {"id": 2883, "title": "Box", "foreignAlbumId": RG, "artist": {"artistName": "50 Cent"}}
        return acq._lidarr_wanted_row(dict(base, **rec))

    def test_selected_release_count_and_id_are_kept(self):
        row = self._row(releases=[{"monitored": False, "trackCount": 19, "foreignReleaseId": LOCAL_REL},
                                  {"monitored": True, "trackCount": 41, "foreignReleaseId": LIDARR_REL.upper()}],
                        statistics={"totalTrackCount": 40})
        self.assertEqual((row["track_count"], row["mb_release_id"]), (41, LIDARR_REL))

    def test_statistics_count_without_releases(self):
        row = self._row(statistics={"totalTrackCount": 41, "trackCount": 18})
        self.assertEqual((row["track_count"], row["mb_release_id"]), (41, ""))

    def test_bad_data_reads_as_unknown(self):
        row = self._row(releases=[{"monitored": True, "trackCount": "lots", "foreignReleaseId": "not-a-uuid"}],
                        statistics={"totalTrackCount": True})
        self.assertEqual((row["track_count"], row["mb_release_id"]), (0, ""))
        self.assertEqual(self._row(releases="x", statistics=[])["track_count"], 0)


class AbsentDiscQueueTests(unittest.TestCase):
    def test_complete_disc_one_does_not_hide_a_bigger_wanted_release(self):
        items = _queue(_album(19), _wanted(41))
        self.assertEqual(len(items), 1)
        row = items[0]
        self.assertEqual(sorted(row["sources"]), ["beets", "lidarr"])
        self.assertEqual(row["local"]["album_id"], 5)
        self.assertEqual(row["local"]["health"]["missing"], 22)
        self.assertEqual(row["local"]["expected_track_count"], 41)
        self.assertEqual(row["issue"], "22 missing track(s)")
        self.assertTrue(row["actions"]["can_download"])
        # The download completes the existing album against Lidarr's selected
        # edition, so the library gate counts disc 2 instead of "already complete".
        self.assertEqual(row["mbid"], LIDARR_REL)
        payload = acq._acq_download_payload(row, "slskd", False)
        self.assertEqual((payload["existing_album_id"], payload["mb_albumid"], payload["track_count"]),
                         (5, LIDARR_REL, 41))

    def test_incomplete_disc_one_counts_the_absent_disc_too(self):
        items = _queue(_album(18), _wanted(41))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["local"]["health"]["missing"], 23)
        self.assertEqual(items[0]["issue"], "23 missing track(s)")

    def test_same_release_keeps_the_local_target(self):
        items = _queue(_album(19), _wanted(41, release=LOCAL_REL))
        self.assertEqual(items[0]["mbid"], LOCAL_REL)
        items = _queue(_album(19), _wanted(41, release=""))
        self.assertEqual(items[0]["mbid"], LOCAL_REL)

    def test_a_complete_album_still_hides_a_wanted_row_it_covers(self):
        self.assertEqual(_queue(_album(19), _wanted(19)), [])
        self.assertEqual(_queue(_album(19), _wanted(0)), [])  # unknown count: as before

    def test_files_on_disk_not_imported_are_not_widened_into_a_download(self):
        album = _album(19, not_imported=3)
        self.assertEqual(_queue(album, _wanted(41)), [])


if __name__ == "__main__":
    unittest.main()
