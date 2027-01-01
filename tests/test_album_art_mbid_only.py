"""Album art is resolved by MusicBrainz ID only (#1009 QA M-B3).

112 "Forever" showed Anna & Kittin "Speicher 112": every art repair path
(per-album Fetch Art, Fetch Missing Art, Rebuild Album Art, post-import art,
/api/release-art) ran a Discogs text search for "112 Forever" and saved the
first hit. These tests fail if any of those paths can pick art by name again.
"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import app as app_module  # noqa: F401  (wires the route modules)
import routes_library
import backend.artwork_service as aws
import backend.musicbrainz_service as mbs

REL = "aaaaaaaa-1111-4111-8111-111111111111"
RG = "bbbbbbbb-2222-4222-8222-222222222222"


def _album(**kw):
    base = dict(id=1878, albumartist="112", artist="112", album="Forever",
                mb_albumid=REL, mb_releasegroupid=RG, artpath=b"")
    base.update(kw)
    return SimpleNamespace(**base)


TEXT_CALLS = []


def _no_text_search(provider, *_a, **_kw):
    # Callers swallow exceptions, so the call is recorded, not just raised.
    TEXT_CALLS.append(provider)
    raise AssertionError("art looked up by artist/album text")


def setUpModule():
    TEXT_CALLS.clear()


def tearDownModule():
    assert not TEXT_CALLS, f"text art searches made: {TEXT_CALLS}"


class RepairAlbumArtTests(unittest.TestCase):
    def _repair(self, album, saved=""):
        calls = []

        def save(aid, url, **kw):
            calls.append((url, kw.get("source")))
            if not saved:
                raise aws.AlbumArtRequestError("No image at that URL (HTTP 404)", 400)
            return {"artpath": saved}
        entry = {"album_id": album.id, "has_local_art": False, "actionable": True}
        with mock.patch.object(aws.lib, "get_album", return_value=album), \
                mock.patch.object(aws, "_album_art_repair_entry", return_value=entry), \
                mock.patch.object(aws, "_album_art_status", return_value={}), \
                mock.patch.object(aws, "_replace_album_art_from_url", side_effect=save), \
                mock.patch.object(aws.provider_boundary, "opened", side_effect=_no_text_search):
            return aws._repair_album_art(album.id, []), calls

    def test_name_collision_only_tries_the_albums_own_caa_art(self):
        result, calls = self._repair(_album())
        self.assertEqual(calls, [
            (f"https://coverartarchive.org/release/{REL}/front-1200", "coverartarchive"),
            (f"https://coverartarchive.org/release-group/{RG}/front-1200", "coverartarchive"),
        ])
        self.assertEqual(result["status"], "failed")

    def test_saved_from_release_stops_there(self):
        result, calls = self._repair(_album(), saved="/music/x/albumart.jpg")
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["status"], "saved")
        self.assertEqual(result["source"], "coverartarchive")

    def test_album_without_mbids_gets_no_art(self):
        with mock.patch.object(aws, "DISCOGS_TOKEN", "t"):
            result, calls = self._repair(_album(mb_albumid="", mb_releasegroupid="not-a-uuid"))
        self.assertEqual(calls, [])
        self.assertEqual(TEXT_CALLS, [])
        self.assertEqual(result["status"], "failed")


class ReleaseArtNoTextFallbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        for p in (mock.patch.object(mbs, "RELEASE_ART_CACHE_DIR", self.cache),
                  mock.patch.object(aws, "RELEASE_ART_CACHE_DIR", self.cache)):
            p.start()
            self.addCleanup(p.stop)

    def test_caa_miss_with_artist_and_album_never_searches_by_name(self):
        with mock.patch.object(mbs, "DISCOGS_TOKEN", "t"), \
                mock.patch.object(mbs, "_release_art_download", return_value="") as dl, \
                mock.patch.object(mbs.provider_boundary, "opened", side_effect=_no_text_search):
            res = mbs._ensure_release_group_art(RG, "112", "Forever")
        self.assertFalse(res["ok"])
        self.assertEqual(TEXT_CALLS, [])
        self.assertEqual([c.args[2] for c in dl.call_args_list], ["coverartarchive"])

    def test_cached_text_search_art_is_not_served(self):
        (self.cache / f"{RG}.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)
        (self.cache / f"{RG}.json").write_text(json.dumps(
            {"mbid": RG, "source": "discogs", "image_file": f"{RG}.jpg", "mime": "image/jpeg"}))
        self.assertEqual(aws._release_art_cache_info(RG), {})
        meta = json.loads((self.cache / f"{RG}.json").read_text())
        meta["source"] = "coverartarchive"
        (self.cache / f"{RG}.json").write_text(json.dumps(meta))
        self.assertTrue(aws._release_art_cache_info(RG).get("url"))


class AlbumArtRouteLevelTests(unittest.TestCase):
    def test_release_only_album_asks_caa_at_release_level(self):
        album = _album(mb_releasegroupid="")
        with app_module.app.test_request_context("/api/albums/1878/art"), \
                mock.patch.object(routes_library.beets_adapter, "open_album_art", side_effect=Exception), \
                mock.patch.object(routes_library.lib, "get_album", return_value=album), \
                mock.patch.object(routes_library.lib, "items", return_value=[]), \
                mock.patch.object(routes_library, "_ensure_release_group_art",
                                  return_value={"ok": False}) as ensure:
            routes_library.album_art(1878)
        ensure.assert_called_once_with(REL, level="release")

    def test_name_only_url_endpoint_is_retired(self):
        with app_module.app.test_request_context("/api/album-art-url?artist=112&album=Forever"), \
                mock.patch.object(aws.provider_boundary, "opened", side_effect=_no_text_search):
            body = routes_library.album_art_url_api().get_json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["url"], "")


if __name__ == "__main__":
    unittest.main()
