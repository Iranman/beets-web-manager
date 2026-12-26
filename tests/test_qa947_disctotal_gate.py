"""QA #947: the disctotal-only "disc 2 missing" row is safe end to end.

The row carries no track list, so what a download fetches is decided only by
the library gate's MusicBrainz read of the album's own release. These tests run
that gate (acq_retry_library_state + _wanted_tracks_not_in_album over the real
_album_mb_completeness) with the library and MusicBrainz mocked:
  * a true 2-disc release: exactly disc 2's positions are wanted;
  * a wrong disctotal=2 tag on a single-disc release: nothing is downloaded;
and the queue's identity rules from #946 with a fresh/cached Lidarr row.
Synthetic data only.
"""
import unittest
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.acquisition_service as acq
import backend.import_service as imp
import backend.matching_service as ms
from tests.test_find_music_absent_disc import LIDARR_REL, LOCAL_REL, RG, _download_all_keys, _wanted
from tests.test_find_music_disctotal_gap import _album as _lib_album

ALBUM_ID = 5


def _rec(n):
    return f"aaaaaaaa-aaaa-aaaa-aaaa-{n:012d}"


def _mb(discs):
    tracks = [{"disc": d, "track": t, "title": f"Song {d}-{t}", "mb_trackid": _rec(d * 100 + t), "length": 200}
              for d, count in enumerate(discs, start=1) for t in range(1, count + 1)]
    return {"ok": True, "tracks": tracks, "release_group": RG, "release_title": "Box"}


def _items(count=19):
    return [{"id": 100 + t, "title": f"Song 1-{t}", "track": t, "disc": 1, "path": "",
             "mb_trackid": _rec(100 + t), "length": 200} for t in range(1, count + 1)]


class GateTests(unittest.TestCase):
    def _run(self, mb_discs, fn):
        row = {"id": ALBUM_ID, "album": "Box", "albumartist": "50 Cent", "mb_albumid": LOCAL_REL,
               "mb_releasegroupid": RG, "year": 2003}
        with mock.patch.object(ms.composite_workflows, "get_album", return_value=row), \
                mock.patch.object(ms.composite_workflows, "find_all_items_by_album_id", return_value=_items()), \
                mock.patch.object(ms, "_fetch_mb_release_tracklist", return_value=_mb(mb_discs)), \
                mock.patch.object(acq.beets_adapter, "find_albums_by_releasegroupid_strict",
                                  return_value=[{"id": ALBUM_ID}]):
            return fn()

    def test_true_two_disc_release_wants_exactly_disc_two(self):
        now = self._run([19, 22], lambda: acq.acq_retry_library_state(LOCAL_REL, RG, ALBUM_ID))
        self.assertEqual((now["action"], now["album_id"], now["local"], now["expected"]), ("queue", ALBUM_ID, 19, 41))
        wanted = self._run([19, 22], lambda: imp._wanted_tracks_not_in_album(ALBUM_ID, LOCAL_REL, [], [], strict=True))
        self.assertEqual(sorted((t["disc"], t["track"]) for t in wanted), [(2, t) for t in range(1, 23)])

    def test_wrong_disctotal_tag_on_single_disc_release_downloads_nothing(self):
        now = self._run([19], lambda: acq.acq_retry_library_state(LOCAL_REL, RG, ALBUM_ID))
        self.assertEqual((now["action"], now["reason"]), ("skip", "already_present"))
        wanted = self._run([19], lambda: imp._wanted_tracks_not_in_album(ALBUM_ID, LOCAL_REL, [], [], strict=True))
        self.assertEqual(wanted, [])


def _queue(album, rows, error="", cached=None):
    library = {"ok": True, "artists": [{"name": "50 Cent", "albums": [album]}]}
    patches = [mock.patch.object(acq, "get_library_payload", return_value=library),
               mock.patch.object(acq, "settle_lidarr_search_claims"),
               mock.patch.object(acq, "_acq_fetch_lidarr_wanted", return_value=(rows, error))]
    if cached is not None:
        patches += [mock.patch.object(acq, "_acq_queue_load"),
                    mock.patch.object(acq, "_acq_cached_lidarr_rows", return_value=cached)]
    for p in patches:
        p.start()
    try:
        return acq._build_acquisition_queue_payload()["items"]
    finally:
        for p in reversed(patches):
            p.stop()


class QueueIdentityTests(unittest.TestCase):
    def test_different_edition_lidarr_row_does_not_change_the_download_target(self):
        items = _queue(_lib_album(19), [_wanted(41, release=LIDARR_REL)])
        bulk = [i for i in items if i["key"] in _download_all_keys(items)]
        for row in bulk:  # whatever Download All takes targets the album's own release
            payload = acq._acq_download_payload(row, "slskd", False)
            self.assertEqual((payload["mb_albumid"], payload["existing_album_id"]), (LOCAL_REL, ALBUM_ID))

    def test_cached_lidarr_row_never_widens_but_disctotal_signal_stays(self):
        items = _queue(_lib_album(19), [], error="Lidarr timed out", cached=[_wanted(41, release=LOCAL_REL)])
        local = [i for i in items if i.get("local")]
        self.assertEqual(len(local), 1)
        self.assertEqual(local[0]["local"]["health"]["missing"], 0)  # cached count never applied
        self.assertEqual(local[0]["local"]["health"]["absent_discs"], [2])

    def test_disc_zero_items_count_as_disc_one(self):
        # The library payload already reads disc 0 as 1; the helper agrees.
        album = _lib_album(19)
        for t in album["tracks"]:
            t["disc"] = 0
        self.assertEqual(acq._acq_absent_discs(album), [2])

    def test_string_disctotal_is_read(self):
        album = _lib_album(19, disctotal="2")
        self.assertEqual(acq._acq_absent_discs(album), [2])


if __name__ == "__main__":
    unittest.main()
