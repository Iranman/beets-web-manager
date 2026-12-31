"""QA #1015 B3: Beets 2.14 stores mb_albumartistids as a LIST. A collaboration
read from a real Library (through the real webmanager plugin) must never be
treated as a single-artist album, so "A & B" never gets A's MBID or photo."""
import os
import shutil
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from beets.library import Album, Item, Library
from beetsplug.web import app as beets_web_app
from beetsplug.webmanager import WebManagerPlugin
from beetsplug.webmanager.auth import set_api_key

import backend.artwork_service as aws
import backend.library_service as ls
from backend.beets_adapter import BeetsAdapter, BeetsAdapterError, BeetsAdapterNotFoundError, StockBeetsLibrary

JAY = "f82bcf78-5b69-4622-a5ef-73800768d9ac"
YE = "164f0d73-1234-4e2c-8743-d77bf2191051"
LID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
EWF = "535afeda-2538-435d-9dd1-5e10be586774"


def setUpModule():
    cfg = tempfile.mkdtemp()
    patcher = mock.patch.dict(os.environ, {"BEETSDIR": cfg})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(shutil.rmtree, cfg, True)


class CollaborationListFieldTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, True)
        self.root = Path(self.td) / "music"
        self.root.mkdir()
        self.lib = Library(os.path.join(self.td, "lib.blb"), directory=str(self.root))
        self.token = "e" * 64
        WebManagerPlugin()
        set_api_key(self.token)
        self.addCleanup(set_api_key, None)
        beets_web_app.config["lib"] = self.lib
        beets_web_app.config["INCLUDE_PATHS"] = True
        beets_web_app.config["TESTING"] = True
        # Beets' real layout: credit folders stamped with the FIRST artist's MBID.
        rows = (("Jay-Z & Kanye West", [JAY, YE], "1", f"Jay-Z & Kanye West ({JAY})"),
                ("Jay-Z feat. Kanye West", [JAY, YE], "2", f"Jay-Z feat. Kanye West ({JAY})"),
                ("Jay-Z", [JAY], "3", f"Jay-Z ({JAY})"),
                ("Legacy & Partner", [], "4", "Legacy & Partner"),
                # NB-1: legacy rows (no mb_albumartistids) with "," and "vs." credits.
                ("Drake, Rihanna", [], "5", "Drake, Rihanna"),
                ("Drake vs. Rihanna", [], "6", "Drake vs. Rihanna"),
                # A band name with a comma whose row DOES carry its one MBID keeps it.
                ("Earth, Wind & Fire", [EWF], "7", f"Earth, Wind & Fire ({EWF})"))
        for name, ids, rg, folder in rows:
            album = Album(album=f"A{rg}", albumartist=name, mb_albumartistid=EWF if rg == "7" else JAY,
                          mb_albumartistids=ids,
                          mb_releasegroupid=f"00000000-0000-0000-0000-00000000000{rg}")
            self.lib.add(album)
            art = self.root / folder / f"A{rg}" / "cover.jpg"
            art.parent.mkdir(parents=True)
            art.write_bytes(b"jpg")
            album.artpath = str(art).encode()
            album.store()
            self.lib.add(Item(title="t", artist=name, albumartist=name, album=f"A{rg}", album_id=album.id, track=1,
                              path=str(art.parent / "01.flac").encode()))
            (art.parent / "01.flac").write_bytes(b"x")
            if rg == "3":
                self.solo_id = album.id
        # A disk-only (Lidarr) folder Beets does not track, stamped with its artist.
        lidarr = self.root / f"Lidarr Only ({LID})" / "Album (2001)"
        lidarr.mkdir(parents=True)
        (lidarr / "01.flac").write_bytes(b"x")
        self.lib._connection().commit()
        self.client = beets_web_app.test_client()
        self.adapter = BeetsAdapter()
        self.adapter._request = self._request

    def _request(self, method, path, params=None, json_data=None, headers=None, timeout=None):
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        h = {"Authorization": f"Bearer {self.token}"} if path.startswith("/webmanager") else {}
        resp = self.client.open(path + q, method=method, headers=h)
        if resp.status_code == 404:
            raise BeetsAdapterNotFoundError("nf", status_code=404)
        if resp.status_code >= 400:
            raise BeetsAdapterError("err", status_code=resp.status_code)
        return resp.get_json()

    def test_beets_really_stores_a_list(self):
        album = next(a for a in self.lib.albums() if a.albumartist == "Jay-Z & Kanye West")
        self.assertIsInstance(album.mb_albumartistids, (list, tuple))

    def test_name_mapping_refuses_collaborations(self):
        lib = StockBeetsLibrary(self.adapter)
        with mock.patch.object(aws, "lib", lib):
            self.assertEqual(aws._artist_library_identity("Jay-Z & Kanye West"), ("", ""))
            self.assertEqual(aws._artist_library_identity("Jay-Z feat. Kanye West"), ("", ""))
            self.assertEqual(aws._artist_library_identity("Legacy & Partner"), ("", ""))  # NB-A
            self.assertEqual(aws._artist_library_identity("Drake, Rihanna"), ("", ""))  # NB-1
            self.assertEqual(aws._artist_library_identity("Drake vs. Rihanna"), ("", ""))  # NB-1
            self.assertEqual(aws._artist_library_identity("Earth, Wind & Fire")[0], EWF)
            self.assertEqual(aws._artist_library_identity("Jay-Z"), (JAY, f"/api/albums/{self.solo_id}/art"))

    def test_library_payload_entries(self):
        lib = StockBeetsLibrary(self.adapter)
        with tempfile.TemporaryDirectory() as cache, \
                mock.patch.object(aws, "ARTIST_IMAGE_CACHE_DIR", Path(cache)), \
                mock.patch.object(ls, "MUSIC_ROOT", self.root), \
                mock.patch.object(ls, "lib", lib), mock.patch.object(aws, "lib", lib), \
                mock.patch.object(ls, "_load_pending_reviews", return_value=[]):
            payload = ls._build_library_payload_fast()
        by_name = {a["name"]: a for a in payload["artists"]}
        # The "&" collaboration is shown under its first artist and as an
        # appearance under Kanye West; "feat." keeps its own card.
        collab_album = next(al for al in by_name["Jay-Z"]["albums"] if al["albumartist"] == "Jay-Z & Kanye West")
        self.assertEqual(collab_album["mb_albumartistids"], f"{JAY}; {YE}")  # not "['…', '…']"
        self.assertEqual(aws._album_single_artist_mbid(collab_album), "")
        # Only the feat./collab albums: no single-artist MBID, no photo.
        self.assertEqual(by_name["Jay-Z feat. Kanye West"]["mb_artistid"], "")
        self.assertEqual(by_name["Kanye West"]["mb_artistid"], "")
        self.assertEqual(aws._artist_entry_mbid({"name": "Jay-Z & Kanye West", "albums": [collab_album]}), "")
        # Jay-Z's own solo album still identifies him.
        self.assertEqual(by_name["Jay-Z"]["mb_artistid"], JAY)

    def test_full_builder_ignores_first_artist_stamp_on_credit_folders(self):  # B4
        lib = StockBeetsLibrary(self.adapter)
        with tempfile.TemporaryDirectory() as cache, \
                mock.patch.object(aws, "ARTIST_IMAGE_CACHE_DIR", Path(cache)), \
                mock.patch.object(ls, "MUSIC_ROOT", self.root), \
                mock.patch.object(ls, "lib", lib), mock.patch.object(aws, "lib", lib), \
                mock.patch.object(ls, "_load_pending_reviews", return_value=[]):
            payload = ls._build_library_payload()
        ids = {a["name"]: a["mb_artistid"] for a in payload["artists"]}
        for name in ids:
            if "Kanye" in name or "Partner" in name:
                self.assertEqual(ids[name], "", name)
        self.assertIn("Jay-Z feat. Kanye West", ids)
        self.assertIn("Legacy & Partner", ids)
        self.assertEqual((ids.get("Drake, Rihanna"), ids.get("Drake vs. Rihanna")), ("", ""))  # NB-1
        self.assertEqual(ids.get("Earth, Wind & Fire"), EWF)
        self.assertEqual(ids["Jay-Z"], JAY)
        self.assertEqual(ids.get("Lidarr Only"), LID)


if __name__ == "__main__":
    unittest.main()
