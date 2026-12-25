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
        fields.assert_called_once_with("album", ("mb_albumid",))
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


if __name__ == "__main__":
    unittest.main()
