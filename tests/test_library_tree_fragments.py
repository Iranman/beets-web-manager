"""Every Beets album and item is reachable from the Library tree.

Production 2026-12-23: 28 Beets albums and 4 items had no place in the tree
(/api/stats 474 albums, tree 446).
1. Two Beets albums in one folder (112 "Part III" 2028 + fragment 2038): the
   folder card took one album_id; the other album showed only as
   "other_album" rows on it.
2. One album in two folders under a collaboration credit ("Bob Marley & The
   Wailers/Soul Rebels (1970)" and "(2004)"): the collaboration view deduped
   on album_id alone and dropped the second card with its tracks.
3. Two missing items for the same track (a re-import): the missing-track
   dedup keyed on (title, track) and hid one of them.
Disk walk on a temp folder; Beets is faked.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.library_service as ls
import backend.acquisition_service as acq
from backend.beets_adapter import RemoteAlbum, RemoteItem


def _item(iid, aid, artist, album, title, track, path, year=2001):
    return {"id": iid, "album_id": aid, "path": path, "title": title, "track": track, "disc": 1,
            "tracktotal": 3, "albumartist": artist, "artist": artist, "album": album, "year": year}


@unittest.skipIf(os.name != "posix", "the disk walk matches Beets paths with POSIX separators")
class LibraryTreeFragmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.albums = [
            {"id": 2028, "albumartist": "112", "album": "Part III", "mb_albumid": "r1"},
            {"id": 2038, "albumartist": "112", "album": "Part III", "mb_albumid": "r2"},
            {"id": 2310, "albumartist": "Bob Marley & The Wailers", "album": "Soul Rebels", "mb_albumid": "r3"},
        ]
        p3, bm, iv = "112/Part III (2001)", "Bob Marley & The Wailers", "Israel Vibration/The Same Song (1978)"
        self.items = [
            _item(1, 2028, "112", "Part III", "One", 1, self._touch(f"{p3}/01.flac")),
            _item(2, 2028, "112", "Part III", "Two", 2, self._touch(f"{p3}/02.flac")),
            _item(3, 2038, "112", "Part III", "Three", 3, self._touch(f"{p3}/03.flac")),
            _item(4, 2310, bm, "Soul Rebels", "Soul Rebel", 1, self._touch(f"{bm}/Soul Rebels (2004)/01.flac"), 2004),
            # Missing files, same track, two Beets rows (no album row: singletons).
            _item(5, 0, "Israel Vibration", "The Same Song", "Rude Boy Shufflin", 17, f"{iv}/a.flac", 1978),
            _item(6, 0, "israel vibration", "The Same Song", "rude boy shufflin", 17, f"{iv}/b.flac", 1978),
            # Same, for an artist with no folder on disk at all (the artist_extras path).
            _item(7, 0, "Ghost", "Gone", "Lost", 1, "Ghost/Gone (1999)/a.flac", 1999),
            _item(8, 0, "Ghost", "Gone", "Lost", 1, "Ghost/Gone (1999)/b.flac", 1999),
        ]
        self._touch(f"{p3}/04.flac")  # not imported: stays on the folder card
        self._touch(f"{bm}/Soul Rebels (1970)/01.flac")  # not imported, same album by name
        for name in ("Bob Marley", "The Wailers"):
            self._touch(f"{name}/Other (1990)/01.flac")
        self._touch(f"{iv} {{5d909e8c-1d8c-3cf2-b04c-639b331be60a}}/17.flac")
        fake = mock.Mock()
        fake.items.side_effect = lambda q=None, fields=None: [RemoteItem(dict(r)) for r in self.items]
        fake.albums.side_effect = lambda q=None, fields=None: [RemoteAlbum(dict(r), adapter=object()) for r in self.albums]
        for patcher in (mock.patch.object(ls, "MUSIC_ROOT", self.root), mock.patch.object(ls, "lib", fake),
                        mock.patch.object(ls, "_load_pending_reviews", return_value=[]),
                        mock.patch.object(ls, "_attach_artist_image_cache_urls", lambda artists: None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.payload = ls._build_library_payload()

    def _touch(self, rel):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return rel

    def _cards(self, artist):
        return [al for a in self.payload["artists"] if a["name"] == artist for al in a["albums"]
                if not al.get("virtual_appearance")]

    def test_two_beets_albums_in_one_folder_each_get_a_card(self):
        cards = {c["album_id"]: c for c in self._cards("112")}
        self.assertEqual(set(cards), {2028, 2038})
        # The folder card is unchanged: its own rows, the fragment row, the extra file.
        self.assertEqual([t["status"] for t in cards[2028]["tracks"]],
                         ["imported", "imported", "other_album", "not_imported"])
        frag = cards[2038]
        self.assertEqual([(t["id"], t["status"]) for t in frag["tracks"]], [(3, "imported")])
        self.assertEqual((frag["folder_fragment_of"], frag["mb_albumid"], frag["not_imported"]), (2028, "r2", 0))
        self.assertEqual(frag["aldir"], cards[2028]["aldir"])

    def test_album_in_two_folders_under_a_collaboration_keeps_both_cards(self):
        cards = self._cards("Bob Marley")
        soul = [c for c in cards if c["album_id"] == 2310]
        self.assertEqual(len(soul), 2)
        self.assertIn(4, [t["id"] for c in soul for t in c["tracks"]])

    def test_every_item_and_album_is_in_the_tree(self):
        seen_items = {t["id"] for a in self.payload["artists"] for al in a["albums"] for t in al["tracks"] if t["id"]}
        seen_albums = {al["album_id"] for a in self.payload["artists"] for al in a["albums"] if al["album_id"]}
        self.assertEqual(seen_items, {r["id"] for r in self.items})
        self.assertEqual(seen_albums, {r["id"] for r in self.albums})
        stats = ls._library_stats_for_artists(self.payload["artists"])
        # Engine-down fallback counts: fragment track 3 is not counted twice (items 1-4
        # plus the two Ghost singletons; the Israel Vibration folder holds a never-imported
        # file, so its card is disk-only and its two missing items stay out, as before).
        self.assertEqual((stats["albums"], stats["tracks"]), (3, 6))

    def test_artist_totals_do_not_count_fragment_tracks_twice(self):
        # Folder "Part III (2001)": 3 Beets items (one of them album 2038's) + 1 never-imported file.
        for out in (self.payload, ls._library_payload_for_response(self.payload, False, True),
                    ls._library_payload_for_response(self.payload, True, False)):
            artist = next(a for a in out["artists"] if a["name"] == "112")
            self.assertEqual((artist["total"], artist["imported"], artist["not_imported"], artist["missing"]),
                             (4, 3, 1, 0))

    def test_disk_only_folder_unchanged(self):
        other = [c for c in self._cards("The Wailers") if c["album"] == "Other"]
        self.assertEqual([(c["album_id"], c["not_imported"], c["track_count"]) for c in other], [(0, 1, 1)])


class ArtistTotalsSkipFragmentCardsTests(unittest.TestCase):
    """Platform-independent: the per-artist recount on every /api/library response."""

    def test_fragment_card_tracks_are_not_added_to_the_artist_totals(self):
        def row(i, status, aid=2028, **extra):
            return {"id": i, "album_id": aid, "status": status, "ok": status != "not_imported",
                    "missing": False, "track": i, "tracktotal": 4, **extra}
        folder = {"album": "Part III", "album_id": 2028, "aldir": "/m/112/Part III", "not_imported": 1,
                  "missing": 0, "track_count": 4,
                  "tracks": [row(1, "imported"), row(2, "imported"),
                             row(3, "other_album", aid=2038, other_album_id=2038), row(0, "not_imported")]}
        cards = [folder, *ls._folder_fragment_cards(folder, {2038: {"id": 2038, "album": "Part III"}})]
        self.assertEqual(len(cards), 2)
        payload = {"ok": True, "artists": [{"name": "112", "albums": cards}]}
        for include_tracks in (False, True):
            artist = ls._library_payload_for_response(payload, include_tracks, False)["artists"][0]
            self.assertEqual((artist["total"], artist["imported"], artist["not_imported"]), (4, 3, 1))
        merged = {"name": "112", "albums": [dict(c) for c in cards]}
        ls._recompute_artist_totals(merged)
        self.assertEqual((merged["total"], merged["imported"]), (4, 3))


class FindMusicIgnoresFragmentCardsTests(unittest.TestCase):
    def test_fragment_card_is_not_a_find_music_row(self):
        frag = {"album": "Part III", "album_id": 2038, "folder_fragment_of": 2028, "track_count": 1,
                "expected_track_count": 17, "missing": 0, "not_imported": 0, "tracks": [],
                "albumartist": "112", "mb_albumid": "r2", "mb_releasegroupid": "rg"}
        payload = {"ok": True, "artists": [{"name": "112", "albums": [frag]}], "stats": {}}
        with mock.patch.object(acq, "get_library_payload", return_value=payload), \
             mock.patch.object(acq, "_acq_needs_acquisition", side_effect=AssertionError("fragment reached Find Music")), \
             mock.patch.object(acq, "_acq_fetch_lidarr_wanted", return_value=([], "")), \
             mock.patch.object(acq, "settle_lidarr_search_claims"):
            acq._build_acquisition_queue_payload()


if __name__ == "__main__":
    unittest.main()
