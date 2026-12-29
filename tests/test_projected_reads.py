"""Projected library reads on common screens return exactly what the full
reads returned (perf/projected-reads, after #915).

Each test runs the real code twice over the same fake library: once through a
projected ``get_fields`` read (only the requested fields, as the webmanager
plugin's ``/webmanager/fields`` route answers) and once with full rows (what
the stock ``/item/`` and ``/album/`` reads, and the old-plugin fallback,
return). The outputs must be equal, and the projected run must never make an
unqualified full item read.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.artwork_service as artwork_service
import backend.library_service as library_service
from backend.beets_adapter import BeetsAdapter, StockBeetsLibrary


class _Adapter:
    """A fake BeetsAdapter. ``projected`` False makes get_fields return full
    rows (the old-plugin fallback, i.e. the previous behaviour)."""

    def __init__(self, items, albums, projected=True):
        self.items, self.albums, self.projected = items, albums, projected
        self.full_item_reads = 0

    def get_fields(self, entity, fields):
        rows = self.items if entity == "item" else self.albums
        if not self.projected:
            if entity == "item":
                self.full_item_reads += 1
            return [dict(r) for r in rows]
        return [{k: r.get(k) for k in ("id", *fields) if k in r or k == "id"} for r in rows]

    def get_items(self, query=None):
        if query is None:
            self.full_item_reads += 1
            return [dict(r) for r in self.items]
        field, _, value = str(query).partition(":")
        return [dict(r) for r in self.items if str(r.get(field)) == value]

    def get_item(self, item_id):
        return next((dict(r) for r in self.items if r["id"] == int(item_id)), None)

    def get_albums(self, query=None):
        if query is None:
            self.full_item_reads += 1  # an unqualified full album read counts too
        return [dict(a) for a in self.albums]

    def get_album(self, album_id, expand=True):
        return next((dict(a) for a in self.albums if a["id"] == int(album_id)), None)


def _both(run, items, albums):
    out = []
    for projected in (False, True):
        ad = _Adapter(items, albums, projected)
        out.append((run(ad), ad.full_item_reads))
    return out


class AlbumTracksWithDiskFilesTests(unittest.TestCase):
    """GET /api/albums/<id>/tracks (Library album details)."""

    def test_rows_equal_and_no_full_item_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album_dir = root / "Art" / "Alb"
            album_dir.mkdir(parents=True)
            for name in ("01 Own.flac", "02 Other.flac", "03 Untracked.flac"):
                (album_dir / name).write_bytes(b"x")
            items = [
                {"id": 1, "album_id": 5, "path": str(album_dir / "01 Own.flac"), "title": "Own", "track": 1,
                 "disc": 1, "tracktotal": 3, "mb_trackid": "r1", "length": 61.0, "artist": "Art",
                 "comments": "unrelated"},
                # Imported under another album: its row must keep every field.
                {"id": 2, "album_id": 9, "path": str(album_dir / "02 Other.flac"), "title": "Other", "track": 2,
                 "disc": 1, "tracktotal": 3, "mb_trackid": "r2", "length": 62.0, "artist": "Art"},
                {"id": 3, "album_id": 9, "path": str(root / "Elsewhere" / "x.flac"), "title": "X"},
            ]
            albums = [{"id": 5, "album": "Alb", "albumartist": "Art"}, {"id": 9, "album": "B"}]

            def run(ad):
                lib = StockBeetsLibrary(ad)
                with mock.patch.object(library_service, "lib", lib), \
                        mock.patch.object(library_service, "MUSIC_ROOT", root), \
                        mock.patch.object(artwork_service, "MUSIC_ROOT", root):
                    return library_service.album_tracks_with_disk_files(lib.get_album(5), 5)
            (full, _), (projected, reads) = _both(run, items, albums)
        self.assertEqual(projected, full)
        self.assertEqual(reads, 0)
        by_status = {r.get("status"): r for r in projected}
        self.assertEqual(by_status["other_album"]["title"], "Other")
        self.assertEqual(by_status["other_album"]["mb_trackid"], "r2")
        self.assertEqual(len(projected), 3)

    def test_library_paths_through_dotdot_and_symlink_still_match(self):
        """Library paths are resolved per folder; a ".." path and a symlinked
        file must still be recognised as the folder's files."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            album_dir = root / "Art" / "Alb"
            album_dir.mkdir(parents=True)
            for name in ("01 Own.flac", "03 Linked.flac", "04 Dotted.flac"):
                (album_dir / name).write_bytes(b"x")
            links = root / "Links"
            links.mkdir()
            items = [
                {"id": 1, "album_id": 5, "path": str(album_dir / "01 Own.flac"), "title": "Own", "track": 1},
                {"id": 4, "album_id": 9, "path": str(album_dir / ".." / "Alb" / "04 Dotted.flac"), "title": "Dotted"},
            ]
            expected = {"Own": "imported", "Dotted": "other_album", "03 Linked": "disk_only"}
            try:
                os.symlink(album_dir / "03 Linked.flac", links / "link.flac")
                items.append({"id": 3, "album_id": 9, "path": str(links / "link.flac"), "title": "Linked"})
                expected = {"Own": "imported", "Dotted": "other_album", "Linked": "other_album"}
            except (OSError, NotImplementedError):
                pass
            ad = _Adapter(items, [{"id": 5, "album": "Alb"}, {"id": 9}])
            lib = StockBeetsLibrary(ad)
            with mock.patch.object(library_service, "lib", lib), \
                    mock.patch.object(library_service, "MUSIC_ROOT", root), \
                    mock.patch.object(artwork_service, "MUSIC_ROOT", root):
                rows = library_service.album_tracks_with_disk_files(lib.get_album(5), 5)
        got = {r["title"]: r.get("status") or ("disk_only" if r.get("disk_only") else "") for r in rows}
        self.assertEqual(got, expected)


    def test_folder_with_only_its_own_tracks_reads_no_library_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album_dir = root / "Art" / "Alb"
            album_dir.mkdir(parents=True)
            (album_dir / "01 Own.flac").write_bytes(b"x")
            items = [{"id": 1, "album_id": 5, "path": str(album_dir / "01 Own.flac"), "title": "Own", "track": 1},
                     {"id": 2, "album_id": 9, "path": str(root / "B" / "x.flac"), "title": "X"}]
            ad = _Adapter(items, [{"id": 5, "album": "Alb"}, {"id": 9}])
            calls = []
            real = ad.get_fields
            ad.get_fields = lambda entity, fields: calls.append(entity) or real(entity, fields)
            lib = StockBeetsLibrary(ad)
            with mock.patch.object(library_service, "lib", lib), \
                    mock.patch.object(library_service, "MUSIC_ROOT", root), \
                    mock.patch.object(artwork_service, "MUSIC_ROOT", root):
                rows = library_service.album_tracks_with_disk_files(lib.get_album(5), 5)
        self.assertEqual([r["title"] for r in rows], ["Own"])
        self.assertEqual(calls, [])
        self.assertEqual(ad.full_item_reads, 0)


