"""Beets singletons (album_id 0) are never album cards, whatever folder they
sit in. Production v0.23.0: 561 singletons in per-track sub-folders
(Artist/<title>/file) showed as album cards with album_id 0 ("0:Anywhere").
Rule: a Beets item with no album goes to its artist's one SINGLES_BUCKET_LABEL
card; a folder keeps a card only for its other rows, so a folder of
untracked (never imported) files stays a disk-only album card."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.acquisition_service as acq
import backend.library_service as ls
from backend.beets_adapter import RemoteAlbum, RemoteItem


class SingletonsInFoldersTests(unittest.TestCase):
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

    def file(self, rel):
        (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.root / rel).touch()

    def item(self, iid, rel, album_id=0, album="", on_disk=True):
        if on_disk:
            self.file(rel)
        self.items.append({"id": iid, "album_id": album_id, "path": rel, "title": Path(rel).stem,
                           "track": 1, "disc": 1, "tracktotal": 0, "disctotal": 1, "albumartist": "112",
                           "artist": "112", "album": album, "year": 2001, "mb_trackid": ""})

    def build_production_shape(self):
        self.albums.append({"id": 1, "albumartist": "112", "album": "Room 222", "mb_albumid": "a" * 36,
                            "mb_releasegroupid": "b" * 36})
        for t in range(1, 4):
            self.item(100 + t, f"112/Room 222 (1998)/{t:02d}.flac", album_id=1, album="Room 222")
        # Singletons, each in its own sub-folder (path depth 3), as on production.
        self.item(1, "112/Anywhere/Anywhere.flac", album="Anywhere")
        self.item(2, "112/Peaches & Cream/Peaches & Cream.flac", album="Peaches & Cream")
        self.item(3, "112/112/Only You.flac", album="112")
        self.item(4, "112/Room 222 (1998)/Bonus singleton.flac")       # inside a real album folder
        self.item(5, "112/Gone/Gone.flac", album="Gone", on_disk=False)  # missing singleton
        self.item(6, "112/Mixed/Single.flac", album="Mixed")
        self.file("112/Mixed/never imported.flac")
        for t in range(1, 3):  # a real untracked album: no Beets item at all
            self.file(f"112/Untracked (2001)/{t:02d}.flac")
        self.file("112/loose.flac")                                    # disk-only loose file (#1000)

    def test_singletons_in_subfolders_are_one_bucket(self):
        self.build_production_shape()
        payload = ls._build_library_payload()
        artist = next(a for a in payload["artists"] if a["name"] == "112")
        cards = {al["album"]: al for al in artist["albums"]}
        self.assertEqual(set(cards), {"Room 222", "Untracked", "Mixed", ls.SINGLES_BUCKET_LABEL})
        bucket = cards[ls.SINGLES_BUCKET_LABEL]
        self.assertIs(bucket["singles_bucket"], True)
        self.assertEqual(bucket["album_id"], 0)
        self.assertEqual(sorted(t["id"] for t in bucket["tracks"]), [0, 1, 2, 3, 4, 5, 6])
        self.assertEqual((bucket["missing"], bucket["not_imported"]), (1, 1))
        # The real album keeps only its own rows; the untracked album stays an album.
        self.assertEqual(sorted(t["id"] for t in cards["Room 222"]["tracks"]), [101, 102, 103])
        self.assertEqual((cards["Untracked"]["not_imported"], cards["Untracked"]["album_id"]), (2, 0))
        self.assertEqual([t["status"] for t in cards["Mixed"]["tracks"]], ["not_imported"])
        self.assertEqual(sum(1 for al in artist["albums"] if al.get("singles_bucket")), 1)
        # The artist header totals agree with the cards.
        self.assertEqual(artist["total"], sum(al["track_count"] for al in artist["albums"]))

        stats = ls._library_stats_for_artists(payload["artists"])
        self.assertEqual(stats["albums"], 1)
        self.assertEqual(stats["singleton_tracks"], 6)
        self.assertEqual(stats["disk_only_albums"], 2)  # Untracked and Mixed, never the bucket

        # Without disk-only cards the bucket stays (it holds Beets singletons).
        slim = ls._library_payload_for_response(payload, False, False)
        names = {al["album"] for a in slim["artists"] for al in a["albums"]}
        self.assertEqual(names, {"Room 222", ls.SINGLES_BUCKET_LABEL})

    def test_folder_of_only_untracked_files_is_still_an_album(self):
        for t in range(1, 3):
            self.file(f"112/Untracked/{t:02d}.flac")
        cards = {al["album"]: al for a in ls._build_library_payload()["artists"] for al in a["albums"]}
        self.assertEqual(set(cards), {"Untracked"})
        self.assertNotIn("singles_bucket", cards["Untracked"])

    def test_same_name_artist_folders_share_one_bucket(self):
        self.item(1, "112/A/A.flac")
        self.item(2, "112 (9132d515-dc0e-4494-85ae-20f06eed14f9)/B/B.flac")
        artists = [a for a in ls._build_library_payload()["artists"] if a["name"] == "112"]
        self.assertEqual(len(artists), 1)
        buckets = [al for al in artists[0]["albums"] if al.get("singles_bucket")]
        self.assertEqual([sorted(t["id"] for t in b["tracks"]) for b in buckets], [[1, 2]])
        self.assertEqual(buckets[0]["track_count"], 2)

    def test_missing_singleton_of_an_artist_not_on_disk_is_a_bucket(self):
        self.item(7, "Nobody/Song/Song.flac", album="Song", on_disk=False)
        self.items[-1]["albumartist"] = self.items[-1]["artist"] = "Nobody"
        payload = ls._build_library_payload()
        cards = [al for a in payload["artists"] for al in a["albums"]]
        self.assertEqual([(c["album"], c.get("singles_bucket")) for c in cards], [(ls.SINGLES_BUCKET_LABEL, True)])

    def collab_shape(self):
        """Production v0.24.0 (Bob Marley): a 'Bob Marley' folder with its own
        singleton, and singletons credited to 'Bob Marley & The Wailers' whose
        files sit (or sat) inside that folder's Beets album folders. The
        collaboration view moves the credit bucket to Bob Marley, who already
        has a bucket: the second bucket was dropped with its tracks."""
        self.albums.append({"id": 1, "albumartist": "Bob Marley & The Wailers", "album": "Exodus",
                            "mb_albumid": "a" * 36, "mb_releasegroupid": "b" * 36})
        for t in range(1, 3):
            self.item(100 + t, f"Bob Marley & The Wailers/Exodus (1977)/{t:02d}.flac", album_id=1, album="Exodus")
        self.item(1, "Bob Marley/One Love/One Love.flac")
        self.item(2, "Bob Marley & The Wailers/Exodus (1977)/03 Guiltiness (01).flac", on_disk=False)
        self.item(3, "Bob Marley & The Wailers/Exodus (1977)/04 Jamming (01).flac")
        for row in self.items:
            row["tracktotal"] = 10  # singletons keep their source album's tracktotal
            if row["path"].startswith("Bob Marley & The Wailers"):
                row["albumartist"] = row["artist"] = "Bob Marley & The Wailers"
            else:
                row["albumartist"] = row["artist"] = "Bob Marley"

    def assert_every_singleton_in_one_bucket(self, payload):
        buckets = [al for a in payload["artists"] if a["name"] == "Bob Marley"
                   for al in a["albums"] if al.get("singles_bucket") and not al.get("virtual_appearance")]
        self.assertEqual(len(buckets), 1)
        self.assertEqual(sorted(t["id"] for t in buckets[0]["tracks"]), [1, 2, 3])
        self.assertEqual(buckets[0]["track_count"], 3)
        # Never counted in album completeness (owner rule), whatever tracktotal says.
        for a in payload["artists"]:
            for al in a["albums"]:
                if al.get("singles_bucket"):
                    self.assertEqual(al["expected_track_count"], 0, a["name"])
                    self.assertEqual(al["extra_track_count"], 0, a["name"])
                    self.assertEqual(al["mb_missing_count"], al["missing"], a["name"])

    def test_collaboration_bucket_is_merged_not_dropped_reconciled(self):
        self.collab_shape()
        payload = ls._build_library_payload()
        self.assert_every_singleton_in_one_bucket(payload)
        bucket = next(al for a in payload["artists"] if a["name"] == "Bob Marley"
                      for al in a["albums"] if al.get("singles_bucket") and not al.get("virtual_appearance"))
        self.assertEqual(bucket["missing"], 1)
        self.assertEqual(bucket["mb_missing_count"], 1)

    def test_collaboration_bucket_is_merged_not_dropped_fast(self):
        self.collab_shape()
        self.assert_every_singleton_in_one_bucket(ls._build_library_payload_fast())

    def test_both_builders_list_every_beets_item(self):
        self.collab_shape()
        for build in (ls._build_library_payload, ls._build_library_payload_fast):
            ids = {t["id"] for a in build()["artists"] for al in a["albums"]
                   if not al.get("virtual_appearance") for t in al.get("tracks") or [] if t["id"]}
            self.assertEqual(ids, {r["id"] for r in self.items}, build.__name__)


class FindMusicIgnoresSinglesBucketTests(unittest.TestCase):
    def test_singles_bucket_is_not_a_find_music_row(self):
        # Production v0.24.0: Aaliyah's bucket held 3 singletons with tracktotal 100 ("97 missing").
        rows = [{"id": i, "album_id": 0, "status": "imported", "ok": True, "missing": False,
                 "tracktotal": 100, "disc": 1, "mb_trackid": ""} for i in (1, 2, 3)]
        bucket = {"album": ls.SINGLES_BUCKET_LABEL, "album_id": 0, "singles_bucket": True, "track_count": 3,
                  "expected_track_count": 100, "missing": 0, "not_imported": 0, "tracks": rows,
                  "albumartist": "Aaliyah", "mb_albumid": "", "mb_releasegroupid": ""}
        payload = {"ok": True, "artists": [{"name": "Aaliyah", "albums": [bucket]}], "stats": {}}
        with mock.patch.object(acq, "get_library_payload", return_value=payload), \
             mock.patch.object(acq, "_acq_needs_acquisition", side_effect=AssertionError("bucket reached Find Music")), \
             mock.patch.object(acq, "_acq_fetch_lidarr_wanted", return_value=([], "")), \
             mock.patch.object(acq, "settle_lidarr_search_claims"):
            acq._build_acquisition_queue_payload()


if __name__ == "__main__":
    unittest.main()
