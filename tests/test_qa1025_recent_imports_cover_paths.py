"""QA #1025: the Recently Imported folder-cover fallback (``art_disk_path``)
only names a cover file that really sits under MUSIC_ROOT, never fails the
History read, and /api/disk-art still refuses anything outside the roots."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as APP
import routes_import as ri
import routes_library as rl


def _auth_off(test):
    env = mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"})
    env.start()
    test.addCleanup(env.stop)


class EntryFolderCoverPathTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        b = Path(td.name)
        self.music, self.music2, self.out = b / "music", b / "music2", b / "outside"
        for d in (self.music / "A" / "B", self.music2 / "X", self.out):
            d.mkdir(parents=True)
        (self.music2 / "X" / "cover.jpg").write_bytes(b"x")
        (self.out / "cover.jpg").write_bytes(b"x")
        (self.music / "A" / "B" / "folder.png").write_bytes(b"x")
        p = mock.patch.object(ri, "MUSIC_ROOT", self.music)
        p.start()
        self.addCleanup(p.stop)

    def c(self, aldir):
        return ri._entry_folder_cover({"aldir": aldir})

    def test_inside(self):
        self.assertTrue(self.c(str(self.music / "A" / "B")).endswith("folder.png"))

    def test_prefix_trick(self):
        self.assertEqual(self.c(str(self.music2 / "X")), "")

    def test_traversal(self):
        self.assertEqual(self.c(str(self.music / ".." / "outside")), "")

    def test_traversal_back_in(self):
        self.assertTrue(self.c(str(self.music / "A" / ".." / "A" / "B")))

    def test_relative(self):
        self.assertEqual(self.c("outside"), "")

    def test_unreadable_folder_gives_no_cover(self):
        with mock.patch.object(Path, "is_file", side_effect=PermissionError("denied")):
            self.assertEqual(self.c(str(self.music / "A" / "B")), "")

    def test_symlinked_folder_out(self):
        link = self.music / "lnk"
        try:
            os.symlink(self.out, link, target_is_directory=True)
        except OSError as e:
            self.skipTest(f"no symlink: {e}")
        self.assertEqual(self.c(str(link)), "")

    def test_symlinked_cover_out_is_skipped_and_disk_art_refuses(self):
        d = self.music / "S"
        d.mkdir()
        try:
            os.symlink(self.out / "cover.jpg", d / "cover.jpg")
        except OSError as e:
            self.skipTest(f"no symlink: {e}")
        self.assertEqual(self.c(str(d)), "")
        _auth_off(self)
        with mock.patch.object(rl, "_BROWSE_ALLOWED_ROOTS", [self.music]):
            client = APP.app.test_client()
            self.assertEqual(client.get("/api/disk-art", query_string={"path": str(d / "cover.jpg")}).status_code, 403)
            self.assertEqual(client.get("/api/disk-art", query_string={
                "path": str(self.music / "A" / "B" / "folder.png")}).status_code, 200)
            self.assertEqual(client.get("/api/disk-art", query_string={
                "path": str(self.music / ".." / "outside" / "cover.jpg")}).status_code, 403)

    def test_shared(self):
        f = ri._shared_art_album_id
        self.assertEqual(f([(5, "")]), 5)
        self.assertIsNone(f([(5, ""), (6, "")]))
        self.assertIsNone(f([(5, "/m/a.jpg"), (6, "")]))
        self.assertEqual(f([(9, "/m/x/../a.jpg"), (6, "/m/a.jpg")]), 6)
        self.assertIsNone(f([(9, "/m/a.jpg"), (6, "/m/b.jpg")]))


class RecentImportsUnreadableFolderTests(unittest.TestCase):
    def test_unreadable_folder_keeps_the_history_read_ok(self):
        _auth_off(self)
        ri._art_ids_cache = None
        self.addCleanup(setattr, ri, "_art_ids_cache", None)
        with tempfile.TemporaryDirectory() as root:
            f = Path(root) / "recent_imports.json"
            f.write_text('[{"album": "x", "mb_albumid": "a1", "aldir": "%s"}]' % Path(root, "Al").as_posix())
            rows = [{"id": 1, "mb_albumid": "a1", "artpath": "/x/1.jpg"},
                    {"id": 2, "mb_albumid": "a1", "artpath": "/x/2.jpg"}]
            with mock.patch.object(ri, "_RECENT_IMPORTS_FILE", f), mock.patch.object(ri, "MUSIC_ROOT", Path(root)), \
                    mock.patch.object(ri.beets_adapter, "get_fields", return_value=rows), \
                    mock.patch.object(Path, "is_file", side_effect=PermissionError("denied")):
                res = APP.app.test_client().get("/api/recent-imports")
        self.assertEqual(res.status_code, 200)
        e = res.get_json()["imports"][0]
        self.assertNotIn("art_album_id", e)
        self.assertNotIn("art_disk_path", e)


if __name__ == "__main__":
    unittest.main()
