"""A folder named like the album can already hold another source's file (a
seeding torrent, an earlier download). The locator must hand validation the
file this candidate queued, never the stale one, and never touch the stale one.

Production 2026-12-30 (Al Green "Al Green Gets Next to You", track 1): every
peer's download was rejected because validation examined a pre-existing
"01 I Can't Get Next to You.m4a" picked from the album-named folder by track
number and title.
"""

import itertools
import os
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests._module_time import module_time

import backend.app_runtime as rt
import backend.slskd_service as slskd
from backend.slskd import QueuedRemote

ARTIST, ALBUM = "Al Green", "Al Green Gets Next to You"
WANTED = [{"disc": 1, "track": 1, "title": "I Can't Get Next to You"}]
NEW_BYTES = b"new download " * 10
STALE_BYTES = b"seeding torrent file"


def _clock(ticks=40):
    it = itertools.chain(itertools.repeat(1000.0, ticks), itertools.repeat(10 ** 9))
    return lambda: next(it)


class StaleStagedFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.downloads = Path(self._tmp.name).resolve() / "downloads"
        # The pre-existing file in the album-named folder.
        self.stale_dir = self.downloads / ALBUM
        self.stale_dir.mkdir(parents=True)
        self.stale = self.stale_dir / "01 I Can't Get Next to You.m4a"
        self.stale.write_bytes(STALE_BYTES)

    def tearDown(self):
        self._tmp.cleanup()

    def _find(self, remote, req=None):
        patches = (
            mock.patch.object(slskd, "DOWNLOADS_ROOT", self.downloads),
            mock.patch.object(rt, "DOWNLOADS_ALLOWED_ROOTS", (self.downloads,)),
            mock.patch.object(rt, "TORRENT_SOURCE_ROOTS", (self.downloads,)),
            mock.patch.object(slskd, "_slskd_req", req or mock.Mock(return_value=[])),
            module_time(slskd, sleep=lambda _s: None, time=_clock()),
        )
        for p in patches:
            p.start()
        try:
            log = []
            remote_dir = str(remote).rsplit("\\", 1)[0]
            expected = slskd._slskd_peer_download_dir(self.downloads, "peer", remote_dir)
            folder, files = slskd._find_slskd_downloaded_files(
                "peer", [remote], str(expected), log, artist=ARTIST, album=ALBUM,
                track_count=1, wanted_tracks=WANTED)
            return folder, files, log
        finally:
            for p in reversed(patches):
                p.stop()

    def _new_download(self, name="1-01 I Can't Get Next to You.mp3", data=NEW_BYTES):
        local = self.downloads / "Gets Next to You" / name
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)
        remote = QueuedRemote(f"Shared\\Music\\Al Green\\Gets Next to You\\{name}", size=len(data))
        return local, remote

    def _assert_stale_untouched(self):
        self.assertTrue(self.stale.is_file())
        self.assertEqual(self.stale.read_bytes(), STALE_BYTES)

    def test_new_download_is_validated_not_the_pre_existing_file(self):
        local, remote = self._new_download()
        folder, files, _log = self._find(remote)
        self.assertEqual(files, [local])
        self.assertEqual(Path(folder), local.parent)
        self._assert_stale_untouched()

    def test_same_named_older_file_at_another_size_is_not_ours(self):
        name = "01 I Can't Get Next to You.m4a"
        # The stale file has the queued name but not the queued size.
        local, remote = self._new_download(name=name)
        folder, files, _log = self._find(remote)
        self.assertEqual(files, [local])
        self._assert_stale_untouched()

    def test_download_never_arrives_does_not_fall_back_to_stale_file(self):
        remote = QueuedRemote("Shared\\Music\\Al Green\\Gets Next to You\\1-01 I Can't Get Next to You.mp3",
                              size=len(NEW_BYTES))
        _folder, files, log = self._find(remote)
        self.assertEqual(files, [])
        self.assertIn("Could not locate completed queued files", "\n".join(log))
        self._assert_stale_untouched()

    def test_provider_down_still_finds_the_new_file_by_name_and_size(self):
        local, remote = self._new_download()
        down = mock.Mock(side_effect=RuntimeError("slskd unavailable: connection refused"))
        _folder, files, log = self._find(remote, req=down)
        self.assertEqual(files, [local])
        self.assertIn("transfer-path lookup failed", "\n".join(log))
        self._assert_stale_untouched()

    def test_bad_transfer_data_pointing_at_the_stale_file_is_ignored(self):
        local, remote = self._new_download()
        bad = mock.Mock(return_value=[
            "garbage",
            {"username": "peer", "directories": [
                {"localDirectory": str(self.stale_dir),
                 "files": [{"filename": str(remote), "localFilename": str(self.stale)}]}]},
        ])
        _folder, files, _log = self._find(remote, req=bad)
        self.assertEqual(files, [local])
        self._assert_stale_untouched()

    # QA #1040 probe B: the peer's folder leaf and basename equal the stale
    # file's, so slskd (Destination.Exists = rename) stores "<stem>_<ticks><ext>".
    def test_slskd_rename_collision_copy_is_the_download(self):
        name = "01 I Can't Get Next to You.m4a"
        new = self.stale_dir / "01 I Can't Get Next to You_639000000000000000.m4a"
        new.write_bytes(NEW_BYTES)
        remote = QueuedRemote(f"Shared\\Music\\Al Green\\{ALBUM}\\{name}", size=len(NEW_BYTES))
        _folder, files, _log = self._find(remote)
        self.assertEqual(files, [new])
        self._assert_stale_untouched()

    # QA #1040 probe C: an earlier failed candidate left a same-name, same-size
    # file; written before this queue time, it is not this candidate's.
    def test_same_size_stale_file_written_before_queue_time_is_not_ours(self):
        name = "01 I Can't Get Next to You.m4a"
        queued_at = time.time()
        self.stale.write_bytes(b"x" * len(NEW_BYTES))
        os.utime(self.stale, (queued_at - 86400,) * 2)
        remote = QueuedRemote(f"Shared\\Music\\Al Green\\{ALBUM}\\{name}", size=len(NEW_BYTES),
                              queued_at=queued_at)
        _folder, files, _log = self._find(remote)
        self.assertNotEqual(files, [self.stale])
        self.assertEqual(files, [])
        self.assertEqual(self.stale.read_bytes(), b"x" * len(NEW_BYTES))

    def test_newest_proven_file_wins_over_same_size_stale_copy(self):
        name = "01 I Can't Get Next to You.m4a"
        queued_at = time.time() - 60
        self.stale.write_bytes(b"x" * len(NEW_BYTES))
        os.utime(self.stale, (queued_at - 86400,) * 2)
        new = self.stale_dir / "01 I Can't Get Next to You_639000000000000000.m4a"
        new.write_bytes(NEW_BYTES)
        remote = QueuedRemote(f"Shared\\Music\\Al Green\\{ALBUM}\\{name}", size=len(NEW_BYTES),
                              queued_at=queued_at)
        _folder, files, _log = self._find(remote)
        self.assertEqual(files, [new])

    def test_reused_transfer_without_queue_time_keeps_name_and_size_rule(self):
        # A followed transfer (queued_at 0) has no queue time to prove against.
        local, remote = self._new_download()
        os.utime(local, (1.0, 1.0))
        self.assertEqual(remote.queued_at, 0.0)
        _folder, files, _log = self._find(remote)
        self.assertEqual(files, [local])


if __name__ == "__main__":
    unittest.main()
