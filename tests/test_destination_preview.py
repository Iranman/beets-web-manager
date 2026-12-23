"""Import target preview = the destination Beets computes (plugin 1.30.0).

Both layers over a real temporary Beets Library and the real webmanager
plugin (Flask test client, no mocks of Beets): the plugin's
``POST /webmanager/destination_preview`` and Web Manager's
``_build_import_target_preview``. Each "matches Beets" case previews first,
then adds the same metadata to the library as a real album and compares with
that item's own ``Item.destination()``.
"""
import os
import shutil
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from beets import config as beets_config
from beets.library import Item, Library
from beetsplug.web import app as beets_web_app
from beetsplug.webmanager import WebManagerPlugin
from beetsplug.webmanager.auth import set_api_key

import backend.import_service as import_service
from backend.beets_adapter import BeetsAdapter, BeetsAdapterError, BeetsAdapterNotFoundError

RG = "11111111-1111-4111-8111-111111111111"
REL = "44444444-4444-4444-8444-444444444444"
ALBUM = {"albumartist": "112", "album": "Forever", "year": 2020, "mb_releasegroupid": RG, "mb_albumid": REL}
TRACKS = [{"title": "Intro", "track": 1, "ext": "mp3"}, {"title": "Dance / Grind", "track": 2, "ext": "mp3"}]


def setUpModule():
    cfg = tempfile.mkdtemp()  # backend.app_runtime defaults BEETSDIR to /config
    patcher = mock.patch.dict(os.environ, {"BEETSDIR": cfg})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(shutil.rmtree, cfg, True)


class _PluginCase(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, True)
        self.root = Path(self.td) / "music"
        self.root.mkdir()
        self.lib = Library(os.path.join(self.td, "lib.blb"), directory=str(self.root))
        self.addCleanup(lambda: self.lib._connection().close())
        sources = list(beets_config.sources)
        self.addCleanup(lambda: beets_config.sources.__setitem__(slice(None), sources))
        self.token = "e" * 64
        WebManagerPlugin()
        set_api_key(self.token)
        self.addCleanup(set_api_key, None)
        beets_web_app.config["lib"] = self.lib
        beets_web_app.config["TESTING"] = True
        self.client = beets_web_app.test_client()

    def post(self, body, token=None):
        return self.client.post("/webmanager/destination_preview", json=body,
                                headers={"Authorization": f"Bearer {token or self.token}"})

    def preview(self, album=ALBUM, tracks=TRACKS):
        res = self.post({"album": album, "items": tracks})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    def beets_destinations(self, album=ALBUM, tracks=TRACKS):
        """Add the album for real, then ask Beets where its items belong."""
        items = []
        for t in tracks:
            fields = {k: v for k, v in t.items() if k != "ext"}
            src = Path(self.td) / "src" / f"{t['track']}.{t['ext']}"
            src.parent.mkdir(exist_ok=True)
            src.write_bytes(b"x")
            items.append(Item(path=str(src).encode(), **album, **fields))
        self.lib.add_album(items)
        return [os.fsdecode(i.destination()) for i in items]