class ArtistLibraryIdentityTests(unittest.TestCase):
    """GET /api/artist-image-url: Library name -> Beets-stamped Artist MBID, and
    the artist's own album cover (matched by MBID, never by name)."""

    def test_identity_equal_and_mbid_only(self):
        a, b, c = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222", "33333333-3333-3333-3333-333333333333"
        albums = [
            {"id": 1, "albumartist": "Alpha", "artpath": "", "mb_albumartistid": a, "genre": "x"},
            {"id": 2, "albumartist": "Alpha", "artpath": "/m/Alpha/cover.jpg", "mb_albumartistid": a},
            {"id": 3, "albumartist": "Beta", "artpath": "/m/Beta/cover.jpg", "mb_albumartistid": b},
            {"id": 4, "albumartist": "Beta", "artpath": "", "mb_albumartistid": c},  # two MBIDs: ambiguous
            {"id": 5, "albumartist": "Gamma", "artpath": "/m/G/cover.jpg"},  # no MBID: nothing
            # Collaboration: first MBID is Alpha's, but it is not an Alpha-only album.
            {"id": 6, "albumartist": "Delta", "artpath": "/m/D/cover.jpg", "mb_albumartistid": a,
             "mb_albumartistids": f"{a};{c}"},
        ]

        def run(ad):
            with mock.patch.object(artwork_service, "lib", StockBeetsLibrary(ad)):
                return [artwork_service._artist_library_identity(n) for n in ("Alpha", "Beta", "Gamma", "Delta")] + \
                       [artwork_service._artist_library_identity("whatever", b)]
        (full, _), (projected, reads) = _both(run, [], albums)
        self.assertEqual(projected, full)
        self.assertEqual(reads, 0)
        self.assertEqual(projected, [(a, "/api/albums/2/art"), ("", ""), ("", ""), ("", ""), (b, "/api/albums/3/art")])


