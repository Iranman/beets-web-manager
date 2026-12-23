"""Library header totals must equal the engine's counts (GET /api/stats).

Production 2026-12-23: header 446 albums / 2,884 tracks, /api/stats 474 / 2,909.
Each disk-folder card carries one album_id, so a second Beets album whose files
share the folder (an import fragment) appeared only as "other_album" tracks on
the first card and was never counted; imported tracks inside a mostly
not-imported folder sat on a disk-only card excluded from "tracks".
"""
import unittest
from unittest import mock

import backend.library_service as ls
from backend.beets_adapter import BeetsUnavailableError


def _tree():
    # Folder "Part III" holds album 2028 (2 tracks) plus 1 track of album 2038.
    part3 = {"album": "Part III", "album_id": 2028, "track_count": 3, "not_imported": 0, "missing": 0,
             "tracks": [{"id": 1, "album_id": 2028}, {"id": 2, "album_id": 2028},
                        {"id": 3, "album_id": 2038, "status": "other_album"}]}
    # Mostly not-imported folder with one imported singleton.
    mixed = {"album": "Skylarking", "album_id": 0, "track_count": 3, "not_imported": 2, "missing": 0,
             "tracks": [{"id": 4, "album_id": 0}, {"id": None}, {"id": None}]}
    # Builder stats count every card (what include_tracks+include_disk_only used to serve).
    return {"ok": True, "stats": {"artists": 2, "albums": 2, "tracks": 6}, "artists": [{"name": "112", "albums": [part3]},
                                    {"name": "Horace Andy", "albums": [mixed]}]}


class LibraryHeaderTotalsTests(unittest.TestCase):
    def setUp(self):
        ls.library_cache.invalidate()
        self.addCleanup(ls.library_cache.invalidate)
        ls.library_cache.store(_tree())

    def _payload(self, **kw):
        with mock.patch.object(ls, "_schedule_library_reconcile"):
            return ls.get_library_payload(block=False, include_disk_only=True, **kw)

    def test_tree_alone_undercounts(self):
        stats = ls._library_payload_for_response(_tree(), False, True)["stats"]
        self.assertEqual((stats["albums"], stats["tracks"]), (1, 3))  # engine says 2 albums / 4 tracks

    def test_header_totals_equal_engine_stats(self):
        with mock.patch.object(ls.beets_adapter, "get_stats", return_value={"albums": 2, "items": 4}), \
             mock.patch.object(ls.beets_adapter, "get_artists", return_value=["112"]):
            for include_tracks in (False, True):
                payload = self._payload(include_tracks=include_tracks)
                stats = payload["stats"]
                # Horace Andy's folder is listed but the engine knows one artist.
                self.assertEqual((stats["artists"], stats["albums"], stats["tracks"]), (1, 2, 4))
                self.assertEqual(len(payload["artists"]), 2)  # tree rows untouched

    def test_engine_failure_keeps_tree_counts(self):
        with mock.patch.object(ls.beets_adapter, "get_stats", side_effect=BeetsUnavailableError("down")):
            stats = self._payload()["stats"]
        self.assertEqual((stats["artists"], stats["albums"], stats["tracks"]), (2, 1, 3))

    def test_engine_failure_with_tracks_never_serves_raw_card_totals(self):
        # include_tracks+include_disk_only used to pass the builder's per-card
        # totals through (production: 13,981 albums / 168,662 tracks).
        with mock.patch.object(ls.beets_adapter, "get_stats", side_effect=BeetsUnavailableError("down")):
            stats = self._payload(include_tracks=True)["stats"]
        self.assertEqual((stats["albums"], stats["tracks"]), (1, 3))


if __name__ == "__main__":
    unittest.main()
