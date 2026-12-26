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


class ArtistLocalArtUrlTests(unittest.TestCase):
    """GET /api/artist-image-url's album-cover fallback (Library artist cards)."""

    def test_urls_equal(self):
        albums = [
            {"id": 1, "albumartist": "Alpha", "artpath": "", "mb_albumid": "", "mb_releasegroupid": "",
             "genre": "x"},
            {"id": 2, "albumartist": "Alpha", "artpath": "", "mb_albumid": "", "mb_releasegroupid": "rg"},
            {"id": 3, "albumartist": "Beta", "artpath": "/m/Beta/cover.jpg"},
            {"id": 4, "albumartist": "", "artist": "Gamma", "artpath": ""},
            {"id": 5, "albumartist": "beta", "artpath": ""},
            {"id": 6, "albumartist": "Delta", "artpath": "", "mb_releasegroupid": "rg6"},
            {"id": 7, "albumartist": "Delta", "artpath": "/m/Delta/cover.jpg"},  # artpath wins
        ]

        def run(ad):
            with mock.patch.object(artwork_service, "lib", StockBeetsLibrary(ad)):
                return [artwork_service._artist_local_art_url(n) for n in ("Alpha", "Beta", "Gamma", "Delta", "Nobody")]
        (full, _), (projected, reads) = _both(run, [], albums)
        self.assertEqual(projected, full)
        self.assertEqual(reads, 0)
        self.assertEqual(projected, ["/api/albums/2/art", "/api/albums/3/art", "/api/albums/4/art", "/api/albums/7/art", ""])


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


if __name__ == "__main__":
    unittest.main()
