"""Train 4 integration (#994 x #985): the paged /api/library read fetches only
_LIBRARY_TRACK_FIELDS, and those rows must still get #985's path-root result
(a file Beets stores under another root is one path_unavailable row, not a
missing one)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as app_module
import backend.library_service as ls
import routes_library
from backend.library_service import _LIBRARY_TRACK_FIELDS


class PagedLibraryPathRootTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for patcher in (mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}),
                        mock.patch.object(ls, "MUSIC_ROOT", self.root),
                        mock.patch.object(routes_library, "MUSIC_ROOT", self.root)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = app_module.app.test_client()

    def test_fields_limited_page_keeps_path_root_states(self):
        for t in (1, 2):
            f = self.root / "Artist" / "Album (2020)" / f"{t:02d}.flac"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.touch()
        (self.root / "Artist" / "Here.flac").touch()

        def row(iid, path):
            # Exactly the fields the plugin returns for fields=_LIBRARY_TRACK_FIELDS.
            return {"id": iid, "album_id": 7, "path": path, "title": f"T{iid}", "track": iid, "disc": 1,
                    "tracktotal": 2, "disctotal": 1, "mb_trackid": "", "length": 200.0}
        rows = [row(1, "/home/x/Music/Artist/Album (2020)/01.flac"),
                row(2, "/home/x/Music/Artist/Album (2020)/02.flac"),
                row(3, "/home/x/Music/Artist/Gone/03.flac"),
                row(4, str(self.root / "Artist" / "Here.flac"))]
        self.assertTrue(all(set(r) == set(_LIBRARY_TRACK_FIELDS) for r in rows))

        def page(offset=0, limit=50, fields=None):
            self.assertEqual(tuple(fields), _LIBRARY_TRACK_FIELDS)
            return {"items": rows, "offset": offset, "limit": limit, "returned": len(rows), "total": len(rows)}
        with mock.patch.object(routes_library.beets_adapter, "get_items_page", side_effect=page):
            res = self.client.get("/api/library?limit=10")
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        items = {i["id"]: i for i in res.get_json()["items"]}
        for iid in (1, 2):
            self.assertEqual(items[iid]["status"], "path_unavailable")
            self.assertFalse(items[iid]["missing"])
            self.assertTrue(Path(items[iid]["found_path"]).is_file())
            self.assertTrue(items[iid]["path"].startswith("/home/x/Music"))  # stored path unchanged
        self.assertEqual((items[3]["status"], items[3]["missing"]), ("missing_file", True))
        self.assertEqual((items[4]["status"], items[4]["ok"]), ("imported", True))
        self.assertEqual(items[4]["length"], 200.0)


if __name__ == "__main__":
    unittest.main()
