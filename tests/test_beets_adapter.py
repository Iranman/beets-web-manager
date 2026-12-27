import os
import shutil
import tempfile
import unittest
import unittest.mock
from beets.library import Library, Item, Album
from beetsplug.web import app as beets_web_app
from beetsplug.webmanager import WebManagerPlugin
from beetsplug.webmanager.auth import set_api_key
from backend import beets_embedded
from backend.beets_adapter import (
    BeetsAdapter,
    BeetsAdapterError,
    BeetsAdapterAuthError,
    BeetsAdapterNotFoundError,
    BeetsAdapterConnectionError,
    BeetsAdapterTimeoutError,
    BeetsAdapterBadRequestError,
    StockBeetsLibrary,
    RemoteLibrary,
    RemoteItem,
    RemoteAlbum,
)


class BeetsAdapterTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.dbpath = os.path.join(self.td, "musiclibrary.blb")
        self.lib = Library(self.dbpath, directory=self.td)

        self.token = "b" * 64
        self.plugin = WebManagerPlugin()
        set_api_key(self.token)
        beets_web_app.config["lib"] = self.lib
        beets_web_app.config["INCLUDE_PATHS"] = True
        beets_web_app.config["TESTING"] = True

        self.album = Album(
            album="Discovery",
            albumartist="Daft Punk",
            year=2001,
            mb_albumid="a1111111-1111-1111-1111-111111111111",
            mb_releasegroupid="r1111111-1111-1111-1111-111111111111",
        )
        self.lib.add(self.album)
        self.item = Item(
            title="One More Time",
            artist="Daft Punk",
            album="Discovery",
            albumartist="Daft Punk",
            album_id=self.album.id,
            track=1,
            year=2001,
            format="MP3",
            mb_trackid="t1111111-1111-1111-1111-111111111111",
            path=os.path.join(self.td, "track1.mp3").encode("utf-8"),
        )
        self.lib.add(self.item)

        # Add a second album & item for query/filtering verification
        self.album2 = Album(
            album="Random Access Memories",
            albumartist="Daft Punk",
            year=2013,
            mb_albumid="a2222222-2222-2222-2222-222222222222",
            mb_releasegroupid="r2222222-2222-2222-2222-222222222222",
        )
        self.lib.add(self.album2)
        self.item2 = Item(
            title="Get Lucky",
            artist="Daft Punk",
            album="Random Access Memories",
            albumartist="Daft Punk",
            album_id=self.album2.id,
            track=8,
            year=2013,
            format="FLAC",
            mb_trackid="t2222222-2222-2222-2222-222222222222",
            path=os.path.join(self.td, "track2.flac").encode("utf-8"),
        )
        self.lib.add(self.item2)

        # Add a singleton track without an album
        self.singleton_item = Item(
            title="Musique",
            artist="Daft Punk",
            album="",
            albumartist="",
            album_id=None,
            track=1,
            year=1996,
            format="MP3",
            path=os.path.join(self.td, "singleton.mp3").encode("utf-8"),
        )
        self.lib.add(self.singleton_item)

        self.lib._connection().commit()

        self.client = beets_web_app.test_client()

        # BeetsAdapter wired to the test client (the engine's own dispatch is
        # covered by tests/test_beets_embedded.py).
        self.adapter = BeetsAdapter()

        # Patch adapter._request to delegate to Flask test client
        client_ref = self.client
        token = self.token

        def mock_request(method, path, params=None, json_data=None, headers=None, timeout=None):
            h = headers or {}
            if path.startswith("/webmanager") or "/webmanager/" in path:
                h.setdefault("Authorization", f"Bearer {token}")

            query_str = ""
            if params:
                import urllib.parse
                query_str = "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})

            full_path = f"{path}{query_str}"
            resp = client_ref.open(
                full_path,
                method=method,
                json=json_data,
                headers=h,
            )
            if resp.status_code == 401:
                raise BeetsAdapterAuthError("Auth failed", status_code=401, response_data=resp.get_json())
            if resp.status_code == 404:
                raise BeetsAdapterNotFoundError("Not found", status_code=404, response_data=resp.get_json())
            if resp.status_code >= 400:
                body = resp.get_json() or {}
                raise BeetsAdapterError(
                    f"Beets request failed on {path} (status {resp.status_code})",
                    status_code=resp.status_code,
                    response_data=body,
                    error_code=body.get("error_code") or "BEETS_UPSTREAM_ERROR",
                )
            return resp.get_json()

        self.adapter._request = mock_request
        self.stock_lib = StockBeetsLibrary(self.adapter)

    def tearDown(self):
        set_api_key(None)
        try:
            self.lib._connection().close()
        except Exception:
            pass
        shutil.rmtree(self.td, ignore_errors=True)

    def test_adapter_get_stats(self):
        stats = self.adapter.get_stats()
        self.assertEqual(stats["items"], 3)
        self.assertEqual(stats["albums"], 2)

    def test_adapter_get_artists(self):
        artists = self.adapter.get_artists()
        self.assertIn("Daft Punk", artists)

    def test_adapter_get_items_and_album(self):
        # Items
        items = self.adapter.get_items()
        self.assertEqual(len(items), 3)

        # Single item
        single_item = self.adapter.get_item(self.item.id)
        self.assertIsNotNone(single_item)
        self.assertEqual(single_item["title"], "One More Time")

        # Albums
        albums = self.adapter.get_albums()
        self.assertEqual(len(albums), 2)

        # Album with expand
        expanded_album = self.adapter.get_album(self.album.id, expand=True)
        self.assertIsNotNone(expanded_album)
        self.assertEqual(expanded_album["album"], "Discovery")
        self.assertIn("items", expanded_album)
        self.assertEqual(len(expanded_album["items"]), 1)

        # find_all_items_by_album_id helper
        album_items = self.adapter.find_all_items_by_album_id(self.album.id)
        self.assertEqual(len(album_items), 1)
        self.assertEqual(album_items[0]["title"], "One More Time")

    def test_adapter_field_values_and_helpers(self):
        formats = self.adapter.get_unique_field_values("item", "format")
        self.assertIn("MP3", formats)
        self.assertIn("FLAC", formats)

        # Distinct artists
        artists = self.adapter.list_distinct_albumartists()
        self.assertEqual(artists, ["Daft Punk"])

        # Artist counts -- contract-compatible with the legacy BeetsClient:
        # {artist: {"albums": N, "tracks": N}}, not a bare int.
        counts = self.adapter.get_artist_counts()
        self.assertEqual(counts.get("Daft Punk"), {"albums": 2, "tracks": 2})

        # Item paths
        paths = self.adapter.list_distinct_item_paths()
        self.assertEqual(len(paths), 3)

    def test_get_artist_counts_contract_compatibility(self):
        """A3: get_artist_counts() must return {artist: {"albums", "tracks"}},
        matching the legacy BeetsClient contract exactly -- not a bare int."""
        counts = self.adapter.get_artist_counts()
        self.assertIsInstance(counts, dict)
        daft_punk = counts["Daft Punk"]
        self.assertIsInstance(daft_punk, dict)
        self.assertEqual(daft_punk["albums"], 2)
        self.assertEqual(daft_punk["tracks"], 2)

    def test_list_item_paths_details_compatibility(self):
        """A3: list_item_paths(details=...) must support both legacy modes:
        details=False -> list of distinct path strings;
        details=True -> one {"id", "album_id", "path"} record per item."""
        plain_paths = self.adapter.list_item_paths()
        self.assertIsInstance(plain_paths, list)
        self.assertTrue(all(isinstance(p, str) for p in plain_paths))
        self.assertEqual(len(plain_paths), 3)

        plain_paths_explicit = self.adapter.list_item_paths(details=False)
        self.assertEqual(sorted(plain_paths_explicit), sorted(plain_paths))

        detailed = self.adapter.list_item_paths(details=True)
        self.assertEqual(len(detailed), 3)
        record = next(r for r in detailed if r["id"] == self.item.id)
        self.assertEqual(record["album_id"], self.album.id)
        self.assertTrue(record["path"].endswith("track1.mp3"))
        singleton_record = next(r for r in detailed if r["id"] == self.singleton_item.id)
        self.assertIsNone(singleton_record["album_id"])

        # Cleanup index
        cleanup_idx = self.adapter.get_album_cleanup_index()
        self.assertEqual(len(cleanup_idx), 3)
        item1_row = next(r for r in cleanup_idx if r.get("item_id") == self.item.id)
        self.assertEqual(item1_row.get("album_album"), "Discovery")

    # ARCH-031: fields-limited bulk reads (plugin 1.18.0).
    def test_fields_read_returns_only_requested_fields_with_absolute_paths(self):
        items = self.adapter.get_fields("item", ["path", "title", "album_id"])
        self.assertEqual(len(items), 3)
        row = next(r for r in items if r["id"] == self.item.id)
        self.assertEqual(set(row), {"id", "path", "title", "album_id"})  # no size, format, ...
        self.assertEqual(row["path"], os.path.join(self.td, "track1.mp3"))
        self.assertEqual(row["album_id"], self.album.id)
        albums = self.adapter.get_fields("album", ["album", "mb_releasegroupid", "artpath"])
        row = next(r for r in albums if r["id"] == self.album.id)
        self.assertEqual(row, {"id": self.album.id, "album": "Discovery", "artpath": "",
                               "mb_releasegroupid": "r1111111-1111-1111-1111-111111111111"})

    def test_fields_read_matches_stock_values(self):
        stock = {r["id"]: r for r in self.adapter.get_items()}
        for row in self.adapter.get_fields("item", ["path", "title", "track", "year", "mb_trackid", "album_id"]):
            for key, value in row.items():
                self.assertEqual(value, stock[row["id"]][key], key)

    def test_bulk_readers_use_fields_route(self):
        """ARCH-031: get_artist_counts and list_item_paths go through the
        fields-limited route (never the stock full /item//album/ read) and
        return the same contract as before."""
        real = self.adapter._request
        calls = []

        def record(method, path, **kw):
            calls.append(path)
            return real(method, path, **kw)

        self.adapter._request = record

        counts = self.adapter.get_artist_counts()
        self.assertEqual(counts["Daft Punk"], {"albums": 2, "tracks": 2})

        detailed = self.adapter.list_item_paths(details=True)
        self.assertEqual(len(detailed), 3)
        plain = self.adapter.list_item_paths()
        self.assertEqual(len(plain), 3)

        self.assertNotIn("/item/", calls)
        self.assertNotIn("/album/", calls)
        self.assertTrue(all(c.startswith("/webmanager/fields/") for c in calls), calls)

    def test_fields_read_omits_paths_when_include_paths_is_off(self):
        beets_web_app.config["INCLUDE_PATHS"] = False
        self.addCleanup(beets_web_app.config.__setitem__, "INCLUDE_PATHS", True)
        rows = self.adapter.get_fields("item", ["path", "title"])
        self.assertTrue(rows and all(set(r) == {"id", "title"} for r in rows))

    def test_fields_read_rejects_unlisted_field_and_entity(self):
        auth = {"Authorization": f"Bearer {self.token}"}
        for url in ("/webmanager/fields/item?fields=title,lyrics",
                    "/webmanager/fields/item?fields=__class__",
                    "/webmanager/fields/item?fields=",
                    "/webmanager/fields/artist?fields=id"):
            res = self.client.get(url, headers=auth)
            self.assertEqual(res.status_code, 400, url)
            self.assertIn(res.get_json()["error_code"], {"INVALID_FIELD", "INVALID_ENTITY"})
            self.assertNotIn("__class__", res.get_data(as_text=True))

    def test_fields_read_requires_auth(self):
        res = self.client.get("/webmanager/fields/item?fields=title")
        self.assertEqual(res.status_code, 401)
        res = self.client.get("/webmanager/fields/item?fields=title", headers={"Authorization": "Bearer " + "c" * 64})
        self.assertEqual(res.status_code, 401)

    def test_fields_capability_advertised(self):
        self.assertIn("library_fields", self.adapter.get_plugin_status()["capabilities"])

    def test_fields_read_falls_back_to_stock_read_on_older_plugin(self):
        real = self.adapter._request
        calls = []

        def old_plugin(method, path, **kw):
            calls.append(path)
            if path.startswith("/webmanager/fields/"):
                raise BeetsAdapterNotFoundError("Not found", status_code=404)
            return real(method, path, **kw)

        self.adapter._request = old_plugin
        items = self.adapter.get_fields("item", ["title"])
        self.assertEqual(len(items), 3)
        self.assertIn("format", items[0])  # the stock full row
        self.assertEqual(len(self.adapter.get_fields("album", ["album"])), 2)
        # The miss is remembered: the second read went straight to /album/.
        self.assertEqual(calls, ["/webmanager/fields/item", "/item/", "/album/"])

    def test_fields_read_raises_on_malformed_response(self):
        self.adapter._request = lambda *a, **kw: {"items": "nope"}
        with self.assertRaises(BeetsAdapterError):
            self.adapter.get_fields("item", ["title"])

    # C2: bounded page read (plugin 1.32.0) and the per-request getter map.
    _PAGE_FIELDS = ("path", "title", "track", "year", "album_id", "mb_trackid")

    def test_items_page_is_a_slice_of_the_whole_read_and_matches_stock(self):
        whole = self.adapter.get_fields("item", self._PAGE_FIELDS)
        stock = {r["id"]: r for r in self.adapter.get_items()}
        for off in range(0, 5):
            for lim in (1, 2, 50):
                page = self.adapter.get_items_page(offset=off, limit=lim, fields=self._PAGE_FIELDS)
                self.assertEqual(page["items"], whole[off:off + lim], (off, lim))
                self.assertEqual((page["total"], page["returned"]), (3, len(whole[off:off + lim])))
                for row in page["items"]:
                    for key, value in row.items():
                        self.assertEqual(value, stock[row["id"]][key], key)

    def test_items_page_reads_one_bounded_request(self):
        real = self.adapter._request
        calls = []
        self.adapter._request = lambda method, path, **kw: calls.append(kw.get("params")) or real(method, path, **kw)
        page = self.adapter.get_items_page(offset=0, limit=1, fields=("title",))
        self.assertEqual(page["returned"], 1)
        self.assertEqual(calls, [{"fields": "title", "offset": 0, "limit": 1}])

    def test_full_page_walk_reads_the_library_twice_not_once_per_page(self):
        """QA #996: a bounded read builds every row before its offset, so a
        walk over every page (the deploy snapshot does one) must slice one
        cached whole read after the first page, not re-read per page."""
        real = self.adapter._request
        calls = []
        self.adapter._request = lambda method, path, **kw: calls.append(kw.get("params")) or real(method, path, **kw)
        whole = self.adapter.get_fields("item", ("title",))
        calls.clear()
        walked, off = [], 0
        while True:
            page = self.adapter.get_items_page(offset=off, limit=1, fields=("title",))
            walked += page["items"]
            off += 1
            if off >= page["total"]:
                break
        self.assertEqual(walked, whole)
        self.assertEqual(calls, [{"fields": "title", "offset": 0, "limit": 1}, {"fields": "title"}])
        # A cached whole read also answers offset 0.
        self.assertEqual(self.adapter.get_items_page(offset=0, limit=2, fields=("title",))["items"], whole[:2])
        self.assertEqual(len(calls), 2)

    def test_fields_page_beyond_sys_maxsize_is_not_a_server_error(self):
        auth = {"Authorization": f"Bearer {self.token}"}
        for q in ("offset=9223372036854775807&limit=50", "offset=0&limit=9223372036854775807",
                  "offset=99999999999999999999999&limit=99999999999999999999999"):
            res = self.client.get(f"/webmanager/fields/item?fields=title&{q}", headers=auth)
            self.assertEqual(res.status_code, 200, q)
            self.assertEqual(res.get_json()["total"], 3)
        res = self.client.get("/webmanager/fields/item?fields=title&offset=9223372036854775807", headers=auth)
        self.assertEqual(res.get_json()["items"], [])

    def test_fields_read_takes_the_getter_map_once_per_request(self):
        """Beets rebuilds the plugin getter map on every field access unless
        the read hands each row the request's copy. Beets itself builds it a
        fixed number of times per request and once per row (Item.update reads
        mtime while the row is built), so the count must not grow with the
        number of fields read."""
        real = Item.__dict__["_getters"].__func__
        count = []

        def counting(cls):
            count.append(1)
            return real(cls)

        def rebuilds(read):
            count.clear()
            with unittest.mock.patch.object(Item, "_getters", classmethod(counting)):
                read()
            return len(count)

        one = rebuilds(lambda: self.adapter.get_fields("item", ("title",)))
        many = ("title", "track", "year", "album_id", "artist", "album", "mb_trackid", "disc")
        self.assertEqual(rebuilds(lambda: self.adapter.get_fields("item", many)), one)
        self.assertLessEqual(one, 3 + 5)  # rows + Beets' own per-request builds, not rows x fields
        self.assertEqual(rebuilds(lambda: self.adapter.get_items_page(offset=0, limit=3, fields=many)), one)

    def test_items_page_from_a_plugin_without_paging(self):
        """A 1.18-1.31 plugin ignores offset/limit and sends every row with no
        total: the adapter slices that answer, without a second read."""
        real = self.adapter._request
        calls = []

        def old_plugin(method, path, params=None, **kw):
            calls.append(path)
            params = {k: v for k, v in (params or {}).items() if k not in ("offset", "limit")}
            return real(method, path, params=params, **kw)

        self.adapter._request = old_plugin
        whole = self.adapter.get_fields("item", ("title",))
        page = self.adapter.get_items_page(offset=0, limit=2, fields=("title",))
        self.assertEqual((page["items"], page["total"]), (whole[0:2], 3))
        self.assertEqual(calls, ["/webmanager/fields/item"] * 2)

    def test_items_page_before_the_fields_route_uses_the_stock_read(self):
        real = self.adapter._request

        def old_plugin(method, path, **kw):
            if path.startswith("/webmanager/fields/"):
                raise BeetsAdapterNotFoundError("Not found", status_code=404)
            return real(method, path, **kw)

        self.adapter._request = old_plugin
        page = self.adapter.get_items_page(offset=0, limit=2, fields=("title",))
        self.assertEqual((page["returned"], page["total"]), (2, 3))
        self.assertIn("format", page["items"][0])  # the stock full row

    def test_fields_page_rejects_bad_offset_and_limit(self):
        auth = {"Authorization": f"Bearer {self.token}"}
        for q in ("offset=-1", "limit=0", "limit=x", "offset=1.5"):
            res = self.client.get(f"/webmanager/fields/item?fields=title&{q}", headers=auth)
            self.assertEqual(res.status_code, 400, q)
            self.assertEqual(res.get_json()["error_code"], "INVALID_REQUEST")

    def test_fields_read_sees_a_plugin_getter_added_after_an_earlier_read(self):
        """The getter map is taken per request, not memoised: a template field
        a plugin adds (or drops) later shows up in the next read, and Beets'
        own Item._getters is left as it was."""
        from beets import plugins
        from beets.plugins import BeetsPlugin

        before = Item.__dict__["_getters"]
        self.assertEqual({r["title"] for r in self.adapter.get_fields("item", ("title",))},
                         {"One More Time", "Get Lucky", "Musique"})
        late = BeetsPlugin("bwmlategetter")
        late.template_fields = {"title": lambda item: "computed"}
        late.album_template_fields = {}
        plugins._instances.append(late)
        try:
            rows = self.adapter.get_fields("item", ("title",))
            self.assertEqual({r["title"] for r in rows}, {"computed"})
            page = self.adapter.get_items_page(offset=0, limit=1, fields=("title",))
            self.assertEqual(page["items"][0]["title"], "computed")
        finally:
            plugins._instances.remove(late)
        self.assertEqual({r["title"] for r in self.adapter.get_fields("item", ("title",))},
                         {"One More Time", "Get Lucky", "Musique"})
        self.assertIs(Item.__dict__["_getters"], before)

    def test_strict_release_group_lookup_on_a_real_library(self):
        """#943 QA: Beets' field query is a case-insensitive substring match.
        Against a real library the strict lookup returns every album whose
        group equals the id (case and padding ignored), never returns an album
        with no group, and keeps id ints. An album whose group only contains
        the id is corrupt data that cannot be ruled out, so the lookup raises."""
        rg = "c3333333-3333-3333-3333-333333333333"
        made = {}
        for name, value in (("exact", rg), ("upper", rg.upper()), ("padded", f" {rg} "), ("blank", "")):
            album = Album(album=name, albumartist="QA", mb_releasegroupid=value)
            self.lib.add(album)
            made[name] = album.id
        self.lib._connection().commit()
        rows = self.adapter.find_albums_by_releasegroupid_strict(rg)
        self.assertEqual(sorted(r["id"] for r in rows), sorted(made[n] for n in ("exact", "upper", "padded")))
        self.assertTrue(all(isinstance(r["id"], int) and isinstance(r["mb_releasegroupid"], str) for r in rows))
        self.assertEqual(self.adapter.find_albums_by_releasegroupid_strict("d4444444-4444-4444-4444-444444444444"), [])
        self.lib.add(Album(album="suffixed", albumartist="QA", mb_releasegroupid=rg + "x"))
        self.lib._connection().commit()
        with self.assertRaises(BeetsAdapterError):
            self.adapter.find_albums_by_releasegroupid_strict(rg)

    def test_strict_release_group_lookup_rejects_rows_it_cannot_rule_out(self):
        rg = "c3333333-3333-3333-3333-333333333333"
        for row in ({}, {"id": 5}, {"mb_releasegroupid": rg}, {"id": -1, "mb_releasegroupid": rg},
                    {"id": 1.0, "mb_releasegroupid": rg}, {"id": False, "mb_releasegroupid": rg},
                    {"id": "x", "mb_releasegroupid": rg}, {"id": "²", "mb_releasegroupid": rg},
                    {"id": 5, "mb_releasegroupid": 7}, {"id": 5, "mb_releasegroupid": rg + "x"}):
            self.adapter._request = lambda *a, row=row, **kw: {"albums": [{"id": 9, "mb_releasegroupid": rg}, row]}
            with self.assertRaises(BeetsAdapterError, msg=row):
                self.adapter.find_albums_by_releasegroupid_strict(rg)
        self.adapter._request = lambda *a, **kw: {"results": [{"id": " 9 ", "mb_releasegroupid": rg}]}
        self.assertEqual(len(self.adapter.find_albums_by_releasegroupid_strict(rg.upper())), 1)

    def test_stock_lib_fields_only_for_whole_library_reads(self):
        rows = self.stock_lib.items([], fields=["title"])
        self.assertTrue(all(set(r.keys()) == {"id", "title"} for r in rows))
        albums = self.stock_lib.albums([], fields=["album"])
        self.assertTrue(all({k for k in a.keys() if k != "_adapter"} == {"id", "album"} for a in albums))
        # A query keeps the stock read (the fields route has no query support).
        rows = self.stock_lib.items("title:Lucky", fields=["title"])
        self.assertEqual([r.title for r in rows], ["Get Lucky"])
        self.assertIn("format", rows[0])

    def test_adapter_pagination(self):
        page0 = self.adapter.get_items_page(offset=0, limit=2)
        self.assertEqual(len(page0["items"]), 2)
        self.assertEqual(page0["total"], 3)
        self.assertEqual(page0["offset"], 0)
        self.assertEqual(page0["limit"], 2)

        page1 = self.adapter.get_items_page(offset=2, limit=2)
        self.assertEqual(len(page1["items"]), 1)
        self.assertEqual(page1["total"], 3)

    def test_stock_lib_facade_reads(self):
        # get_item
        remote_item = self.stock_lib.get_item(self.item.id)
        self.assertIsInstance(remote_item, RemoteItem)
        self.assertEqual(remote_item.title, "One More Time")
        self.assertEqual(remote_item["artist"], "Daft Punk")
        self.assertTrue(remote_item.path.endswith("track1.mp3"))

        # get_album and album.items()
        remote_album = self.stock_lib.get_album(self.album.id)
        self.assertIsInstance(remote_album, RemoteAlbum)
        self.assertEqual(remote_album.album, "Discovery")
        album_tracks = remote_album.items()
        self.assertEqual(len(album_tracks), 1)
        self.assertIsInstance(album_tracks[0], RemoteItem)
        self.assertEqual(album_tracks[0].title, "One More Time")

        # items() with bare and filtered queries
        all_items = self.stock_lib.items()
        self.assertEqual(len(all_items), 3)

        discovery_items = self.stock_lib.items(f"album_id:{self.album.id}")
        self.assertEqual(len(discovery_items), 1)
        self.assertEqual(discovery_items[0].title, "One More Time")

        # Query with mbid alias translation (mbid: -> mb_trackid:)
        mbid_items = self.stock_lib.items("mbid:t1111111-1111-1111-1111-111111111111")
        self.assertEqual(len(mbid_items), 1)
        self.assertEqual(mbid_items[0].title, "One More Time")

        # List query with AND semantics
        filtered = self.stock_lib.items(["artist:Daft Punk", "format:FLAC"])
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].title, "Get Lucky")

        # albums() query
        ram_albums = self.stock_lib.albums("album:Random Access Memories")
        self.assertEqual(len(ram_albums), 1)
        self.assertEqual(ram_albums[0].year, 2013)

        # albums() mbid alias translation (mbid: -> mb_albumid:)
        mbid_albums = self.stock_lib.albums("mbid:a2222222-2222-2222-2222-222222222222")
        self.assertEqual(len(mbid_albums), 1)
        self.assertEqual(mbid_albums[0].album, "Random Access Memories")

    def test_adapter_mutations(self):
        # Modify item
        res = self.adapter.modify(
            fields={"title": "Aerodynamic", "genre": "House"},
            item_ids=[self.item.id],
            write=False,
            move=False,
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["modified_items"], 1)

        # Verify
        refreshed = self.lib.get_item(self.item.id)
        self.assertEqual(refreshed.title, "Aerodynamic")

    def test_adapter_remove(self):
        singleton_id = self.singleton_item.id
        res = self.adapter.remove(item_ids=[singleton_id])
        self.assertTrue(res["success"])
        self.assertEqual(res["removed_items"], 1)
        self.assertFalse(res["delete_files"])
        self.assertIsNone(self.lib.get_item(singleton_id))

    def test_adapter_move(self):
        res = self.adapter.move(item_ids=[self.item2.id])
        self.assertTrue(res["success"])
        self.assertEqual(res["moved_items"], 1)

    def test_adapter_mbsync_reports_capability_unavailable(self):
        """The mbsync plugin isn't loaded in this test fixture -- the
        adapter must surface a stable CAPABILITY_UNAVAILABLE error, not a
        generic failure or a silent no-op."""
        with self.assertRaises(BeetsAdapterError) as ctx:
            self.adapter.mbsync(item_ids=[self.singleton_item.id])
        self.assertEqual(ctx.exception.error_code, "CAPABILITY_UNAVAILABLE")

    def test_adapter_auth_failure(self):
        set_api_key("c" * 64)  # the plugin now expects another key
        with self.assertRaises(BeetsAdapterAuthError):
            self.adapter.get_plugin_status()

    def test_adapter_not_found(self):
        self.assertIsNone(self.adapter.get_item(999999))
        self.assertIsNone(self.adapter.get_album(999999))

    def test_adapter_connection_failure_fails_closed(self):
        """When Beets could not start, the adapter fails closed, with no fallback."""
        broken_adapter = BeetsAdapter()
        broken_lib = StockBeetsLibrary(broken_adapter)
        down = beets_embedded.EmbeddedBeetsUnavailable(
            {"checks": [{"code": "library_open_failed", "ok": False, "severity": "error", "message": "down"}]})
        with unittest.mock.patch.object(beets_embedded, "engine", side_effect=down):
            with self.assertRaises(BeetsAdapterConnectionError):
                broken_adapter.get_stats()
            with self.assertRaises(BeetsAdapterConnectionError):
                broken_lib.get_item(1)
            with self.assertRaises(BeetsAdapterConnectionError):
                broken_lib.items()