class ListDistinctItemPathsTests(unittest.TestCase):
    """POST /api/import/preflight (Import › Intake, every folder checked)."""

    def _adapter(self, fake):
        ad = BeetsAdapter.__new__(BeetsAdapter)
        ad.get_fields, ad.get_items = fake.get_fields, fake.get_items
        return ad

    def test_paths_equal_and_no_full_item_read(self):
        items = [{"id": 1, "path": "/m/a.flac", "title": "a"}, {"id": 2, "path": b"/m/b\xc3\xa9.flac"},
                 {"id": 3, "path": ""}]
        (full, _), (projected, reads) = _both(lambda f: self._adapter(f).list_distinct_item_paths(), items, [])
        self.assertEqual(projected, full)
        self.assertEqual(projected, ["/m/a.flac", "/m/b\u00e9.flac"])
        self.assertEqual(reads, 0)

    def test_paths_withheld_still_raises(self):
        from backend.beets_adapter import BeetsAdapterPathsUnavailableError
        fake = _Adapter([{"id": 1}, {"id": 2}], [])
        with self.assertRaises(BeetsAdapterPathsUnavailableError):
            self._adapter(fake).list_distinct_item_paths()


class SubmissionFolderItemsTests(unittest.TestCase):
    """GET /api/submissions/target?path= (Submissions, a folder of singletons)."""

    def test_items_equal_and_no_full_item_read(self):
        import routes_submissions
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Loose"
            folder.mkdir()
            items = [
                {"id": 1, "path": str(folder / "a.flac"), "title": "A", "track": 1, "mb_trackid": "r1"},
                {"id": 2, "path": str(folder / "b.flac"), "title": "B", "track": 2, "length": 3.0},
                {"id": 3, "path": str(folder / "sub" / "c.flac"), "title": "C"},
                {"id": 4, "path": str(Path(tmp) / "d.flac"), "title": "D"},
            ]

            def run(ad):
                with mock.patch.object(routes_submissions, "lib", StockBeetsLibrary(ad)):
                    found = routes_submissions._find_beets_items_for_folder(folder.resolve())
                return [dict(i) for i in found]
            (full, _), (projected, reads) = _both(run, items, [])
        self.assertEqual(projected, full)
        self.assertEqual([r["title"] for r in projected], ["A", "B"])
        self.assertEqual(reads, 0)



