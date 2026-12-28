import collections
import unittest

import backend.library_service as ls
from tests.test_library_singletons_in_folders import SingletonsInFoldersTests as Base


class QAExtra(Base):
    def setitems(self, credit_of):
        for row in self.items:
            row["tracktotal"] = 12
            row["albumartist"] = row["artist"] = credit_of(row["path"])

    def complex_shape(self):
        # Primary artist with own album + own singleton (present) + own missing singleton.
        self.albums.append({"id": 1, "albumartist": "Bob Marley & The Wailers", "album": "Exodus",
                            "mb_albumid": "a" * 36, "mb_releasegroupid": "b" * 36})
        self.albums.append({"id": 2, "albumartist": "Bob Marley", "album": "Solo",
                            "mb_albumid": "c" * 36, "mb_releasegroupid": "d" * 36})
        for t in range(1, 3):
            self.item(100 + t, f"Bob Marley & The Wailers/Exodus (1977)/{t:02d}.flac", album_id=1, album="Exodus")
            self.item(200 + t, f"Bob Marley/Solo (1980)/{t:02d}.flac", album_id=2, album="Solo")
        self.item(1, "Bob Marley/One Love/One Love.flac")
        self.item(2, "Bob Marley/Gone/Gone.flac", on_disk=False)
        # Credit bucket 1: present + missing, in Beets album folders.
        self.item(3, "Bob Marley & The Wailers/Exodus (1977)/03 x (01).flac", on_disk=False)
        self.item(4, "Bob Marley & The Wailers/Exodus (1977)/04 y (01).flac")
        # Credit bucket 2: another collab whose first artist is Bob Marley.
        self.item(5, "Bob Marley & Lauryn Hill/Turn/Turn.flac")
        self.item(6, "Bob Marley & Lauryn Hill/Gone2/Gone2.flac", on_disk=False)
        # Collab whose primary is not in the library at all.
        self.item(7, "Nobody & Bob Marley/Z/Z.flac")
        # Untracked loose files in two folders.
        self.file("Bob Marley/loose.flac")
        self.file("Bob Marley & The Wailers/loose.flac")
        self.setitems(lambda p: p.split("/")[0])

    def ids(self, payload):
        c = collections.Counter()
        for a in payload["artists"]:
            for al in a["albums"]:
                if al.get("virtual_appearance") or al.get("folder_fragment_of"):
                    continue
                for t in al.get("tracks") or []:
                    if t.get("id"):
                        c[t["id"]] += 1
        return c

    def test_conservation_both_builders(self):
        self.complex_shape()
        want = {r["id"] for r in self.items}
        for build in (ls._build_library_payload, ls._build_library_payload_fast):
            p = build()
            c = self.ids(p)
            self.assertEqual(set(c), want, build.__name__)
            self.assertEqual([k for k, v in c.items() if v > 1], [], build.__name__)
            for a in p["artists"]:
                buckets = [al for al in a["albums"] if al.get("singles_bucket")]
                self.assertLessEqual(sum(1 for b in buckets if not b.get("virtual_appearance")), 1, a["name"])
                self.assertLessEqual(sum(1 for b in buckets if b.get("virtual_appearance")), 1, a["name"])
                for b in buckets:
                    self.assertEqual(b["expected_track_count"], 0)
                    self.assertEqual(b["extra_track_count"], 0)
                    self.assertEqual(b["mb_missing_count"], b["missing"])
                    self.assertEqual(b["track_count"], len(b["tracks"]))
                # header totals agree with cards
                self.assertEqual(a["total"], sum(al["track_count"] for al in a["albums"]
                                                 if not al.get("folder_fragment_of")), a["name"])
            stats = ls._library_stats_for_artists(p["artists"])
            self.assertEqual(stats["albums"], 2, build.__name__)
            self.assertEqual(stats["singleton_tracks"], 7, build.__name__)
            if build is ls._build_library_payload:
                bm = next(a for a in p["artists"] if a["name"] == "Bob Marley")
                b = next(al for al in bm["albums"] if al.get("singles_bucket") and not al.get("virtual_appearance"))
                self.assertEqual(b["missing"], 3)
                untracked = sorted(t["path"].replace("\\", "/").rsplit("/", 2)[-2] for t in b["tracks"] if not t.get("id"))
                print("\nreconciled BM bucket untracked folders:", untracked, "missing", b["missing"],
                      "not_imported", b["not_imported"], "rows", len(b["tracks"]))
                print("artists:", [(a["name"], [(al["album"], al.get("virtual_appearance"), al["track_count"])
                                                for al in a["albums"]]) for a in p["artists"]])

    def test_idempotent_on_cached_payload(self):
        # A second pass of the merge must not change counts (cache/response reshaping).
        self.complex_shape()
        p = ls._build_library_payload()
        before = [(a["name"], [(al["album"], al["track_count"], al.get("missing")) for al in a["albums"]])
                  for a in p["artists"]]
        for a in p["artists"]:
            a["albums"] = ls._merge_singles_buckets(a["albums"])
        after = [(a["name"], [(al["album"], al["track_count"], al.get("missing")) for al in a["albums"]])
                 for a in p["artists"]]
        self.assertEqual(sorted((n, sorted(x)) for n, x in before), sorted((n, sorted(x)) for n, x in after))


if __name__ == "__main__":
    unittest.main()