class BeetsAdapterPaginationCacheTests(unittest.TestCase):
    """A5: get_items_page() genuinely has no real upstream pagination --
    verify it stays truthful (real slicing, real total) while avoiding a
    fresh full-library fetch on every single page request within its
    short TTL, using a realistically sized synthetic library."""

    def setUp(self):
        self.adapter = BeetsAdapter()
        self._synthetic_items = [
            {"id": i, "title": f"Track {i}", "album_id": (i % 50) + 1, "path": f"/music/track{i}.mp3"}
            for i in range(1, 2001)
        ]
        self.get_items_calls = 0

        def _fake_get_items(query=None):
            self.get_items_calls += 1
            return list(self._synthetic_items)

        self.adapter.get_items = _fake_get_items

    def test_pagination_is_real_slicing_over_full_synthetic_library(self):
        page = self.adapter.get_items_page(offset=500, limit=25)
        self.assertEqual(page["total"], 2000)
        self.assertEqual(len(page["items"]), 25)
        self.assertEqual(page["items"][0]["id"], 501)
        self.assertEqual(page["items"][-1]["id"], 525)

    def test_repeated_page_requests_within_ttl_do_not_refetch_full_library(self):
        for offset in range(0, 500, 25):
            self.adapter.get_items_page(offset=offset, limit=25)
        # 20 page requests across the same short window must cost exactly
        # one real full-library fetch, not 20 -- this is the whole point of
        # the bounded cache (a genuine latency/load mitigation, not fake
        # pagination: get_items() itself is still a full fetch each time
        # it's actually called).
        self.assertEqual(self.get_items_calls, 1)

    def test_cache_expires_and_refetches_after_ttl(self):
        self.adapter.get_items_page(offset=0, limit=10)
        self.assertEqual(self.get_items_calls, 1)
        # Force the cached entry to look stale without a real sleep.
        self.adapter._items_page_cache_ts -= (
            self.adapter._ITEMS_PAGE_CACHE_TTL_SECONDS + 1
        )
        self.adapter.get_items_page(offset=0, limit=10)
        self.assertEqual(self.get_items_calls, 2)

    def test_fields_page_uses_the_fields_read_and_its_own_cache_entry(self):
        # C2: stock /item/ serialises every field and stats every file; a
        # caller that names its fields gets the fields-limited read instead.
        # (Plugin 1.32.0 answers the page itself; this is a plugin without
        # the fields route, where get_fields() picks the read.)
        def no_route(*a, **kw):
            raise BeetsAdapterNotFoundError("Not found", status_code=404)

        self.adapter._request = no_route
        calls = []
        self.adapter.get_fields = lambda entity, fields: calls.append((entity, fields)) or [
            {"id": i} for i in range(1, 31)]
        page = self.adapter.get_items_page(offset=10, limit=5, fields=("id", "path"))
        self.assertEqual(calls, [("item", ("id", "path"))])
        self.assertEqual(self.get_items_calls, 0)
        self.assertEqual((page["total"], page["items"][0]["id"]), (30, 11))
        self.adapter.get_items_page(offset=0, limit=5, fields=("id", "path"))
        self.assertEqual(len(calls), 1)  # cached within the TTL
        # A different field set (or the stock read) is not served from it.
        self.assertEqual(self.adapter.get_items_page(offset=0, limit=5)["total"], 2000)
        self.assertEqual(self.get_items_calls, 1)


