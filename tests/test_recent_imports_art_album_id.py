"""GET /api/recent-imports adds ``art_album_id`` to older History rows that
lack ``album_id``, so their covers load; ambiguous or absent matches add
nothing, and the file is never rewritten."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as APP
import routes_import

A = "aaaaaaaa-0000-0000-0000-000000000001"
B = "bbbbbbbb-0000-0000-0000-000000000002"
C = "cccccccc-0000-0000-0000-000000000003"


class RecentImportsArtAlbumIdTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "recent_imports.json"
        p = mock.patch.object(routes_import, "_RECENT_IMPORTS_FILE", self.file)
        p.start()
        self.addCleanup(p.stop)
        routes_import._art_ids_cache = None
        self.addCleanup(setattr, routes_import, "_art_ids_cache", None)
        self.client = APP.app.test_client()

    def _get(self, entries, rows=None, side_effect=None):
        self.file.write_text(json.dumps(entries))
        before = self.file.read_bytes()
        with mock.patch.object(routes_import.beets_adapter, "get_fields",
                               return_value=rows, side_effect=side_effect) as fields:
            res = self.client.get("/api/recent-imports")
        self.assertEqual(self.file.read_bytes(), before)
        return res.get_json()["imports"], fields

    def test_unique_release_match_adds_art_album_id_only(self):
        rows = [{"id": 7, "mb_albumid": A.upper()}, {"id": 8, "mb_albumid": B}, {"id": 9, "mb_albumid": B}]
        out, fields = self._get(
            [{"album": "x", "mb_albumid": A}, {"album": "y", "mb_albumid": B}, {"album": "z", "mb_albumid": C},
             {"album": "w", "mb_albumid": ""}], rows)
        fields.assert_called_once_with("album", ("mb_albumid", "artpath"))
        self.assertEqual(out[0]["art_album_id"], 7)
        self.assertNotIn("album_id", out[0])
        self.assertNotIn("mb_releasegroupid", out[0])
        for e in out[1:]:  # ambiguous, not in library, no release id
            self.assertNotIn("art_album_id", e)

    def test_new_rows_skip_the_library_read(self):
        out, fields = self._get([{"album": "x", "mb_albumid": A, "album_id": 3}], [])
        fields.assert_not_called()
        self.assertNotIn("art_album_id", out[0])

    def test_library_read_failure_keeps_rows(self):
        out, _ = self._get([{"album": "x", "mb_albumid": A}], side_effect=RuntimeError("beets down"))
        self.assertEqual(out, [{"album": "x", "mb_albumid": A}])
        self.assertIsNone(routes_import._art_ids_cache)  # a failure caches nothing

    def test_library_map_is_cached_for_the_ttl(self):
        self.file.write_text(json.dumps([{"album": "x", "mb_albumid": A}]))
        clock = [1000.0]
        with mock.patch.object(routes_import.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(routes_import.beets_adapter, "get_fields",
                                  return_value=[{"id": 7, "mb_albumid": A}]) as fields:
            for _ in range(2):
                self.assertEqual(self.client.get("/api/recent-imports").get_json()["imports"][0]["art_album_id"], 7)
            self.assertEqual(fields.call_count, 1)
            clock[0] += routes_import._ART_IDS_TTL + 1
            self.client.get("/api/recent-imports")
            self.assertEqual(fields.call_count, 2)

    def test_duplicate_records_sharing_one_art_file_use_the_lowest_id(self):
        # Songs of Freedom: two Beets albums, one mb_albumid, one folder, one albumart.jpg.
        art = "/music/Bob Marley/Songs of Freedom/albumart.jpg"
        rows = [{"id": 2309, "mb_albumid": A, "artpath": art}, {"id": 1966, "mb_albumid": A, "artpath": art}]
        out, _ = self._get([{"album": "x", "mb_albumid": A}], rows)
        self.assertEqual(out[0]["art_album_id"], 1966)
        self.assertNotIn("art_disk_path", out[0])

    def test_differing_art_picks_no_album_and_uses_the_folder_cover(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "Artist" / "Album"
            folder.mkdir(parents=True)
            rows = [{"id": 1, "mb_albumid": A, "artpath": str(folder / "albumart.jpg")},
                    {"id": 2, "mb_albumid": A, "artpath": "/elsewhere/cover.jpg"},
                    {"id": 3, "mb_albumid": B, "artpath": ""}, {"id": 4, "mb_albumid": B, "artpath": ""},
                    {"id": 5, "mb_albumid": C, "artpath": ""}, {"id": 6, "mb_albumid": C, "artpath": ""}]
            entries = [{"album": "x", "mb_albumid": A, "aldir": str(folder)},
                       {"album": "y", "mb_albumid": B, "aldir": str(folder)},
                       {"album": "z", "mb_albumid": C, "aldir": "/outside/root"}]
            with mock.patch.object(routes_import, "MUSIC_ROOT", Path(root)):
                out, _ = self._get(entries, rows)  # no cover file yet
                for e in out:
                    self.assertNotIn("art_album_id", e)
                    self.assertNotIn("art_disk_path", e)
                (folder / "cover.jpg").write_bytes(b"x")
                routes_import._art_ids_cache = None
                out, _ = self._get(entries, rows)
            for e in out:
                self.assertNotIn("art_album_id", e)
            self.assertEqual(out[0]["art_disk_path"], str(folder / "cover.jpg"))
            self.assertEqual(out[1]["art_disk_path"], str(folder / "cover.jpg"))  # no artpath at all: ambiguous
            self.assertNotIn("art_disk_path", out[2])  # folder outside the music root

    def test_reimported_release_is_listed_once_keeping_the_transaction_row(self):
        # Production 2026-12-31: four 2 Chainz albums imported in November
        # (rows with no album_id/transaction), re-imported through a
        # transaction and merged into the same album; each was listed twice.
        albums = [("Saks Fifth: The Clearance", 2242), ("Hot Wings Are A Girl\u2019s Best Friend", 2255),
                  ("GOATED: 2 Chainz", 2259), ("FreeBase", 2258)]
        mbid = {name: f"{i:08d}-0000-0000-0000-00000000000{i}" for i, (name, _) in enumerate(albums)}
        new = [{"artist": "2 Chainz", "album": n, "album_id": aid, "mb_albumid": mbid[n],
                "mb_releasegroupid": f"rg-{aid}", "transaction_id": f"txn_{aid}", "imported_at": 1798700000 + aid}
               for n, aid in albums]
        other_edition = {"artist": "2 Chainz", "album": "FreeBase", "album_id": 9, "mb_albumid": B,
                         "mb_releasegroupid": "rg-2258", "imported_at": 1795748305}
        old = [{"artist": "2 Chainz", "album": n, "album_id": None, "mb_albumid": mbid[n].upper(),
                "mb_releasegroupid": None, "transaction_id": None, "imported_at": 1795748000}
               for n, _ in albums]
        no_release = [{"album": "loose", "mb_albumid": ""}, {"album": "loose", "mb_albumid": ""}]
        rows = [{"id": aid, "mb_albumid": mbid[n], "artpath": ""} for n, aid in albums]
        out, _ = self._get(new + [other_edition] + old + no_release, rows)
        self.assertEqual(out, new + [other_edition] + no_release)


if __name__ == "__main__":
    unittest.main()