def _mbid_library(root):
    """Two albums under the music root (gaps of every kind), one outside it,
    and a singleton. Items are listed in an order that is not grouped by album."""
    a, b = root / "A" / "One", root / "B" / "Two"
    items = [
        {"id": 1, "album_id": 10, "path": str(a / "01.flac"), "title": "A1", "track": 1, "disc": 1,
         "mb_albumid": "rel-a", "mb_trackid": "r1", "comments": "x", "bitrate": 900},
        {"id": 5, "album_id": 20, "path": str(b / "01.flac"), "title": "B1", "track": 1, "disc": 2,
         "mb_albumid": "rel-x", "mb_trackid": ""},
        {"id": 2, "album_id": 10, "path": str(a / "02 $albumartist.flac"), "title": "A2", "track": 2, "disc": 1,
         "mb_albumid": "", "mb_trackid": ""},
        {"id": 6, "album_id": 20, "path": str(b / "02.flac"), "title": "B2", "track": 2, "disc": 2,
         "mb_albumid": "rel-x", "mb_trackid": "r6"},
        {"id": 7, "album_id": 30, "path": "/elsewhere/C/01.flac", "title": "C1", "mb_albumid": "", "mb_trackid": ""},
        {"id": 8, "album_id": None, "path": str(root / "single.flac"), "title": "S", "mb_trackid": ""},
    ]
    albums = [
        {"id": 10, "album": "One", "albumartist": "A", "year": 2001, "mb_albumid": "rel-a", "artpath": ""},
        {"id": 20, "album": "Two", "albumartist": "B", "year": 2002, "mb_albumid": "", "genre": "y"},
        {"id": 30, "album": "Three", "albumartist": "C", "year": 0, "mb_albumid": ""},
    ]
    return items, albums


def _run_mbid_status(lib, root):
    # _is_music_root_path reads pending_review_store.MUSIC_ROOT: patching only
    # library_service's copy leaves every POSIX temp path outside the root.
    import backend.pending_review_store as prs
    with mock.patch.object(library_service, "lib", lib), \
            mock.patch.object(library_service, "MUSIC_ROOT", root), \
            mock.patch.object(prs, "MUSIC_ROOT", root):
        return library_service.library_mbid_status_payload()


