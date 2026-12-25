"""Find Music counts a disc with no local files (all-artist part A, item 4/5a).

A local album holds only the discs it has files for, so its own tracktotals
cannot see an absent disc 2. Lidarr's selected release knows the full count.
Identity ruling on #946: the gap is offered only when Lidarr's selected release
is the album's own release; another edition is never completed into the album.
"""
import inspect
import unittest
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.acquisition_service as acq
import routes_acquisition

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


def _download_all_keys(items):
    """The rows Download All takes, by routes_acquisition's own predicate."""
    assert 'can_download = bool(actions.get("can_download") and _acq_item_mbid(item))' in \
        inspect.getsource(routes_acquisition)
    return [row["key"] for row in items
            if (row.get("actions") or {}).get("can_download") and acq._acq_item_mbid(row)]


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


class SameReleaseGapTests(unittest.TestCase):
    """R1: Lidarr's selected release is the album's own release."""

    def test_complete_disc_one_does_not_hide_its_own_bigger_release(self):
        items = _queue(_album(19), _wanted(41, release=LOCAL_REL))
        self.assertEqual(len(items), 1)
        row = items[0]
        self.assertEqual(sorted(row["sources"]), ["beets", "lidarr"])
        self.assertEqual(row["local"]["album_id"], 5)
        self.assertEqual(row["local"]["health"]["missing"], 22)
        self.assertEqual(row["local"]["expected_track_count"], 41)
        self.assertEqual(row["issue"], "22 missing track(s)")
        self.assertTrue(row["actions"]["can_download"])
        self.assertEqual(row["mbid"], LOCAL_REL)  # the gate re-reads the gap against the local release
        payload = acq._acq_download_payload(row, "slskd", False)
        self.assertEqual((payload["existing_album_id"], payload["mb_albumid"], payload["track_count"]),
                         (5, LOCAL_REL, 41))
        self.assertEqual(_download_all_keys(items), [row["key"]])

    def test_incomplete_disc_one_counts_the_absent_disc_too(self):
        items = _queue(_album(18), _wanted(41, release=LOCAL_REL.upper()))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["local"]["health"]["missing"], 23)
        self.assertEqual(items[0]["issue"], "23 missing track(s)")

    def test_a_complete_album_still_hides_a_wanted_row_it_covers(self):
        self.assertEqual(_queue(_album(19), _wanted(19, release=LOCAL_REL)), [])
        self.assertEqual(_queue(_album(19), _wanted(19)), [])
        self.assertEqual(_queue(_album(19), _wanted(0)), [])  # unknown count: as before

    def test_files_on_disk_not_imported_are_not_widened_into_a_download(self):  # R3
        self.assertEqual(_queue(_album(19, not_imported=3), _wanted(41, release=LOCAL_REL)), [])


class OtherEditionTests(unittest.TestCase):
    """R2: another release of the group, or an unknown release ID: a visible
    review-only Lidarr row, never a download."""

    def _assert_review_only(self, items, held="a different"):
        self.assertEqual(len(items), 1)
        row = items[0]
        self.assertIsNone(row["local"])  # the library album's health is not touched
        self.assertEqual(row["sources"], ["lidarr"])
        self.assertTrue(row["edition_differs"])
        self.assertFalse(row["actions"]["can_download"])
        self.assertFalse(row["actions"]["can_ytdlp"])
        self.assertEqual(row["actions"]["recommended"], "review")
        self.assertNotIn(LIDARR_REL, row["mbid"])
        self.assertEqual(row["issue"], "Lidarr's selected edition has 41 tracks; "
                                       f"the library holds {held} edition (19 tracks)")
        self.assertEqual(_download_all_keys(items), [])

    def test_a_different_release_is_shown_but_never_downloaded(self):
        self._assert_review_only(_queue(_album(19), _wanted(41, release=LIDARR_REL)))

    def test_a_missing_or_invalid_release_id_is_treated_the_same(self):
        self._assert_review_only(_queue(_album(19), _wanted(41, release="")))
        # N2: no valid local release ID: the library's edition is unknown, not "different".
        self._assert_review_only(_queue(_album(19, mb_albumid=""), _wanted(41, release=LIDARR_REL)), "an unknown")
        self._assert_review_only(_queue(_album(19, mb_albumid="x"), _wanted(41, release="x")), "an unknown")

    def test_an_incomplete_album_is_not_widened_by_another_edition(self):
        items = _queue(_album(18), _wanted(41, release=LIDARR_REL))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["local"]["health"]["missing"], 1)
        self.assertEqual(items[0]["local"]["expected_track_count"], 19)
        self.assertEqual(items[0]["mbid"], LOCAL_REL)


if __name__ == "__main__":
    unittest.main()
