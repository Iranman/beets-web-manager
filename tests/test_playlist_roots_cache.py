"""The playlist path resolver resolves its allowed roots once, not once per
library item (perf/playlist-index-exists), and every item's resolved path and
quality status stays exactly what it was with per-call resolution."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.plex_service as plex_service
import backend.playlist_service as playlist_service


def _uncached():
    plex_service._playlist_roots_cache[0] = None


class _Item:
    def __init__(self, path, **kw):
        self.path, self.album, self.albumartist, self.length, self.bitrate, self.format = path, "Alb", "Art", 200.0, 0, ""
        self.__dict__.update(kw)


class PlaylistRootsCacheTests(unittest.TestCase):
    def setUp(self):
        _uncached()
        self.addCleanup(_uncached)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.music, self.dl, self.other = base / "music", base / "dl", base / "music2"
        for d in (self.music / "A", self.dl, self.other):
            d.mkdir(parents=True)
        (self.music / "A" / "ok.flac").write_bytes(b"x")
        (self.dl / "got.flac").write_bytes(b"x")
        (self.other / "out.flac").write_bytes(b"x")
        self.paths = [
            str(self.music / "A" / "ok.flac"),            # present
            str(self.music / "A" / "gone.flac"),          # missing
            str(self.dl / "got.flac"),                    # download root
            str(self.other / "out.flac"),                 # sibling root: refused
            "A/ok.flac",                                  # relative, under MUSIC_ROOT
            "../music2/out.flac",                         # relative traversal: refused
            "/etc/passwd",                                # unrelated absolute
            "",
        ]
        try:
            os.symlink(self.other / "out.flac", self.music / "A" / "link.flac")
            self.paths.append(str(self.music / "A" / "link.flac"))  # symlink escaping MUSIC_ROOT
        except (OSError, NotImplementedError):
            pass
        for p in (mock.patch.object(plex_service, "MUSIC_ROOT", self.music),
                  mock.patch.object(plex_service, "DOWNLOADS_ALLOWED_ROOTS", [self.dl]),
                  mock.patch.object(plex_service, "PLAYLIST_DOWNLOAD_ALLOWED_ROOTS", []),
                  mock.patch.object(plex_service, "PLAYLIST_PATH_ROOT_ALIASES", [])):
            p.start()
            self.addCleanup(p.stop)

    def statuses(self, cached):
        out = []
        for path in self.paths:
            if not cached:
                _uncached()
            resolved = plex_service._playlist_resolve_item_path(path)
            q = playlist_service._playlist_quality_for_item(_Item(path), path)
            out.append((path, str(resolved), q["quality"], q["quality_flags"]))
        return out

    def test_every_item_status_equals_per_call_resolution(self):
        per_call = self.statuses(cached=False)
        _uncached()
        self.assertEqual(self.statuses(cached=True), per_call)
        by_path = {p: (r, q) for p, r, q, _ in per_call}
        self.assertEqual(by_path[str(self.music / "A" / "ok.flac")][1], "ok")
        self.assertEqual(by_path[str(self.music / "A" / "gone.flac")][1], "bad")
        self.assertEqual(by_path[str(self.other / "out.flac")][0], str(plex_service._PLAYLIST_UNRESOLVED_PATH))
        self.assertEqual(by_path["../music2/out.flac"][0], str(plex_service._PLAYLIST_UNRESOLVED_PATH))

    def test_roots_resolved_once_for_many_items(self):
        real = Path.resolve
        calls = []

        def counting(self_path, *a, **kw):
            calls.append(str(self_path))
            return real(self_path, *a, **kw)
        with mock.patch.object(Path, "resolve", counting):
            for _ in range(50):
                plex_service._playlist_resolve_item_path(str(self.music / "A" / "ok.flac"))
        self.assertEqual(calls.count(str(self.music)), 1)
        self.assertEqual(calls.count(str(self.dl)), 1)

    def test_changed_root_setting_is_seen_immediately(self):
        path = str(self.dl / "got.flac")
        self.assertEqual(plex_service._playlist_resolve_item_path(path), Path(path))
        with mock.patch.object(plex_service, "DOWNLOADS_ALLOWED_ROOTS", []):
            self.assertEqual(plex_service._playlist_resolve_item_path(path), plex_service._PLAYLIST_UNRESOLVED_PATH)

    def test_every_root_setting_is_in_the_cache_key(self):
        # QA #933: each of the four root settings, changed alone, is seen at once.
        extra = Path(self.music).parent / "extra"
        extra.mkdir()
        (extra / "e.flac").write_bytes(b"x")
        e = str(extra / "e.flac")
        unresolved = plex_service._PLAYLIST_UNRESOLVED_PATH
        for name, value in (("PLAYLIST_DOWNLOAD_ALLOWED_ROOTS", [extra]),
                            ("PLAYLIST_PATH_ROOT_ALIASES", [str(extra)]),
                            ("MUSIC_ROOT", extra)):
            self.assertEqual(plex_service._playlist_resolve_item_path(e), unresolved, name)
            with mock.patch.object(plex_service, name, value):
                self.assertEqual(plex_service._playlist_resolve_item_path(e), Path(e), name)
            self.assertEqual(plex_service._playlist_resolve_item_path(e), unresolved, name)

    def test_cache_expires(self):
        path = str(self.dl / "got.flac")
        plex_service._playlist_resolve_item_path(path)
        key, at, roots = plex_service._playlist_roots_cache[0]
        # A stale entry (past the TTL) that no longer lists the download root
        # must be rebuilt, not trusted.
        plex_service._playlist_roots_cache[0] = (key, at - plex_service._PLAYLIST_ROOTS_TTL_SECONDS - 1, roots[:1])
        self.assertEqual(plex_service._playlist_resolve_item_path(path), Path(path))
        plex_service._playlist_roots_cache[0] = (key, plex_service.time.monotonic(), roots[:1])
        self.assertEqual(plex_service._playlist_resolve_item_path(path), plex_service._PLAYLIST_UNRESOLVED_PATH)


if __name__ == "__main__":
    unittest.main()