class LibraryMbidStatusTests(unittest.TestCase):
    """GET /api/library/mbid-status (System > Config, Library Health)."""

    def run_status(self, ad, root):
        return _run_mbid_status(StockBeetsLibrary(ad), root)

    def test_payload_equal_projected_and_full_and_no_per_album_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            items, albums = _mbid_library(root)
            calls = []

            def run(ad):
                orig = ad.get_items
                ad.get_items = lambda q=None: (calls.append(q), orig(q))[1]
                return self.run_status(ad, root)
            (full, _), (projected, reads) = _both(run, items, albums)
        self.assertEqual(projected, full)
        self.assertEqual(reads, 0)
        self.assertEqual(calls, [])  # no album_id:<n> query per album
        # Hand-checked: the expected counts and examples (old per-album output).
        self.assertEqual({k: projected[k] for k in (
            "total_albums", "missing_album_mb", "total_tracks", "missing_track_mb", "item_release_gap_rows",
            "albums_with_item_release_gaps", "track_recording_gap_rows", "albums_with_track_recording_gaps",
            "inferred_album_mbid_rows", "template_token_rows", "albums_with_template_tokens")},
            {"total_albums": 2, "missing_album_mb": 1, "total_tracks": 4, "missing_track_mb": 2,
             "item_release_gap_rows": 1, "albums_with_item_release_gaps": 1, "track_recording_gap_rows": 2,
             "albums_with_track_recording_gaps": 2, "inferred_album_mbid_rows": 1, "template_token_rows": 1,
             "albums_with_template_tokens": 1})
        self.assertEqual(projected["examples"], [{"album_id": 20, "artist": "B", "album": "Two", "tracks": 2, "year": 2002}])
        self.assertEqual([(e["item_id"], e["title"]) for e in projected["track_gap_examples"]], [(2, "A2"), (5, "B1")])
        self.assertEqual(projected["track_gap_examples"][1]["disc"], 2)
        self.assertEqual(projected["release_gap_examples"][0]["item_id"], 2)

    def test_older_plugin_falls_back_to_full_reads(self):
        """No /webmanager/fields route (plugin < 1.18.0): get_fields answers
        with the stock full reads and the payload is the same."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            items, albums = _mbid_library(root)
            ad = BeetsAdapter.__new__(BeetsAdapter)
            from backend.beets_adapter import BeetsAdapterNotFoundError
            ad._request = mock.Mock(side_effect=BeetsAdapterNotFoundError("no route"))
            ad.get_items = lambda query=None: [dict(i) for i in items]
            ad.get_albums = lambda query=None: [dict(a) for a in albums]
            ad._rows = lambda rows: rows
            fallback = self.run_status(ad, root)
            expected = self.run_status(_Adapter(items, albums, projected=True), root)
        self.assertEqual(fallback, expected)


class RealBeetsMbidStatusOrderTests(unittest.TestCase):
    """QA #931: against a real Beets library and the real plugin, each album's
    rows keep Beets' own album.items() order (the old per-album read), also
    with multi-disc, missing track numbers, case ties and Unicode artists, and
    a 1.18-1.29 plugin (INVALID_FIELD for the new fields) gives the same payload."""

    def setUp(self):
        import shutil
        import urllib.parse
        from beets.library import Album, Item, Library
        from beetsplug.web import app as web
        from beetsplug.webmanager import WebManagerPlugin
        from beetsplug.webmanager.auth import set_api_key

        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, True)
        self.root = Path(td) / "music"
        self.lib = Library(os.path.join(td, "lib.blb"), directory=str(self.root))
        self.addCleanup(lambda: self.lib._connection().close())
        album = Album(album="Cömp", albumartist="Various Artists", year=1999, mb_albumid="rel-c")
        self.lib.add(album)
        for artist, disc, track in [("Zed", 2, 1), ("abc", 1, 2), ("Abc", 1, 2), ("ábc", 1, 1),
                                    ("abc", 2, 0), ("", 1, 0), ("Ünï", 3, 5)]:
            path = self.root / "comp" / f"{artist or 'x'}-{disc}-{track}.flac"
            self.lib.add(Item(album_id=album.id, title=f"{artist}{disc}{track}", artist=artist, disc=disc,
                              track=track, mb_albumid="rel-c", mb_trackid="", path=str(path).encode()))
        self.lib._connection().commit()
        self.expected = [i.id for i in self.lib.get_album(album.id).items()]

        token = "c" * 64
        WebManagerPlugin()
        set_api_key(token)
        self.addCleanup(set_api_key, None)
        web.config.update(lib=self.lib, INCLUDE_PATHS=True, TESTING=True)
        client = web.test_client()

        def request(method, path, params=None, json_data=None, headers=None, timeout=None):
            q = "?" + urllib.parse.urlencode(params) if params else ""
            resp = client.open(path + q, method=method, json=json_data,
                               headers={**(headers or {}), "Authorization": f"Bearer {token}"})
            if resp.status_code >= 400:
                BeetsAdapter._raise_upstream(resp.status_code, path, resp.get_data())
            return resp.get_json()
        self.adapter = BeetsAdapter()
        self.adapter._request = request

    def test_album_item_order_matches_album_items(self):
        self.assertNotEqual(self.expected, sorted(self.expected))  # Beets' sort, not insertion order
        out = _run_mbid_status(StockBeetsLibrary(self.adapter), self.root)
        self.assertEqual([e["item_id"] for e in out["track_gap_examples"]], self.expected)
        self.assertEqual(out["total_tracks"], 7)

    def test_plugin_without_the_new_fields_gives_the_same_payload(self):
        from beetsplug.webmanager import read_ops
        new = _run_mbid_status(StockBeetsLibrary(self.adapter), self.root)
        old = {"item": read_ops.READ_FIELDS["item"] - {"mb_albumid", "mb_releasegroupid", "mb_albumartistid",
                                                       "mb_albumartistids", "format", "bitrate", "length"},
               "album": read_ops.READ_FIELDS["album"] - {"year"}}
        with mock.patch.dict(read_ops.READ_FIELDS, old):
            self.assertEqual(_run_mbid_status(StockBeetsLibrary(self.adapter), self.root), new)


class PreFieldPluginFallbackTests(unittest.TestCase):
    """A plugin from 1.18.0 to 1.29.x has the fields route but rejects a field
    added in 1.30.0 (INVALID_FIELD): the stock full read answers instead."""

    def adapter(self, error):
        ad = BeetsAdapter.__new__(BeetsAdapter)
        ad._request = mock.Mock(side_effect=error)
        ad.get_albums = mock.Mock(return_value=[{"id": 1, "year": 2001}])
        ad.get_items = mock.Mock(return_value=[])
        return ad

    def test_invalid_field_falls_back_to_the_stock_read(self):
        from backend.beets_adapter import BeetsAdapterBadRequestError
        ad = self.adapter(BeetsAdapterBadRequestError("x", error_code="INVALID_FIELD"))
        self.assertEqual(ad.get_fields("album", ("year",)), [{"id": 1, "year": 2001}])
        ad.get_albums.assert_called_once_with()

    def test_other_bad_request_still_raises(self):
        from backend.beets_adapter import BeetsAdapterBadRequestError
        ad = self.adapter(BeetsAdapterBadRequestError("x", error_code="INVALID_ENTITY"))
        with self.assertRaises(BeetsAdapterBadRequestError):
            ad.get_fields("album", ("year",))
        ad.get_albums.assert_not_called()


class PlaylistLibraryIndexTests(unittest.TestCase):
    """The playlist match index (Playlist suggestions, missing-track rows)."""

    def build(self, ad):
        import backend.playlist_service as ps
        from backend.library_cache import library_cache
        library_cache.invalidate()
        self.addCleanup(library_cache.invalidate)
        with mock.patch.object(ps, "lib", StockBeetsLibrary(ad)), \
                mock.patch.object(ps, "_playlist_library_signature", return_value=(1, 1)):
            return ps._playlist_library_index()

    def test_index_equal_projected_and_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Art - Song.flac").write_bytes(b"x")
            items = [
                {"id": 1, "path": str(root / "Art - Song.flac"), "title": "Song", "artist": "Art", "album": "Alb",
                 "albumartist": "Art", "year": 2001, "mb_albumid": "rel", "mb_releasegroupid": "rg",
                 "mb_albumartistid": "aid", "mb_albumartistids": ["aid"], "mb_trackid": "rec", "length": 201.4,
                 "bitrate": 900000, "format": "FLAC", "samplerate": 44100, "comments": "unused"},
                {"id": 2, "path": str(root / "Playlist Downloads" / "Other - Short.mp3"), "title": "Other - Short",
                 "artist": "", "album": "", "albumartist": "Various Artists", "year": 0, "length": 20.0,
                 "bitrate": 128000, "format": ""},
            ]
            (full, _), (projected, reads) = _both(self.build, items, [])
        self.assertEqual(projected, full)
        self.assertEqual(reads, 0)
        song = projected["by_path"][next(k for k in projected["by_path"] if k.endswith("art - song.flac"))]
        self.assertEqual((song["format"], song["bitrate"], song["length"], song["mb_releasegroupid"]),
                         ("FLAC", 900000, 201.4, "rg"))


class ReadFieldsAllowlistTests(unittest.TestCase):
    """Plugin 1.30.0 serves the fields the two reads above ask for."""

    def test_allowlist_covers_both_reads(self):
        from beetsplug.webmanager.read_ops import READ_FIELDS
        import backend.playlist_service as ps
        self.assertLessEqual(set(library_service._MBID_STATUS_ITEM_FIELDS), READ_FIELDS["item"])
        self.assertLessEqual(set(library_service._MBID_STATUS_ALBUM_FIELDS), READ_FIELDS["album"])
        self.assertLessEqual(set(ps._PLAYLIST_INDEX_ITEM_FIELDS), READ_FIELDS["item"])


if __name__ == "__main__":
    unittest.main()
