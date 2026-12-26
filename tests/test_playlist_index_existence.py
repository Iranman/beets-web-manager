"""Playlist library index: one listing per folder, same missing-file answer."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import backend.playlist_service as ps
import backend.plex_service as plex
from backend.library_cache import library_cache


def _item(i, path):
    return SimpleNamespace(
        id=i, path=str(path), title=f"Track {i}", artist="Artist", album="Album",
        albumartist="Artist", length=200.0, bitrate=900, format="FLAC", year="",
        mb_albumid="", mb_releasegroupid="", mb_albumartistid="",
        mb_albumartistids="", mb_trackid="")


class PlaylistIndexExistenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.music = Path(tmp.name).resolve() / "music"
        self.items = []
        for folder in ("A/One", "A/Two", "B/Three"):
            d = self.music / folder
            d.mkdir(parents=True)
            for n in range(4):
                p = d / f"{n:02d}.flac"
                if n != 2:  # track 02 of every folder is missing
                    p.write_bytes(b"")
                self.items.append(_item(len(self.items), p))
        # Case mismatch: the library says .FLAC, the disk says .flac.
        self.items.append(_item(len(self.items), self.music / "A/One/00.FLAC"))
        # A file in a folder that does not exist at all.
        self.items.append(_item(len(self.items), self.music / "Gone/Away/01.flac"))
        self.symlink_supported = True
        try:
            os.symlink(self.music / "nowhere.flac", self.music / "B/Three/dangling.flac")
            os.symlink(self.music / "A/One/00.flac", self.music / "B/Three/link.flac")
            self.items.append(_item(len(self.items), self.music / "B/Three/dangling.flac"))
            self.items.append(_item(len(self.items), self.music / "B/Three/link.flac"))
        except (OSError, NotImplementedError):
            self.symlink_supported = False
        for patcher in (
            mock.patch.object(plex, "MUSIC_ROOT", self.music),
            mock.patch.object(plex, "PLAYLIST_PATH_ROOT_ALIASES", []),
            mock.patch.object(ps, "lib", SimpleNamespace(items=lambda q=None, fields=None: list(self.items))),
            mock.patch.object(ps, "_playlist_library_signature", lambda: (len(self.items), 1)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        library_cache.playlist_index.clear()
        self.addCleanup(library_cache.playlist_index.clear)

    def _index_flags(self):
        index = ps._playlist_library_index()
        # match_all, not by_path: by_path casefolds keys, so a case-mismatch row would collapse.
        rows = {row["payload"]["id"]: row["payload"] for row in index["match_all"]}
        return {i: rows[i]["quality_flags"] for i in rows}

    def test_index_flags_match_per_item_exists(self):
        expected = {
            it.id: ps._playlist_quality_for_item(it, it.path)["quality_flags"]  # plain Path.exists
            for it in self.items
        }
        self.assertEqual(self._index_flags(), expected)
        missing = {i for i, flags in expected.items() if "missing_file" in flags}
        self.assertIn(2, missing)  # a genuinely missing file is still flagged
        self.assertIn(len(self.items) - (3 if self.symlink_supported else 1), missing)  # missing folder
        self.assertNotIn(0, missing)

    def test_one_listing_per_folder_and_exists_only_for_unlisted(self):
        real_scandir = os.scandir
        with mock.patch.object(ps.os, "scandir", side_effect=real_scandir) as scandir, \
                mock.patch.object(Path, "exists", autospec=True, side_effect=lambda p: os.path.exists(p)) as exists:
            self._index_flags()
        folders = {os.fspath(Path(it.path).parent) for it in self.items}
        self.assertEqual(scandir.call_count, len(folders))
        # Plain listed files never stat; only missing / case-mismatch / symlink rows do.
        self.assertLess(exists.call_count, len(self.items) // 2)

    def test_allowed_roots_resolve_once_not_per_item(self):
        # Release train v0.20.0: the roots cache is #933's _playlist_allowed_roots.
        plex._playlist_roots_cache[0] = None
        self.addCleanup(plex._playlist_roots_cache.__setitem__, 0, None)
        real_resolve = Path.resolve
        with mock.patch.object(Path, "resolve", autospec=True,
                               side_effect=lambda p, *a, **k: real_resolve(p, *a, **k)) as resolve:
            self._index_flags()
        root_calls = [c for c in resolve.call_args_list if c.args[0] == self.music]
        self.assertEqual(len(root_calls), 1)

    def test_unlistable_folder_falls_back_to_exists(self):
        blocked = os.fspath(self.music / "A" / "Two")
        real_scandir = os.scandir

        def scandir(path):
            if os.fspath(path) == blocked:
                raise PermissionError(13, "Permission denied", path)
            return real_scandir(path)

        expected = {
            it.id: ps._playlist_quality_for_item(it, it.path)["quality_flags"]
            for it in self.items
        }
        with mock.patch.object(ps.os, "scandir", side_effect=scandir):
            self.assertEqual(self._index_flags(), expected)
        blocked_ids = {it.id for it in self.items if os.fspath(Path(it.path).parent) == blocked}
        flags = self._index_flags()
        self.assertEqual({i for i in blocked_ids if "missing_file" in flags[i]},
                         {i for i in blocked_ids if not Path(self.items[i].path).exists()})

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs POSIX permissions as a non-root user")
    def test_readable_but_untraversable_folder_matches_per_item_exists(self):
        # chmod 644 on a folder: it can be listed, but its files cannot be stat'ed
        # (or played). Per-item Path.exists() raises -> path_check_failed; the
        # listing must not turn that into a clean "ok" row (QA #954).
        folder = self.music / "A" / "Two"
        os.chmod(folder, 0o644)
        self.addCleanup(os.chmod, folder, 0o755)
        expected = {
            it.id: ps._playlist_quality_for_item(it, it.path)["quality_flags"]
            for it in self.items
        }
        blocked = [it.id for it in self.items if Path(it.path).parent == folder]
        # <=3.13 exists() raises (path_check_failed); 3.14 returns False (missing_file).
        flagged = {"path_check_failed", "missing_file"}
        self.assertTrue(blocked and all(flagged & set(expected[i]) for i in blocked))
        self.assertEqual(self._index_flags(), expected)

    def test_symlinks_use_real_exists(self):
        if not self.symlink_supported:
            self.skipTest("symlinks not permitted on this platform")
        flags = self._index_flags()
        self.assertIn("missing_file", flags[len(self.items) - 2])  # dangling
        self.assertNotIn("missing_file", flags[len(self.items) - 1])  # valid link


if __name__ == "__main__":
    unittest.main()
