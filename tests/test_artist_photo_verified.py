"""Artist photos come only from the artist's verified MusicBrainz Artist MBID:
MB url-rels -> Wikidata P18 on Wikimedia Commons (free licence only), then the
MB-linked Discogs artist ID. No name search anywhere; misses are cached."""
import ast
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from PIL import Image

import app as app_module
import routes_library
import backend.artwork_service as aws

MBID = "0383dadf-2a4e-4d10-a46a-e9e041da8eb3"
QID = "Q42"
MB_URL = f"https://musicbrainz.org/ws/2/artist/{MBID}?inc=url-rels&fmt=json"
THUMB = "https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Photo.jpg/640px-Photo.jpg"
DISCOGS_IMG = "https://i.discogs.com/abc/photo.jpg"


def _jpeg():
    buf = io.BytesIO()
    Image.effect_noise((32, 32), 60).convert("RGB").save(buf, format="JPEG")
    return buf.getvalue()


def _mb(wikidata=True, discogs=True, **extra):
    rels = []
    if wikidata:
        rels.append({"type": "wikidata", "url": {"resource": f"https://www.wikidata.org/wiki/{QID}"}})
    if discogs:
        rels.append({"type": "discogs", "url": {"resource": "https://www.discogs.com/artist/123-Some-Artist"}})
    return {"id": MBID, "name": "10X", "relations": rels, **extra}


_CLAIMS = {"claims": {"P18": [{"mainsnak": {"snaktype": "value", "datavalue": {"value": "Photo.jpg"}},
                               "rank": "normal"}]}}


def _commons(license_code="cc-by-sa-4.0", short="CC BY-SA 4.0", **meta):
    ext = {"License": {"value": license_code}, "LicenseShortName": {"value": short},
           "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0"},
           "Artist": {"value": '<a href="//commons.wikimedia.org/wiki/User:X">Jane &amp; Co</a>'}}
    ext.update({k: {"value": v} for k, v in meta.items()})
    return {"query": {"pages": [{"title": "File:Photo.jpg", "imageinfo": [{
        "url": "https://upload.wikimedia.org/wikipedia/commons/a/ab/Photo.jpg", "thumburl": THUMB,
        "descriptionurl": "https://commons.wikimedia.org/wiki/File:Photo.jpg", "mime": "image/jpeg",
        "extmetadata": ext}]}]}}


_DISCOGS = {"id": 123, "images": [{"type": "secondary", "uri": "https://i.discogs.com/other.jpg"},
                                  {"type": "primary", "uri": DISCOGS_IMG}]}


def _http(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(b""))


class _Resp(io.BytesIO):
    pass


class VerifiedArtistPhotoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patches = [mock.patch.object(aws, "ARTIST_IMAGE_CACHE_DIR", Path(self.tmp.name)),
                   mock.patch.object(aws, "_ARTIST_PHOTO_INTERVALS", {}),
                   mock.patch.object(aws, "_artist_photo_cooldown_until", [0.0]),
                   mock.patch.object(aws, "DISCOGS_TOKEN", "tok-test")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.calls = []
        self.routes = {}

    def _route(self, mb=None, claims=None, commons=None, discogs=None, image=None):
        self.routes = {"musicbrainz.org": mb if mb is not None else _mb(),
                       "www.wikidata.org": claims if claims is not None else _CLAIMS,
                       "commons.wikimedia.org": commons if commons is not None else _commons(),
                       "api.discogs.com": discogs if discogs is not None else _DISCOGS,
                       "upload.wikimedia.org": image if image is not None else _jpeg(),
                       "i.discogs.com": image if image is not None else _jpeg()}

    @contextlib.contextmanager
    def _fake_opened_public(self, provider, url, **kw):
        self.calls.append((provider, url, kw.get("headers") or {}))
        allow = kw.get("allow_url")
        if allow is not None and not allow(url):
            from backend.security import OutboundPolicyError
            raise OutboundPolicyError("refused")
        host = url.split("/")[2]
        body = self.routes.get(host)
        if isinstance(body, BaseException):
            raise body
        if body is None:
            raise _http(404)
        yield _Resp(body if isinstance(body, bytes) else json.dumps(body).encode())

    def _resolve(self, mbid=MBID):
        with mock.patch.object(aws.provider_boundary, "opened_public", side_effect=self._fake_opened_public):
            return aws._fetch_verified_artist_photo(mbid)

    def _hosts(self):
        return [url.split("/")[2] for _, url, _ in self.calls]

    # ── success per source ──
    def test_wikimedia_photo_with_licence_and_attribution(self):
        self._route()
        info = self._resolve()
        self.assertTrue(info["url"].startswith(f"/api/artist-image-cache/{MBID}?v="))
        self.assertEqual(info["source"], "wikimedia")
        self.assertEqual(info["license"], "CC BY-SA 4.0")
        self.assertEqual(info["attribution"], "Jane & Co")
        self.assertEqual(info["source_url"], "https://commons.wikimedia.org/wiki/File:Photo.jpg")
        self.assertNotIn("api.discogs.com", self._hosts())
        self.assertEqual(self.calls[0][1], MB_URL)
        self.assertIn("BeetsWebControl", self.calls[0][2]["User-Agent"])

    def test_discogs_linked_id_when_wikidata_has_no_image(self):
        self._route(claims={"claims": {}})
        info = self._resolve()
        self.assertEqual(info["source"], "discogs")
        self.assertEqual(info["source_url"], "https://www.discogs.com/artist/123")
        discogs = [c for c in self.calls if c[1].startswith("https://api.discogs.com/")]
        self.assertEqual(discogs[0][1], "https://api.discogs.com/artists/123")
        self.assertEqual(discogs[0][2]["Authorization"], "Discogs token=tok-test")
        self.assertEqual(self.calls[-1][1], DISCOGS_IMG)  # the primary image
        self.assertNotIn("tok-test", self.calls[-1][2].get("Authorization", ""))

    def test_no_discogs_without_token(self):
        self._route(mb=_mb(wikidata=False))
        with mock.patch.object(aws, "DISCOGS_TOKEN", ""):
            self.assertEqual(self._resolve(), {})
        self.assertNotIn("api.discogs.com", self._hosts())

    # ── bad data ──
    def test_non_free_licence_is_refused(self):
        for code, short in (("cc-by-nc-4.0", "CC BY-NC 4.0"), ("cc-by-nd-2.0", "CC BY-ND 2.0"),
                            ("", ""), ("gfdl", "GFDL"), ("fair use", "Fair use")):
            with self.subTest(code=code):
                self.calls.clear()
                self._route(mb=_mb(discogs=False), commons=_commons(code, short))
                for f in Path(self.tmp.name).glob("verified/*"):
                    f.unlink()
                self.assertEqual(self._resolve(), {})
                self.assertNotIn("upload.wikimedia.org", self._hosts())

    def test_free_licences_are_accepted(self):
        for code, short in (("pd", "Public domain"), ("cc0", "CC0"), ("cc-by-2.0", "CC BY 2.0"),
                            ("cc-by-sa-3.0-migrated", "CC BY-SA 3.0")):
            with self.subTest(code=code):
                self.assertEqual(aws._commons_free_license(
                    {"License": {"value": code}, "LicenseShortName": {"value": short}}), short)
        self.assertEqual(aws._commons_free_license(
            {"License": {"value": "pd"}, "LicenseShortName": {"value": "Public domain"},
             "NonFree": {"value": "true"}}), "")

    def test_no_links_or_ended_links_mean_no_photo(self):
        self._route(mb={"id": MBID, "relations": [
            {"type": "wikidata", "ended": True, "url": {"resource": f"https://www.wikidata.org/wiki/{QID}"}},
            {"type": "discogs", "url": {"resource": "https://www.discogs.com/artist/../../users/me"}}]})
        self.assertEqual(self._resolve(), {})
        self.assertEqual(self._hosts(), ["musicbrainz.org"])

    def test_off_host_commons_image_url_is_refused(self):
        bad = _commons()
        bad["query"]["pages"][0]["imageinfo"][0]["thumburl"] = "https://evil.example/x.jpg"
        self._route(mb=_mb(discogs=False), commons=bad)
        self.assertEqual(self._resolve(), {})
        self.assertNotIn("evil.example", self._hosts())

    def test_not_an_image_is_refused(self):
        self._route(mb=_mb(discogs=False), image=b"<html>not an image</html>")
        self.assertEqual(self._resolve(), {})

    def test_malformed_mbid_makes_no_request(self):
        self._route()
        for bad in ("", "10X", "../etc/passwd", MBID + "x", "0383dadf2a4e4d10a46ae9e041da8eb3"):
            self.assertEqual(self._resolve(bad), {})
        self.assertEqual(self.calls, [])

    def test_malformed_provider_json_is_a_transient_miss(self):
        self._route(mb=b"{not json")
        self.assertEqual(self._resolve(), {})
        meta = aws._artist_photo_meta(MBID)
        self.assertTrue(meta["miss"])
        self.assertTrue(meta["transient"])

    # ── provider down / rate limited / negative caching ──
    def test_provider_down_caches_a_short_miss(self):
        for exc in (urllib.error.URLError("down"), _http(503), TimeoutError()):
            with self.subTest(exc=exc):
                for f in (Path(self.tmp.name) / "verified").glob("*"):
                    f.unlink()
                self.calls.clear()
                self._route(mb=exc)
                self.assertEqual(self._resolve(), {})
                meta = aws._artist_photo_meta(MBID)
                self.assertTrue(meta["miss"] and meta["transient"])
                self.calls.clear()
                self.assertEqual(self._resolve(), {})
                self.assertEqual(self.calls, [])  # cached: no request storm
                meta["checked_at"] = time.time() - aws._ARTIST_PHOTO_RETRY_TTL - 1
                aws._artist_image_cache_write_meta(MBID, meta)
                self._resolve()
                self.assertTrue(self.calls)  # retried after the short TTL

    def test_rate_limit_pauses_every_lookup_and_caches_nothing(self):
        exc = urllib.error.HTTPError("https://x", 429, "slow down", {"Retry-After": "120"}, io.BytesIO(b""))
        self._route(mb=exc)
        self.assertEqual(self._resolve(), {})
        self.assertEqual(aws._artist_photo_meta(MBID), {})  # not a miss: retried after the pause
        self.assertGreater(aws._artist_photo_cooldown_left(), 100)
        self.calls.clear()
        self._route()
        self.assertEqual(self._resolve(), {})
        self.assertEqual(self._resolve("11111111-1111-1111-1111-111111111111"), {})
        self.assertEqual(self.calls, [])  # no request to any host during the pause
        aws._artist_photo_cooldown_until[0] = 0.0
        self.assertEqual(self._resolve()["source"], "wikimedia")

    def test_rate_limit_without_retry_after_and_absurd_values_are_bounded(self):
        for headers, low, high in (({}, 50, 61), ({"Retry-After": "999999"}, 800, 901)):
            with self.subTest(headers=headers):
                aws._artist_photo_cooldown_until[0] = 0.0
                self._route(mb=urllib.error.HTTPError("https://x", 429, "x", headers, io.BytesIO(b"")))
                self._resolve()
                self.assertTrue(low < aws._artist_photo_cooldown_left() < high)

    def test_rate_limit_on_wikimedia_stops_before_discogs(self):
        self._route(claims=_http(429))
        self.assertEqual(self._resolve(), {})
        self.assertNotIn("api.discogs.com", self._hosts())
        self.assertEqual(aws._artist_photo_meta(MBID), {})

    def test_definitive_miss_is_cached_for_a_week(self):
        self._route(mb=_mb(wikidata=False, discogs=False))
        self.assertEqual(self._resolve(), {})
        meta = aws._artist_photo_meta(MBID)
        self.assertTrue(meta["miss"])
        self.assertFalse(meta["transient"])
        meta["checked_at"] = time.time() - aws._ARTIST_PHOTO_RETRY_TTL - 1
        aws._artist_image_cache_write_meta(MBID, meta)
        self.calls.clear()
        self.assertEqual(self._resolve(), {})
        self.assertEqual(self.calls, [])

    def test_mb_404_is_a_definitive_miss(self):
        self._route(mb=_http(404))
        self.assertEqual(self._resolve(), {})
        self.assertFalse(aws._artist_photo_meta(MBID)["transient"])

    def test_wikimedia_down_falls_through_to_discogs(self):
        self._route(commons=_http(503))
        self.assertEqual(self._resolve()["source"], "discogs")

    def test_cached_photo_needs_no_request(self):
        self._route()
        self._resolve()
        self.calls.clear()
        self.assertEqual(self._resolve()["source"], "wikimedia")
        self.assertEqual(self.calls, [])

    # ── no name-only path ──
    def test_no_name_search_left(self):
        self.assertFalse(hasattr(aws, "_fetch_artist_image"))
        self.assertFalse(hasattr(aws, "_cache_artist_image"))
        src = Path(aws.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        names = {"_fetch_verified_artist_photo", "_mb_artist_photo_links", "_wikimedia_artist_photo",
                 "_discogs_artist_photo", "_artist_image_cache_download", "_artist_library_identity",
                 "_attach_artist_image_cache_urls"}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in names:
                text = ast.get_source_segment(src, node)
                self.assertNotIn("database/search", text, node.name)
                self.assertNotIn("query=", text, node.name)
        self._route()
        self._resolve()
        self.assertFalse(any("search" in url for _, url, _ in self.calls))


class ArtistPhotoRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch.object(aws, "ARTIST_IMAGE_CACHE_DIR", Path(self.tmp.name)),
                  mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"})):
            p.start()
            self.addCleanup(p.stop)
        routes_library._artist_identity_cache.clear()
        self.client = app_module.app.test_client()

    def _get(self, url):
        return self.client.get(url, headers={"Origin": "http://localhost", "X-Beets-CSRF": "1"})

    def test_contract_with_mbid(self):
        info = {"url": f"/api/artist-image-cache/{MBID}?v=1", "source": "wikimedia", "license": "CC0",
                "license_url": "", "attribution": "Jane", "source_url": "https://commons.wikimedia.org/wiki/File:x"}
        with mock.patch.object(routes_library, "_fetch_verified_artist_photo", return_value=info) as fetch, \
                mock.patch.object(routes_library, "_artist_library_identity") as ident:
            data = self._get(f"/api/artist-image-url?artist=10X&mbid={MBID.upper()}").get_json()
        fetch.assert_called_once_with(MBID)
        ident.assert_not_called()
        self.assertEqual(data, {"ok": True, "cached": True, "mb_artistid": MBID, **info})

    def test_cache_route_keeps_http_errors_and_404s_only_a_missing_file(self):
        photo = Path(self.tmp.name) / "p.jpg"
        photo.write_bytes(b"jpgbytes")
        with mock.patch.object(routes_library, "_verified_artist_photo_file", return_value=(str(photo), "image/jpeg")):
            ok = self._get(f"/api/artist-image-cache/{MBID}")
            ok.close()
            self.assertEqual(ok.status_code, 200)
            res = self.client.get(f"/api/artist-image-cache/{MBID}", headers={"Range": "bytes=999-"})
            res.close()
            self.assertEqual(res.status_code, 416)
        gone = str(Path(self.tmp.name) / "gone.jpg")
        with mock.patch.object(routes_library, "_verified_artist_photo_file", return_value=(gone, "image/jpeg")):
            self.assertEqual(self._get(f"/api/artist-image-cache/{MBID}").status_code, 404)

    def test_name_maps_to_library_mbid_then_local_fallback(self):
        with mock.patch.object(routes_library, "_fetch_verified_artist_photo", return_value={}) as fetch, \
                mock.patch.object(routes_library, "_artist_library_identity",
                                  return_value=(MBID, "/api/albums/7/art")) as ident:
            data = self._get("/api/artist-image-url?artist=10X").get_json()
            self._get("/api/artist-image-url?artist=10X")
        fetch.assert_called_with(MBID)
        self.assertEqual(ident.call_count, 1)  # identity scan memoised
        self.assertEqual((data["url"], data["source"], data["mb_artistid"]), ("/api/albums/7/art", "local", MBID))

    def test_name_without_library_mbid_gets_nothing(self):
        with mock.patch.object(routes_library, "_fetch_verified_artist_photo") as fetch, \
                mock.patch.object(routes_library, "_artist_library_identity", return_value=("", "")):
            data = self._get("/api/artist-image-url?artist=Unknown").get_json()
        fetch.assert_not_called()
        self.assertEqual((data["ok"], data["url"], data["source"]), (True, "", ""))

    def test_bad_requests(self):
        self.assertEqual(self._get("/api/artist-image-url").status_code, 400)
        self.assertEqual(self._get("/api/artist-image-url?mbid=../x").status_code, 400)

    def test_old_name_keyed_cache_is_never_served(self):
        root = Path(self.tmp.name)
        (root / "some-artist-0123456789ab.jpg").write_bytes(_jpeg())
        (root / "some-artist-0123456789ab.json").write_text(json.dumps(
            {"artist": "Some Artist", "image_file": "some-artist-0123456789ab.jpg"}), encoding="utf-8")
        self.assertEqual(self._get("/api/artist-image-cache/some-artist-0123456789ab").status_code, 404)
        self.assertTrue((root / "some-artist-0123456789ab.jpg").exists())  # left on disk, not deleted
        (root / "verified").mkdir()
        (root / "verified" / f"{MBID}.jpg").write_bytes(_jpeg())
        aws._artist_image_cache_write_meta(MBID, {"mbid": MBID, "image_file": f"{MBID}.jpg", "source": "wikimedia"})
        resp = self._get(f"/api/artist-image-cache/{MBID}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/jpeg")
        resp.close()
        aws._artist_image_cache_write_meta(MBID, {"mbid": MBID, "miss": True, "image_file": f"{MBID}.jpg"})
        self.assertEqual(self._get(f"/api/artist-image-cache/{MBID}").status_code, 404)

    def test_library_attach_uses_mbid_cache_only(self):
        root = Path(self.tmp.name)
        (root / "verified").mkdir()
        (root / "verified" / f"{MBID}.jpg").write_bytes(_jpeg())
        aws._artist_image_cache_write_meta(MBID, {"mbid": MBID, "image_file": f"{MBID}.jpg", "source": "wikimedia",
                                            "license": "CC0", "attribution": "Jane"})
        other = "11111111-1111-1111-1111-111111111111"
        artists = [
            {"name": "10X", "albums": [{"mb_albumartistid": MBID}, {"mb_albumartistid": MBID.upper()}]},
            {"name": "A & B", "albums": [{"mb_albumartistid": MBID, "mb_albumartistids": f"{MBID};{other}"}]},
            {"name": "Split", "albums": [{"mb_albumartistid": MBID}, {"mb_albumartistid": other}]},
            {"name": "Guest", "albums": [{"mb_albumartistid": other, "virtual_appearance": True}]},
            {"name": "Stamped", "path": f"/music/Stamped ({MBID})", "albums": []},
        ]
        aws._attach_artist_image_cache_urls(artists)
        self.assertEqual(artists[0]["mb_artistid"], MBID)
        self.assertEqual(artists[0]["image_source"], "wikimedia")
        self.assertEqual(artists[0]["image_license"], "CC0")
        self.assertTrue(artists[0]["image_url"].startswith(f"/api/artist-image-cache/{MBID}?v="))
        for entry in artists[1:4]:
            self.assertEqual((entry["mb_artistid"], entry["image_url"]), ("", ""), entry["name"])
        self.assertEqual(artists[4]["mb_artistid"], MBID)

    def test_identity_memo_is_bounded(self):
        routes_library._artist_identity_cache.clear()
        with mock.patch.object(routes_library, "_fetch_verified_artist_photo", return_value={}), \
                mock.patch.object(routes_library, "_artist_library_identity", return_value=("", "")):
            for i in range(50):
                self._get(f"/api/artist-image-url?artist=nobody-{i}")
        self.assertEqual(routes_library._artist_identity_cache, {})  # unmapped names are not kept
        old = time.time() - routes_library._ARTIST_IDENTITY_TTL - 1
        routes_library._artist_identity_cache[("stale", "")] = (old, (MBID, ""))
        with mock.patch.object(routes_library, "_fetch_verified_artist_photo", return_value={}), \
                mock.patch.object(routes_library, "_artist_library_identity", return_value=(MBID, "")), \
                mock.patch.object(routes_library, "_ARTIST_IDENTITY_MAX", 3):
            for i in range(10):
                self._get(f"/api/artist-image-url?artist=real-{i}")
            self.assertNotIn(("stale", ""), routes_library._artist_identity_cache)  # swept on insert
            self.assertLessEqual(len(routes_library._artist_identity_cache), 3)


class WikimediaUserAgentTests(unittest.TestCase):
    def _ua(self, contact):
        # Patched at the settings read so values os.environ cannot hold (NUL) are covered too.
        with mock.patch.object(aws.config_layers, "legacy_env_value",
                               lambda key, **kw: contact if key == "WIKIMEDIA_CONTACT" else ""):
            return aws._wikimedia_user_agent()

    def test_empty_sends_nothing_identifying(self):
        version = aws.build_info()["version"]
        self.assertEqual(self._ua(""), f"BeetsWebControl/{version}")

    def test_contact_is_added(self):
        version = aws.build_info()["version"]
        self.assertEqual(self._ua(" https://example.org/me "), f"BeetsWebControl/{version} (https://example.org/me)")

    def test_header_injection_and_bad_values_are_ignored(self):
        version = aws.build_info()["version"]
        for bad in ("x\r\nX-Evil: 1", "a\nb", "a\rb", "tab\there", "nul\x00", "close) (open", "é@example.org",
                    "x" * 201, "\x7f"):
            with self.subTest(bad=bad):
                self.assertEqual(self._ua(bad), f"BeetsWebControl/{version}")

    def test_one_user_agent_on_every_wikimedia_host_and_none_elsewhere(self):
        t = VerifiedArtistPhotoTests("test_cached_photo_needs_no_request")
        t.setUp()
        try:
            t._route(claims=_CLAIMS)
            with mock.patch.dict(os.environ, {"WIKIMEDIA_CONTACT": "ops@example.org"}):
                t._resolve()
            uas = {url.split("/")[2]: h.get("User-Agent", "") for _, url, h in t.calls}
            want = f"BeetsWebControl/{aws.build_info()['version']} (ops@example.org)"
            for host in ("www.wikidata.org", "commons.wikimedia.org", "upload.wikimedia.org"):
                self.assertEqual(uas[host], want, host)
            self.assertNotIn("ops@example.org", uas["musicbrainz.org"])
        finally:
            t.doCleanups()

    def test_contact_shortens_the_wikimedia_spacing_only(self):
        intervals = {"www.wikidata.org": 6.5, "musicbrainz.org": 1.1}
        with mock.patch.object(aws, "_ARTIST_PHOTO_INTERVALS", intervals), \
                mock.patch.object(aws, "_artist_photo_last", {"www.wikidata.org": 1e9, "musicbrainz.org": 1e9}), \
                mock.patch.object(aws.time, "monotonic", return_value=1e9), \
                mock.patch.object(aws.time, "sleep") as sleep, \
                mock.patch.dict(os.environ, {"WIKIMEDIA_CONTACT": "ops@example.org"}):
            aws._artist_photo_throttle("www.wikidata.org")
            aws._artist_photo_throttle("musicbrainz.org")
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [aws._WIKIMEDIA_CONTACT_INTERVAL, 1.1])


class HostAllowTests(unittest.TestCase):
    def test_host_in(self):
        ok = aws._host_in("upload.wikimedia.org")
        self.assertTrue(ok("https://upload.wikimedia.org/a.jpg"))
        self.assertTrue(ok("https://upload.wikimedia.org:443/a.jpg"))
        for bad in ("http://upload.wikimedia.org/a.jpg", "https://upload.wikimedia.org:8443/a.jpg",
                    "https://u:p@upload.wikimedia.org/a.jpg", "https://:p@upload.wikimedia.org/a.jpg",
                    "https://upload.wikimedia.org:abc/a.jpg", "https://evil.example/a.jpg",
                    "https://upload.wikimedia.org.evil.example/a.jpg", ""):
            with self.subTest(bad=bad):
                self.assertFalse(ok(bad))


class QA1015FollowupTests(unittest.TestCase):
    """QA FAIL on 8c91b86c: B1 name collisions, B2 DNS outage, N3/N4/N1."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch.object(aws, "ARTIST_IMAGE_CACHE_DIR", Path(self.tmp.name)),
                  mock.patch.object(aws, "_artist_photo_cooldown_until", [0.0]),
                  mock.patch.object(aws, "_ARTIST_PHOTO_INTERVALS", {})):
            p.start()
            self.addCleanup(p.stop)

    def _ident(self, albums, name, mbid=""):
        from tests.test_projected_reads import _Adapter
        from backend.beets_adapter import StockBeetsLibrary
        with mock.patch.object(aws, "lib", StockBeetsLibrary(_Adapter([], albums, True))):
            return aws._artist_library_identity(name, mbid)

    # B1
    def test_symbol_and_non_latin_names_never_borrow_an_identity(self):
        ye = "11111111-1111-1111-1111-111111111111"
        albums = [{"id": 1, "albumartist": "¥$", "artpath": "/m/ye.jpg", "mb_albumartistid": ye},
                  {"id": 2, "albumartist": "鈴木弘", "artpath": "/m/s.jpg"}]
        self.assertEqual(self._ident(albums, "鈴木弘"), ("", ""))
        for name in ("!!!", "...", "", "   "):
            self.assertEqual(self._ident(albums, name), ("", ""), name)
        self.assertEqual(self._ident(albums, "¥$"), (ye, "/api/albums/1/art"))

    def test_exact_name_still_maps_across_case_width_and_stamp(self):
        b = "22222222-2222-2222-2222-222222222222"
        albums = [{"id": 3, "albumartist": f"Björk ({b})", "artpath": "/m/b.jpg", "mb_albumartistid": b},
                  {"id": 4, "albumartist": "ＡＢＣ", "artpath": "", "mb_albumartistid": "33333333-3333-3333-3333-333333333333"}]
        self.assertEqual(self._ident(albums, "björk"), (b, "/api/albums/3/art"))
        self.assertEqual(self._ident(albums, "abc")[0], "33333333-3333-3333-3333-333333333333")
        self.assertEqual(self._ident(albums, "Bjork"), ("", ""))  # accents are not dropped

    def test_unicode_rtl_combining_and_compatibility_forms(self):
        ids = {k: f"{n}{n}{n}{n}{n}{n}{n}{n}-{n}{n}{n}{n}-{n}{n}{n}{n}-{n}{n}{n}{n}-{n * 12}"
               for k, n in (("ddt", "4"), ("kino", "5"), ("rtl", "6"), ("acc", "7"), ("lig", "8"))}
        albums = [{"id": 10, "albumartist": "ДДТ", "artpath": "", "mb_albumartistid": ids["ddt"]},
                  {"id": 11, "albumartist": "Кино", "artpath": "", "mb_albumartistid": ids["kino"]},
                  {"id": 12, "albumartist": "فيروز", "artpath": "", "mb_albumartistid": ids["rtl"]},
                  {"id": 13, "albumartist": "Beyonce\u0301", "artpath": "", "mb_albumartistid": ids["acc"]},
                  {"id": 14, "albumartist": "\ufb01lm", "artpath": "", "mb_albumartistid": ids["lig"]}]
        self.assertEqual(self._ident(albums, "ДДТ")[0], ids["ddt"])
        self.assertEqual(self._ident(albums, "Кино")[0], ids["kino"])
        self.assertEqual(self._ident(albums, "فيروز")[0], ids["rtl"])
        self.assertEqual(self._ident(albums, "Beyoncé")[0], ids["acc"])  # composed == combining
        self.assertEqual(self._ident(albums, "film")[0], ids["lig"])      # NFKC ligature
        self.assertEqual(self._ident(albums, "Beyonce"), ("", ""))       # accent is significant
        self.assertEqual(self._ident(albums, "ДДТ!"), ("", ""))

    def test_duplicate_names_give_no_photo_by_name_but_the_right_one_by_mbid(self):
        a, b = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
        albums = [{"id": 1, "albumartist": "Nirvana", "artpath": "/m/us.jpg", "mb_albumartistid": a},
                  {"id": 2, "albumartist": "Nirvana", "artpath": "/m/uk.jpg", "mb_albumartistid": b}]
        self.assertEqual(self._ident(albums, "Nirvana"), ("", ""))
        from tests.test_projected_reads import _Adapter
        from backend.beets_adapter import StockBeetsLibrary
        with mock.patch.object(aws, "lib", StockBeetsLibrary(_Adapter([], albums, True))):
            self.assertEqual(aws._artist_library_identity("Nirvana", b), (b, "/api/albums/2/art"))

    def test_mbid_wins_over_artist_in_the_route(self):
        routes_library._artist_identity_cache.clear()
        client = app_module.app.test_client()
        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}), \
                mock.patch.object(routes_library, "_fetch_verified_artist_photo", return_value={}) as fetch, \
                mock.patch.object(routes_library, "_artist_library_identity",
                                  return_value=(MBID, "/api/albums/9/art")) as ident:
            other = "22222222-2222-2222-2222-222222222222"
            data = client.get(f"/api/artist-image-url?artist=Nirvana&mbid={MBID}").get_json()
        fetch.assert_called_once_with(MBID)
        self.assertEqual(ident.call_args.args, ("Nirvana", MBID))  # the name never picks the MBID
        self.assertEqual(data["mb_artistid"], MBID)
        self.assertNotEqual(data["mb_artistid"], other)

    def test_special_purpose_mbid_in_the_route_never_uses_the_name(self):  # N-a
        from tests.test_projected_reads import _Adapter
        from backend.beets_adapter import StockBeetsLibrary
        routes_library._artist_identity_cache.clear()
        albums = [{"id": 1, "albumartist": "Nirvana", "artpath": "/m/n.jpg", "mb_albumartistid": MBID}]
        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}), \
                mock.patch.object(aws, "lib", StockBeetsLibrary(_Adapter([], albums, True))), \
                mock.patch.object(routes_library, "_fetch_verified_artist_photo", return_value={}) as fetch:
            data = app_module.app.test_client().get(
                "/api/artist-image-url?artist=Nirvana&mbid=89ad4ac3-39f7-470e-963a-56509c546377").get_json()
        fetch.assert_called_once()  # the real fetch refuses special-purpose IDs itself
        self.assertEqual((data["url"], data["source"], data["mb_artistid"]), ("", "", ""))

    def test_outages_are_transient_and_retried_after_expiry(self):
        import socket
        from backend.security import OutboundPolicyError
        dns = OutboundPolicyError("outbound host could not be resolved")
        dns.__cause__ = socket.gaierror(-3, "x")
        for exc in (dns, ConnectionRefusedError(), TimeoutError(), _http(503)):
            with self.subTest(exc=type(exc).__name__):
                for f in Path(self.tmp.name).glob("verified/*"):
                    f.unlink()
                with mock.patch.object(aws, "_mb_artist_photo_links", side_effect=exc) as links:
                    self.assertEqual(aws._fetch_verified_artist_photo(MBID), {})
                    meta = aws._artist_photo_meta(MBID)
                    self.assertTrue(meta["miss"] and meta["transient"])
                    aws._fetch_verified_artist_photo(MBID)
                    self.assertEqual(links.call_count, 1)  # cached for the hour
                    meta["checked_at"] = time.time() - aws._ARTIST_PHOTO_RETRY_TTL - 1
                    aws._artist_image_cache_write_meta(MBID, meta)
                    aws._fetch_verified_artist_photo(MBID)
                    self.assertEqual(links.call_count, 2)  # retried after expiry

    def test_special_or_malformed_mbid_never_falls_back_to_the_name(self):  # N-a
        a = "11111111-1111-1111-1111-111111111111"
        albums = [{"id": 1, "albumartist": "Nirvana", "artpath": "/m/n.jpg", "mb_albumartistid": a}]
        self.assertEqual(self._ident(albums, "Nirvana")[0], a)
        for bad in ("89ad4ac3-39f7-470e-963a-56509c546377", "89AD4AC3-39F7-470E-963A-56509C546377", "not-a-uuid"):
            self.assertEqual(self._ident(albums, "Nirvana", bad), ("", ""), bad)

    def test_folder_stamp_is_normalised(self):  # N-b
        up = MBID.upper()
        entry = {"name": "10X", "path": f"/music/10X ({up})", "albums": [{"mb_albumartistid": MBID}]}
        self.assertEqual(aws._artist_entry_mbid(entry), MBID)
        va = {"name": "Various Artists", "path": "/music/Various Artists (89AD4AC3-39F7-470E-963A-56509C546377)",
              "albums": []}
        self.assertEqual(aws._artist_entry_mbid(va), "")

    def test_only_dns_resolution_failure_is_transient_policy_wise(self):  # NB-2
        from backend.security import OutboundPolicyError
        other = OutboundPolicyError("refused")
        other.__cause__ = OSError("not dns")
        self.assertFalse(aws._artist_photo_transient(other))

    def test_mbid_values_accepts_list_string_and_stringified_list(self):
        b = "22222222-2222-2222-2222-222222222222"
        for value in ([MBID, b], (MBID, b), f"{MBID};{b}", f"{MBID}\x00{b}", f"['{MBID}', '{b}']", f"{MBID}, {b}"):
            self.assertEqual(aws._mbid_values(value), [MBID, b], repr(value))
        self.assertEqual(aws._album_single_artist_mbid({"mb_albumartistid": MBID, "mb_albumartistids": [MBID, b]}), "")
        self.assertEqual(aws._album_single_artist_mbid({"mb_albumartistid": MBID, "mb_albumartistids": [MBID]}), MBID)

    # B2
    def test_dns_failure_is_transient_but_policy_refusal_is_not(self):
        import socket
        from backend.security import OutboundPolicyError
        try:
            raise OutboundPolicyError("outbound host could not be resolved") from socket.gaierror(-3, "x")
        except OutboundPolicyError as exc:
            self.assertTrue(aws._artist_photo_transient(exc))
        self.assertFalse(aws._artist_photo_transient(OutboundPolicyError("non-public address")))

    # N3
    def test_special_purpose_artists_get_no_lookup(self):
        for special in ("89ad4ac3-39f7-470e-963a-56509c546377", "125ec42a-7229-4250-afc5-e057484327fe",
                        "eec63d3c-3b81-4ad4-b1e4-7c147d4d2b61", "f731ccc4-e22a-43af-a747-64213329e088",
                        "9be7f096-97ec-4615-8957-8d40b5dcbc41", "314e1c25-dde7-4e4d-b2f4-0a7b9f7c56dc"):
            with self.subTest(special=special), \
                    mock.patch.object(aws.provider_boundary, "opened_public") as opened:
                self.assertEqual(aws._fetch_verified_artist_photo(special.upper()), {})
                opened.assert_not_called()
                artists = [{"name": "Various Artists", "albums": [{"mb_albumartistid": special}]}]
                aws._attach_artist_image_cache_urls(artists)
                self.assertEqual(artists[0]["mb_artistid"], "")

    # N4
    def _commons_hit(self, short, page=True, **meta):
        data = _commons("cc-by-sa-4.0" if "BY" in short else "pd", short, **meta)
        info = data["query"]["pages"][0]["imageinfo"][0]
        info["extmetadata"].pop("Artist")
        if not page:
            info["descriptionurl"] = ""
        responses = [_CLAIMS, data]

        def fake(provider, url, host, headers=None):
            return responses.pop(0)
        with mock.patch.object(aws, "_artist_photo_json", side_effect=fake):
            return aws._wikimedia_artist_photo(QID)

    def test_attribution_licence_always_carries_a_credit(self):
        hit = self._commons_hit("CC BY-SA 4.0")
        self.assertTrue(hit["attribution"])
        self.assertEqual(hit["source_url"], "https://commons.wikimedia.org/wiki/File:Photo.jpg")
        self.assertEqual(self._commons_hit("CC BY-SA 4.0", page=False), {})  # nothing to credit
        self.assertEqual(self._commons_hit("Public domain")["attribution"], "")  # PD needs none

    # N1 (backend half): a cached credited photo always comes back with its credit.
    def test_route_returns_credit_for_a_cached_photo_by_name_and_by_mbid(self):
        root = Path(self.tmp.name)
        (root / "verified").mkdir()
        (root / "verified" / f"{MBID}.jpg").write_bytes(_jpeg())
        aws._artist_image_cache_write_meta(MBID, {
            "mbid": MBID, "image_file": f"{MBID}.jpg", "source": "wikimedia", "license": "CC BY-SA 4.0",
            "license_url": "https://creativecommons.org/licenses/by-sa/4.0", "attribution": "Jane",
            "source_url": "https://commons.wikimedia.org/wiki/File:Photo.jpg"})
        routes_library._artist_identity_cache.clear()
        client = app_module.app.test_client()
        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}), \
                mock.patch.object(routes_library, "_artist_library_identity", return_value=(MBID, "")):
            for url in (f"/api/artist-image-url?mbid={MBID}", "/api/artist-image-url?artist=10X"):
                data = client.get(url).get_json()
                self.assertEqual((data["source"], data["license"], data["attribution"], data["source_url"]),
                                 ("wikimedia", "CC BY-SA 4.0", "Jane",
                                  "https://commons.wikimedia.org/wiki/File:Photo.jpg"), url)


if __name__ == "__main__":
    unittest.main()
