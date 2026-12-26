"""QA #945: art_album_id resolves through the real webmanager fields read
(real Beets Library, real plugin over a Flask test client), so a field the
plugin refuses to serve (READ_FIELDS) cannot silently disable the covers."""
import json
import os
import shutil
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from beets.library import Album, Library
from beetsplug.web import app as beets_web_app
from beetsplug.webmanager import WebManagerPlugin
from beetsplug.webmanager.auth import set_api_key

from backend.beets_adapter import BeetsAdapterError

A = "aaaaaaaa-0000-0000-0000-000000000001"
B = "bbbbbbbb-0000-0000-0000-000000000002"


def setUpModule():
    cfg = tempfile.mkdtemp()
    patcher = mock.patch.dict(os.environ, {"BEETSDIR": cfg, "BEETS_WEB_AUTH_DISABLED": "1"})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(shutil.rmtree, cfg, True)


class RecentImportsRealPluginTests(unittest.TestCase):
    def setUp(self):
        import app as APP
        import routes_import
        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, True)
        lib = Library(os.path.join(td, "lib.blb"), directory=td)
        for mbid in (A, B, B):  # B is held by two albums: ambiguous
            lib.add(Album(album="x", albumartist="y", mb_albumid=mbid))
        self.a_id = next(a.id for a in lib.albums() if a.mb_albumid == A)
        token = "e" * 64
        WebManagerPlugin()
        set_api_key(token)
        self.addCleanup(set_api_key, None)
        beets_web_app.config["lib"] = lib
        beets_web_app.config["TESTING"] = True
        client = beets_web_app.test_client()

        def _request(method, path, params=None, json_data=None, headers=None, timeout=None):
            q = ("?" + urllib.parse.urlencode(params)) if params else ""
            resp = client.open(path + q, method=method, headers={"Authorization": f"Bearer {token}"})
            if resp.status_code >= 400:
                raise BeetsAdapterError("err", status_code=resp.status_code)
            return resp.get_json()

        p = mock.patch.object(routes_import.beets_adapter, "_request", side_effect=_request)
        p.start()
        self.addCleanup(p.stop)
        self.file = Path(td) / "recent_imports.json"
        f = mock.patch.object(routes_import, "_RECENT_IMPORTS_FILE", self.file)
        f.start()
        self.addCleanup(f.stop)
        self.app_client = APP.app.test_client()

    def test_real_fields_read_resolves_unique_and_skips_ambiguous(self):
        self.file.write_text(json.dumps([{"album": "a", "mb_albumid": A}, {"album": "b", "mb_albumid": B}]))
        out = self.app_client.get("/api/recent-imports").get_json()["imports"]
        self.assertEqual(out[0].get("art_album_id"), self.a_id)
        self.assertNotIn("art_album_id", out[1])
        self.assertNotIn("album_id", out[0])


if __name__ == "__main__":
    unittest.main()