class DestinationPreviewOperationTests(_PluginCase):
    def test_beets_default_paths_match_beets_destination(self):
        res = self.preview()
        self.assertTrue(res["reliable"], res["reasons"])
        got = [r["destination"] for r in res["items"]]
        self.assertEqual(got, self.beets_destinations())
        # Beets' stock default: $albumartist/$album%aunique{}/$track $title
        self.assertEqual(Path(got[0]), self.root / "112" / "Forever" / "01 Intro.mp3")
        self.assertEqual(Path(got[1]).name, "02 Dance _ Grind.mp3")  # Beets' replacements

    def test_custom_default_path_matches_beets_destination(self):
        beets_config["paths"]["default"] = "$albumartist/[$year] $album {$mb_releasegroupid}/%left{$title,5} - $track"
        res = self.preview()
        self.assertTrue(res["reliable"], res["reasons"])
        self.assertEqual(res["path_query"], "default")
        got = [r["destination"] for r in res["items"]]
        self.assertEqual(got, self.beets_destinations())
        self.assertEqual(Path(got[0]).parent, self.root / "112" / f"[2020] Forever {{{RG}}}")

    def test_various_artists_release_uses_beets_comp_format(self):
        va = {**ALBUM, "albumartist": beets_config["va_name"].as_str()}
        res = self.preview(album=va)
        self.assertTrue(res["reliable"], res["reasons"])
        self.assertEqual(res["path_query"], "comp:true")
        self.assertEqual(Path(res["items"][0]["destination"]).parent, self.root / "Compilations" / "Forever")

    def test_field_known_only_after_import_is_not_reliable(self):
        beets_config["paths"]["default"] = "$albumartist/$album ($label)/$track $title"
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$label" in r for r in res["reasons"]), res["reasons"])

    def test_query_on_unknown_field_is_not_reliable(self):
        beets_config["paths"]["albumtype:soundtrack"] = "Soundtracks/$album/$track $title"
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$albumtype" in r for r in res["reasons"]), res["reasons"])

    def test_plugin_template_function_is_not_reliable(self):
        beets_config["paths"]["default"] = "%bucket{$albumartist}/$album/$track $title"
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("%bucket" in r for r in res["reasons"]), res["reasons"])

    def test_original_date_makes_year_unknown(self):
        beets_config["paths"]["default"] = "$albumartist/$album ($year)/$track $title"
        beets_config["original_date"] = True
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("$year" in r for r in res["reasons"]), res["reasons"])

    def test_aunique_with_an_existing_twin_album_is_not_reliable(self):
        self.beets_destinations()  # the library now has 112 / Forever
        res = self.preview()
        self.assertFalse(res["reliable"])
        self.assertTrue(any("disambiguator" in r for r in res["reasons"]), res["reasons"])

    def test_preview_writes_nothing(self):
        self.preview()
        self.assertEqual(len(list(self.lib.items())), 0)
        self.assertEqual(len(list(self.lib.albums())), 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_bad_requests_are_refused_without_echo(self):
        for body in ({}, {"album": ALBUM}, {"album": ALBUM, "items": []},
                     {"album": ALBUM, "items": [{"title": "x", "track": 1, "ext": "../etc"}]},
                     {"album": ALBUM, "items": [{"title": "x", "track": "1; drop", "ext": "mp3"}]},
                     {"album": {**ALBUM, "year": "2020"}, "items": TRACKS}):
            res = self.post(body)
            self.assertEqual(res.status_code, 400, body)
            self.assertNotIn("drop", res.get_data(as_text=True))

    def test_requires_auth_and_is_advertised(self):
        self.assertEqual(self.post({"album": ALBUM, "items": TRACKS}, token="c" * 64).status_code, 401)
        status = self.client.get("/webmanager/status", headers={"Authorization": f"Bearer {self.token}"})
        self.assertIn("destination_preview", status.get_json()["capabilities"])


class ImportTargetPreviewUsesBeetsTests(_PluginCase):
    """Web Manager side: adapter + _build_import_target_preview end to end."""

    def setUp(self):
        super().setUp()
        self.adapter = BeetsAdapter()
        self.adapter._request = self._request
        self.src = Path(self.td) / "downloads" / "112 - Forever"
        self.src.mkdir(parents=True)
        self.files = [self.src / "01 intro.mp3", self.src / "02 dance.mp3"]
        for f in self.files:
            f.write_bytes(b"x")
        for p in (
            mock.patch.object(import_service, "beets_adapter", self.adapter),
            mock.patch.object(import_service, "_resolve_import_review_source_path", return_value=(self.src, None)),
            mock.patch.object(import_service, "_target_preview_source_files", return_value=self.files),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _request(self, method, path, params=None, json_data=None, headers=None, timeout=None):
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        resp = self.client.open(path + q, method=method, json=json_data,
                                headers={"Authorization": f"Bearer {self.token}"})
        if resp.status_code == 404:
            raise BeetsAdapterNotFoundError("nf", status_code=404)
        if resp.status_code >= 400:
            raise BeetsAdapterError("err", status_code=resp.status_code)
        return resp.get_json()

    def payload(self):
        return {
            "path": str(self.src), "release_group_id": RG, "representative_release_id": REL,
            "artist": "112", "album": "Forever", "year": "2020", "identity_validated": True,
            "track_mapping": [
                {"num": 1, "status": "matched", "mb_title": "Intro", "local_title": "intro"},
                {"num": 2, "status": "matched", "mb_title": "Dance / Grind", "local_title": "dance"},
            ],
        }

    def test_preview_is_the_folder_beets_writes(self):
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "beets")
        expected = self.beets_destinations()
        self.assertEqual([t["target_path"] for t in preview["tracks"]], [str(Path(p)) for p in expected])
        self.assertEqual(preview["album_path"], str(Path(expected[0]).parent))
        self.assertEqual(preview["album_folder"], "112/Forever")
        self.assertNotIn("(2020)", preview["album_path"])  # not Web Manager's old layout
        self.assertTrue(preview["safe"], preview["blocked_reasons"])

    def test_custom_paths_preview_is_the_folder_beets_writes(self):
        beets_config["paths"]["default"] = "$albumartist/$year - $album/$track. $title"
        preview = import_service._build_import_target_preview(self.payload())
        expected = self.beets_destinations()
        self.assertEqual([t["target_path"] for t in preview["tracks"]], [str(Path(p)) for p in expected])
        self.assertEqual(preview["album_folder"], "112/2020 - Forever")

    def test_unreliable_destination_shows_no_path_and_says_why(self):
        beets_config["paths"]["default"] = "$albumartist/$album ($label)/$track $title"
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "unavailable")
        self.assertEqual(preview["album_path"], "")
        self.assertEqual(preview["album_folder"], "")
        self.assertTrue(all(t["target_path"] == "" for t in preview["tracks"]))
        self.assertTrue(any("$label" in w for w in preview["warnings"]), preview["warnings"])
        self.assertEqual(preview["tracks_to_import_count"], 2)
        self.assertTrue(preview["safe"], preview["blocked_reasons"])

    def test_beets_unavailable_shows_no_path(self):
        def down(*_a, **_k):
            raise BeetsAdapterError("down", status_code=503)
        self.adapter._request = down
        preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "unavailable")
        self.assertEqual(preview["album_path"], "")
        self.assertTrue(any("not available" in w for w in preview["warnings"]), preview["warnings"])

    def test_destination_outside_the_library_is_never_shown(self):
        outside = str(Path(self.td) / "elsewhere" / "x.mp3")
        with mock.patch.object(self.adapter, "preview_destinations", return_value={
                "reliable": True, "reasons": [], "library_directory": str(self.root),
                "items": [{"destination": outside}, {"destination": outside}]}):
            preview = import_service._build_import_target_preview(self.payload())
        self.assertEqual(preview["destination_source"], "unavailable")
        self.assertEqual(preview["album_path"], "")
        self.assertTrue(any("outside its library directory" in w for w in preview["warnings"]), preview["warnings"])

    def test_folder_already_in_place_is_not_a_conflict(self):
        dest = self.root / "112" / "Forever"
        dest.mkdir(parents=True)
        files = [dest / "01 Intro.mp3", dest / "02 Dance _ Grind.mp3"]
        for f in files:
            f.write_bytes(b"x")
        with mock.patch.object(import_service, "_resolve_import_review_source_path", return_value=(dest, None)), \
                mock.patch.object(import_service, "_target_preview_source_files", return_value=files):
            preview = import_service._build_import_target_preview({**self.payload(), "path": str(dest)})
        self.assertTrue(preview["target_folder_exists"])
        self.assertFalse(preview["target_folder_conflict"])
        self.assertEqual(preview["already_imported_count"], 2)

    def test_existing_target_folder_still_blocks(self):
        (self.root / "112" / "Forever").mkdir(parents=True)
        preview = import_service._build_import_target_preview(self.payload())
        self.assertTrue(preview["target_folder_exists"])
        self.assertIn("target album folder already exists", preview["blocked_reasons"])


if __name__ == "__main__":
    unittest.main()
