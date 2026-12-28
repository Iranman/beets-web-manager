"""C7: a 12-track album showed as 24 tracks (12 "not imported", 12 missing)
when the Beets DB, made on another machine, stores paths under another root
than the mounted MUSIC_ROOT. Synthetic library on a temp folder; Beets is
faked. The stored Beets paths are never changed."""
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

import backend.acquisition_service as acq
import backend.library_service as ls
from backend.beets_adapter import RemoteAlbum, RemoteItem
from backend.library_paths import PathRootResolver, diagnose_paths

LAPTOP = "/home/x/Music"


class PathRootReconcileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.items, self.albums = [], []
        fake = mock.Mock()
        fake.items.side_effect = lambda q=None, fields=None: [RemoteItem(dict(r)) for r in self.items]
        fake.albums.side_effect = lambda q=None, fields=None: [RemoteAlbum(dict(r), adapter=object()) for r in self.albums]
        for patcher in (mock.patch.object(ls, "MUSIC_ROOT", self.root), mock.patch.object(ls, "lib", fake),
                        mock.patch.object(ls, "_load_pending_reviews", return_value=[])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def add_album(self, aid, artist, album, folder, n, *, prefix=LAPTOP, discs=1, albumartist=None,
                  rgid="", on_disk=True):
        albumartist = albumartist or artist
        self.albums.append({"id": aid, "albumartist": albumartist, "album": album,
                            "mb_albumid": f"00000000-0000-0000-0000-{aid:012d}", "mb_releasegroupid": rgid})
        for disc in range(1, discs + 1):
            sub = f"{folder}/CD {disc:02d}" if discs > 1 else folder
            for t in range(1, n + 1):
                rel = f"{sub}/{t:02d}.flac"
                if on_disk:
                    (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
                    (self.root / rel).touch()
                self.items.append({"id": aid * 1000 + disc * 100 + t, "album_id": aid, "path": f"{prefix}/{rel}" if prefix else rel,
                                   "title": f"T{disc}-{t}", "track": t, "disc": disc, "disctotal": discs,
                                   "tracktotal": n, "albumartist": albumartist, "artist": artist,
                                   "album": album, "year": 2020, "mb_trackid": ""})

    def cards(self, payload=None):
        payload = payload or ls._build_library_payload()
        return {(a["name"], al["album"]): al for a in payload["artists"] for al in a["albums"]}

    def assert_one_row_per_track(self, card, n, root=LAPTOP):
        self.assertEqual(card["track_count"], n)
        self.assertEqual((card["not_imported"], card["missing"], card["path_unavailable"]), (0, 0, n))
        self.assertEqual({t["status"] for t in card["tracks"]}, {"path_unavailable"})
        for t in card["tracks"]:
            self.assertTrue(t["path"].startswith(root), t)  # the stored path is shown as stored
            self.assertTrue(Path(t["found_path"]).is_file(), t)

    def test_twelve_track_album_under_a_foreign_root_is_twelve_rows(self):
        self.add_album(1, "Artist", "Album", "Artist/Album (2020)", 12)
        payload = ls._build_library_payload()
        self.assert_one_row_per_track(self.cards(payload)[("Artist", "Album")], 12)
        diag = payload["path_diagnostics"]
        self.assertFalse(diag["ok"])
        self.assertEqual(diag["foreign_roots"], [{"root": LAPTOP, "items": 12}])
        self.assertIn(f"stores 12 track path(s) under {LAPTOP}", diag["message"])
        self.assertIn(f"MUSIC_ROOT={LAPTOP}", diag["message"])
        self.assertIn("back up musiclibrary.blb, set directory: to /home/x/Music for one start", diag["message"])
        self.assertIn("restore a copy Beets has not opened yet", diag["message"])
        self.assertIn("musiclibrary.blb-before-items-relative_path.bak", diag["message"])
        self.assertNotIn("is a Windows path", diag["message"])
        stats = ls._library_stats_for_artists(payload["artists"])
        self.assertEqual((stats["tracks"], stats["disk_only_albums"], stats["path_unavailable_tracks"]), (12, 0, 12))
        artist = next(a for a in payload["artists"] if a["name"] == "Artist")
        self.assertEqual((artist["not_imported"], artist["path_unavailable"], artist["imported"]), (0, 12, 0))
        # Find Music: the files are on disk, so nothing is wanted for download.
        album = self.cards(payload)[("Artist", "Album")]
        self.assertEqual(acq._acq_imported_count(album), 12)
        self.assertFalse(acq._acq_needs_acquisition(album))

    def test_multi_disc_edition_and_compilation_variants(self):
        self.add_album(1, "Artist", "Album", "Artist/Album (2020)", 5, discs=2)
        self.add_album(2, "Artist", "Album (Deluxe Edition)", "Artist/Album (Deluxe)", 4)
        self.add_album(3, "Someone", "Hits", "Various Artists/Hits", 3, albumartist="Various Artists")
        cards = self.cards()
        self.assert_one_row_per_track(cards[("Artist", "Album")], 10)
        self.assert_one_row_per_track(cards[("Artist", "Album (Deluxe)")], 4)
        self.assert_one_row_per_track(cards[("Various Artists", "Hits")], 3)

    def test_paths_under_music_root_are_unchanged(self):
        self.add_album(1, "Artist", "Album", "Artist/Album (2020)", 3, prefix="")
        payload = ls._build_library_payload()
        card = self.cards(payload)[("Artist", "Album")]
        self.assertEqual((card["track_count"], card["not_imported"], card["missing"]), (3, 0, 0))
        self.assertEqual({t["status"] for t in card["tracks"]}, {"imported"})
        self.assertTrue(payload["path_diagnostics"]["ok"])

    def test_foreign_root_with_no_files_is_missing_and_explained(self):
        self.add_album(1, "Artist", "Gone", "Artist/Gone", 2, prefix="/mnt/old", on_disk=False)
        payload = ls._build_library_payload()
        card = self.cards(payload)[("Artist", "Gone")]
        self.assertEqual((card["track_count"], card["missing"], card["not_imported"]), (2, 2, 0))
        self.assertEqual({t["status"] for t in card["tracks"]}, {"missing_file"})
        self.assertIn("no matching file was found", payload["path_diagnostics"]["message"])

    def test_nfd_database_path_matches_nfc_file_name(self):
        # A macOS-made DB stores decomposed names; a Linux listing returns composed ones.
        name = unicodedata.normalize("NFC", "Beyoncé")
        self.add_album(1, name, "Album", f"{name}/Album", 2, prefix="")
        for it in self.items:
            it["path"] = unicodedata.normalize("NFD", it["path"])
        card = self.cards()[(name, "Album")]
        self.assertEqual((card["track_count"], card["not_imported"], card["missing"]), (2, 0, 0))

    def test_nfd_and_nfc_either_side_with_a_foreign_root(self):
        name = unicodedata.normalize("NFC", "Beyoncé")
        for db_form, disk_form in (("NFD", "NFC"), ("NFC", "NFD")):
            with self.subTest(db=db_form, disk=disk_form):
                self.setUp()
                folder = unicodedata.normalize(disk_form, f"{name}/Café")
                self.add_album(1, name, "Album", folder, 3)
                for it in self.items:
                    it["path"] = unicodedata.normalize(db_form, it["path"])
                card = next(al for a in ls._build_library_payload()["artists"] for al in a["albums"])
                self.assertEqual((card["track_count"], card["not_imported"], card["path_unavailable"]), (3, 0, 3))

    def test_nfc_db_with_nfd_files_under_music_root(self):
        name = unicodedata.normalize("NFC", "Beyoncé")
        self.add_album(1, name, "Album", unicodedata.normalize("NFD", f"{name}/Album"), 2, prefix="")
        for it in self.items:
            it["path"] = unicodedata.normalize("NFC", it["path"])
        card = next(al for a in ls._build_library_payload()["artists"] for al in a["albums"])
        self.assertEqual((card["track_count"], card["not_imported"], card["missing"]), (2, 0, 0))

    def test_windows_written_paths_are_a_foreign_root(self):
        # QA F1: C:\Users\x\Music\... was treated as relative under MUSIC_ROOT.
        self.add_album(1, "Artist", "Album", "Artist/Album", 12, prefix="C:/Users/x/Music")
        for it in self.items:
            it["path"] = it["path"].replace("/", "\\")
        payload = ls._build_library_payload()
        self.assert_one_row_per_track(self.cards(payload)[("Artist", "Album")], 12, root="C:\\Users\\x\\Music")
        self.assertEqual(payload["path_diagnostics"]["foreign_roots"], [{"root": "C:/Users/x/Music", "items": 12}])
        # Neither a mount at C:/... nor Beets' one-start migration works for a Windows path on Linux.
        message = payload["path_diagnostics"]["message"]
        self.assertIn("is a Windows path", message)
        self.assertNotIn("MUSIC_ROOT=C:", message)
        self.assertNotIn("for one start", message)

    def test_one_matching_folder_name_is_not_enough(self):
        # QA F3: the DB has /home/x/Music/Other/Hits (no files); /music/Hits is an unrelated album.
        self.add_album(1, "Other", "Hits", "Other/Hits", 3, on_disk=False)
        (self.root / "Hits").mkdir()
        for t in range(1, 4):
            (self.root / f"Hits/{t:02d}.flac").touch()
        payload = ls._build_library_payload()
        cards = self.cards(payload)
        self.assertEqual((cards[("Other", "Hits")]["missing"], cards[("Other", "Hits")].get("path_unavailable", 0)), (3, 0))
        self.assertEqual(cards[("Hits", ls.SINGLES_BUCKET_LABEL)]["not_imported"], 3)
        self.assertIs(cards[("Hits", ls.SINGLES_BUCKET_LABEL)]["singles_bucket"], True)
        self.assertNotIn("singles_bucket", cards[("Other", "Hits")])
        self.assertEqual(payload["path_diagnostics"]["foreign_roots"], [])

    def test_real_album_in_the_artist_folder_is_not_the_singles_bucket(self):
        # QA #1000 N1: a path template can put a Beets album's files straight in the artist folder.
        self.add_album(2, "Artist", "RealAlbum", "Artist", 2, prefix=str(self.root))
        payload = ls._build_library_payload()
        card = self.cards(payload)[("Artist", "RealAlbum")]
        self.assertEqual((card["album_id"], card.get("singles_bucket")), (2, None))
        self.assertNotIn(("Artist", ls.SINGLES_BUCKET_LABEL), self.cards(payload))
        self.assertEqual(ls._library_payload_for_response(payload, False, True)["stats"]["albums"], 1)

    def test_loose_tracks_map_once_an_album_taught_the_root(self):
        self.add_album(2, "Artist", "(Singles)", "Artist", 1)  # /home/x/Music/Artist/01.flac first
        self.add_album(1, "Artist", "Album", "Artist/Album", 2)
        self.items.sort(key=lambda r: r["album_id"], reverse=True)
        payload = ls._build_library_payload()
        self.assertEqual(payload["path_diagnostics"]["found_under_music_root"], 3)

    def test_stale_duplicate_row_stays_missing(self):
        self.add_album(1, "Artist", "Album", "Artist/Album", 3, prefix="")
        self.add_album(1, "Artist", "Album", "Artist/Album", 3, on_disk=False)
        for i, it in enumerate(self.items[3:]):
            it["id"] = 9000 + i
        self.albums.pop()
        card = self.cards()[("Artist", "Album")]
        self.assertEqual((card["track_count"], card["missing"], card["path_unavailable"]), (6, 3, 0))

    def test_present_and_not_imported_files_keep_their_states(self):
        self.add_album(1, "Artist", "Album", "Artist/Album (2020)", 2)
        (self.root / "Artist/Album (2020)/03 extra.flac").touch()
        card = self.cards()[("Artist", "Album")]
        self.assertEqual((card["track_count"], card["not_imported"], card["path_unavailable"]), (3, 1, 2))
        self.assertEqual(sorted(t["status"] for t in card["tracks"]), ["not_imported", "path_unavailable", "path_unavailable"])

    def test_album_detail_shows_one_row_per_track(self):
        self.add_album(1, "Artist", "Album", "Artist/Album (2020)", 12)
        (self.root / "Artist/Album (2020)/13 bonus.flac").touch()
        items = [RemoteItem(dict(r)) for r in self.items]
        album = mock.Mock()
        album.items.return_value = items
        with mock.patch.object(ls, "_album_dir_for_art", return_value=None):
            rows = ls.album_tracks_with_disk_files(album, 1)
        self.assertEqual(len(rows), 13)
        self.assertEqual(sum(1 for r in rows if r["status"] == "path_unavailable"), 12)
        self.assertEqual(sum(1 for r in rows if r["status"] == "not_imported"), 1)


class PathRootResolverTests(unittest.TestCase):
    def test_resolver_probes_once_per_root(self):
        calls = []
        dirs = {"/music/A/B", "/music/A/C"}

        def isdir(d):
            calls.append(d)
            return d in dirs
        res = PathRootResolver("/music", dir_exists=isdir, file_exists=lambda f: True)
        self.assertEqual(res.locate("/home/x/Music/A/B/1.flac"), "/music/A/B/1.flac")
        calls.clear()
        self.assertEqual(res.locate("/home/x/Music/A/C/1.flac"), "/music/A/C/1.flac")
        self.assertEqual(calls, ["/music/A/C"])  # known root: one check, no probing
        self.assertEqual(res.locate("/music/A/B/1.flac"), "")  # under the root: nothing to map
        self.assertEqual(res.stored_candidates("/music/A/B/2.flac"), ["/home/x/Music/A/B/2.flac"])

    def test_diagnose_paths_relative_paths_are_fine(self):
        self.assertTrue(diagnose_paths(["A/B/1.flac", b"A/B/2.flac"], "/music",
                                       dir_exists=lambda d: False)["ok"])


if __name__ == "__main__":
    unittest.main()


class SetupPathWarningTests(unittest.TestCase):
    def test_setup_warns_from_reconcile_or_scan(self):
        import routes_setup
        from backend.library_cache import library_cache
        bad = {"ok": False, "message": "Your Beets database stores 3 track path(s) under /home/x/Music"}
        with mock.patch.object(library_cache, "snapshot", return_value=({"path_diagnostics": bad}, 1.0)):
            self.assertEqual(routes_setup._library_path_warning()[0]["id"], "library_paths_outside_music_root")
        with mock.patch.object(library_cache, "snapshot", return_value=(None, 0.0)):
            self.assertEqual(routes_setup._library_path_warning(), [])  # status poll never scans
            with mock.patch("backend.beets_adapter.beets_adapter.list_item_paths",
                            return_value=["/home/x/Music/A/B/1.flac"]):
                warning = routes_setup._library_path_warning(scan=True)
        self.assertIn("outside the music folder", warning[0]["message"])