class BeetsAdapterErrorSanitizationTests(unittest.TestCase):
    """A4: BeetsAdapter exceptions must never leak raw upstream HTTP bodies,
    HTML, or stack traces into str(ex) -- only stable sanitized fields."""

    def _answer(self, status: int, body: bytes):
        """Patch the engine so every call answers ``status`` with ``body``."""
        from flask import Response
        engine = unittest.mock.Mock()
        engine.call.side_effect = lambda *a, **k: Response(body, status=status)
        return unittest.mock.patch.object(BeetsAdapter, "_engine", return_value=engine)

    def test_raw_html_body_never_in_exception_message(self):
        sensitive = (
            b"<html><body>Traceback (most recent call last):\n"
            b"  File \"/config/secret_internal_path.py\", line 42\n"
            b"KeyError: 'SUPER_SECRET_TOKEN_VALUE'</body></html>"
        )
        adapter = BeetsAdapter()
        with self._answer(500, sensitive):
            with self.assertRaises(BeetsAdapterError) as ctx:
                adapter.get_stats()

        message = str(ctx.exception)
        self.assertNotIn("SUPER_SECRET_TOKEN_VALUE", message)
        self.assertNotIn("secret_internal_path.py", message)
        self.assertNotIn("Traceback", message)
        self.assertNotIn("<html>", message)
        self.assertEqual(ctx.exception.error_code, "BEETS_UPSTREAM_ERROR")
        self.assertEqual(ctx.exception.status_code, 500)

    def test_bad_request_error_sanitized_with_stable_error_code(self):
        body = b'{"error": "Source path must be a strict child of an import root", "error_code": "PATH_NOT_ALLOWED"}'
        adapter = BeetsAdapter()
        with self._answer(400, body):
            with self.assertRaises(BeetsAdapterBadRequestError) as ctx:
                adapter._request("POST", "/webmanager/import", json_data={})

        # Our own plugin's structured error_code is carried forward as a
        # sanitized, stable field -- but the raw body text is not embedded
        # in the exception message itself.
        self.assertEqual(ctx.exception.error_code, "PATH_NOT_ALLOWED")
        self.assertNotIn("strict child", str(ctx.exception))

    def test_auth_error_sanitized(self):
        adapter = BeetsAdapter()
        with self._answer(401, b'{"error": "nope"}'):
            with self.assertRaises(BeetsAdapterAuthError) as ctx:
                adapter.get_plugin_status()
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIn("nope", str(ctx.exception))

    def test_connection_error_message_excludes_raw_os_error_text(self):
        adapter = BeetsAdapter()
        engine = unittest.mock.Mock()
        engine.call.side_effect = OSError("some very specific internal socket detail xyz123")
        with unittest.mock.patch.object(BeetsAdapter, "_engine", return_value=engine):
            with self.assertRaises(BeetsAdapterError) as ctx:
                adapter.get_stats()
        self.assertNotIn("xyz123", str(ctx.exception))

    def test_to_public_dict_has_stable_sanitized_fields(self):
        body = b'{"error": "boom"}'
        adapter = BeetsAdapter()
        with self._answer(404, body):
            with self.assertRaises(BeetsAdapterNotFoundError) as ctx:
                adapter.get_stats()
        public = ctx.exception.to_public_dict()
        self.assertEqual(set(public.keys()), {"error", "error_code", "status_code"})
        self.assertEqual(public["status_code"], 404)
        self.assertNotIn("boom", public["error"])


if __name__ == "__main__":
    unittest.main()
