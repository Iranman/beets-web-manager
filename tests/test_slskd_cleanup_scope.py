"""#277: failed-candidate cleanup deletes only files proven to be this
transfer's, never a same-named file belonging to another download."""
import os
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from backend.slskd import QueuedRemote, cleanup_failed_candidate_files

EXTS = [".flac", ".mp3"]


def _touch(path: Path, data: bytes = b"x", mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _ticks(epoch: float) -> int:
    """.NET DateTime.UtcNow.Ticks for an epoch time (slskd's rename suffix)."""
    return int(epoch * 10_000_000) + 621355968000000000


def _own(name, size, queued_at, local_path=None, tid="t-1"):
    """A file this candidate queued: it owns slskd transfer ``tid`` and slskd
    reported ``local_path`` as where it wrote it (#889 review)."""
    remote = QueuedRemote(name, size, queued_at)
    remote.transfer_ids = (tid,)
    remote.local_path = str(local_path or "")
    return remote


_DIR_FD = hasattr(os, "O_NOFOLLOW") and os.unlink in os.supports_dir_fd


@unittest.skipUnless(_DIR_FD, "the proven unlink needs dir_fd support")
class CleanupScopeTests(unittest.TestCase):
    """#277 / #889 review: only the exact file slskd reported for a transfer
    this candidate owns is removed; same-named files anywhere else survive."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dl = Path(self.tmp.name)
        self.queued_at = time.time() - 60

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, remotes):
        log = []
        return cleanup_failed_candidate_files(self.dl, "peer", remotes, EXTS, log, [self.dl]), log

    def test_a_concurrent_same_name_same_size_file_in_every_candidate_folder_survives(self):
        """#889 review: another job's same-named, same-sized file written in this
        candidate's window, in every folder the old layout guess looked in."""
        name = r"Music\Album\01.flac"
        foreign = [_touch(self.dl / "Album" / "01.flac", b"abcd"),
                   _touch(self.dl / "peer" / "Music" / "Album" / "01.flac", b"abcd"),
                   _touch(self.dl / "peer" / "Album" / "01.flac", b"abcd")]
        mine = _touch(self.dl / "slskd-wrote-here" / "01.flac", b"abcd")
        for remotes in ([QueuedRemote(name, 4, self.queued_at)],      # no owned transfer
                        [_own(name, 4, self.queued_at)]):              # owned, no reported path
            removed, log = self._run(remotes)
            self.assertEqual(removed, 0)
            self.assertIn("Left 1 file(s) of the failed candidate in place", " ".join(log))
        removed, _ = self._run([_own(name, 4, self.queued_at, mine)])
        self.assertEqual(removed, 1)
        self.assertFalse(mine.exists())
        for p in foreign:
            self.assertTrue(p.exists(), p)

    def test_a_reused_transfer_is_never_cleaned_even_with_a_path(self):
        theirs = _touch(self.dl / "Album" / "01.flac", b"abcd")
        remote = _own(r"Music\Album\01.flac", 4, self.queued_at, theirs)
        remote.reused = True
        self.assertEqual(self._run([remote])[0], 0)
        self.assertTrue(theirs.exists())

    def test_non_audio_and_unqueued_files_survive(self):
        own = _touch(self.dl / "peer" / "Album" / "01.mp3", b"abcd")
        unqueued = _touch(self.dl / "peer" / "Album" / "03.mp3", b"abcd")
        cover = _touch(self.dl / "peer" / "Album" / "cover.jpg", b"abcd")
        removed, _ = self._run([_own("Album/01.mp3", 4, self.queued_at, own),
                                _own("Album/cover.jpg", 4, self.queued_at, cover, tid="t-2")])
        self.assertEqual(removed, 1)
        self.assertFalse(own.exists())
        self.assertTrue(unqueued.exists())
        self.assertTrue(cover.exists())

    def test_a_reported_non_audio_local_file_is_never_deleted(self):
        """#889 security N1: the extension check applies to the file slskd
        reported (the one deleted), not only to the remote name."""
        for name in ("notes.txt", "cover.jpg"):
            with self.subTest(name=name):
                other = _touch(self.dl / "Album" / name, b"abcd")  # matching size and mtime
                removed, _ = self._run([_own("Album/01.flac", 4, self.queued_at, other)])
                self.assertEqual(removed, 0)
                self.assertTrue(other.exists())

    def test_a_reported_path_outside_the_downloads_root_is_never_deleted(self):
        with tempfile.TemporaryDirectory() as other:
            outside = _touch(Path(other) / "01.flac", b"abcd")
            self.assertEqual(self._run([_own("Album/01.flac", 4, self.queued_at, outside)])[0], 0)
            self.assertTrue(outside.exists())

    def test_a_relative_reported_path_is_under_the_downloads_root(self):
        own = _touch(self.dl / "Album" / "01.flac", b"abcd")
        self.assertEqual(self._run([_own("Album/01.flac", 4, self.queued_at, "Album/01.flac")])[0], 1)
        self.assertFalse(own.exists())


@unittest.skipUnless(_DIR_FD, "the proven unlink needs dir_fd support")
class DefaultLayoutEvidenceTests(unittest.TestCase):
    """Even at the reported path, the file is removed only with the queued
    size and a write time at or after the queue time."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dl = Path(self.tmp.name)
        self.queued_at = time.time() - 60

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, remotes):
        log = []
        return cleanup_failed_candidate_files(self.dl, "peer", remotes, EXTS, log, [self.dl]), log

    def test_own_files_are_removed(self):
        own = [_touch(self.dl / "Album" / n, b"abcd") for n in ("01.flac", "02.flac")]
        removed, _ = self._run([_own(r"Music\Album\01.flac", 4, self.queued_at, own[0]),
                                _own(r"Music\Album\02.flac", 4, self.queued_at, own[1], tid="t-2")])
        self.assertEqual(removed, 2)
        for p in own:
            self.assertFalse(p.exists(), p)

    def test_reported_file_with_other_size_survives_and_is_logged(self):
        other = _touch(self.dl / "Album" / "01.flac", b"abcdef")
        removed, log = self._run([_own(r"Music\Album\01.flac", 4, self.queued_at, other)])
        self.assertEqual(removed, 0)
        self.assertTrue(other.exists())
        self.assertIn(repr(str(Path("Album") / "01.flac")), " ".join(log))

    def test_reported_file_older_than_queue_time_survives(self):
        other = _touch(self.dl / "Album" / "01.flac", b"abcd", mtime=self.queued_at - 3600)
        self.assertEqual(self._run([_own(r"Music\Album\01.flac", 4, self.queued_at, other)])[0], 0)
        self.assertTrue(other.exists())

    def test_reported_file_without_size_evidence_survives(self):
        other = _touch(self.dl / "Album" / "01.flac", b"abcd")
        removed, log = self._run([r"Music\Album\01.flac", _own(r"Music\Album\01.flac", 0, self.queued_at, other)])
        self.assertEqual(removed, 0)
        self.assertTrue(other.exists())
        self.assertIn("Left", " ".join(log))

    def test_a_renamed_copy_slskd_reports_is_removed_and_the_original_survives(self):
        original = _touch(self.dl / "Album" / "01.flac", b"zz", mtime=self.queued_at - 3600)
        renamed = _touch(self.dl / "Album" / f"01_{_ticks(self.queued_at + 5)}.flac", b"abcd")
        removed, _ = self._run([_own(r"Music\Album\01.flac", 4, self.queued_at, renamed)])
        self.assertEqual(removed, 1)
        self.assertFalse(renamed.exists())
        self.assertTrue(original.exists())


class NoOwnershipTests(unittest.TestCase):
    def test_a_reported_non_audio_file_is_never_handed_to_unlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            dl = Path(tmp)
            notes = _touch(dl / "Album" / "notes.txt", b"abcd")
            remote = _own("Album/01.flac", 4, time.time() - 60, notes)
            with mock.patch("backend.slskd._unlink_proven_under", return_value=True) as unlink:
                cleanup_failed_candidate_files(dl, "peer", [remote], EXTS, [], [dl])
            unlink.assert_not_called()

    """Runs on every platform: without an owned transfer nothing is deleted."""

    def test_a_same_named_same_sized_fresh_file_is_never_deleted_without_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            dl = Path(tmp)
            foreign = [_touch(dl / "Album" / "01.flac", b"abcd"),
                       _touch(dl / "peer" / "Music" / "Album" / "01.flac", b"abcd"),
                       _touch(dl / "peer" / "Album" / "01.flac", b"abcd")]
            log = []
            # Stand in for the dir_fd unlink so this runs on every platform: it
            # must never even be asked to remove a file nobody proved is ours.
            with mock.patch("backend.slskd._unlink_proven_under", return_value=True) as unlink:
                cleanup_failed_candidate_files(
                    dl, "peer", [QueuedRemote(r"Music\Album\01.flac", 4, time.time() - 60)], EXTS, log, [dl])
            unlink.assert_not_called()
            for p in foreign:
                self.assertTrue(p.exists(), p)


class QueueEvidenceTests(unittest.TestCase):
    def test_search_and_queue_returns_size_and_queue_time(self):
        from tests.test_slskd_peer_path_containment import SearchAndQueueContainmentTests, _Tree
        with tempfile.TemporaryDirectory() as tmp:
            before = time.time()
            result, _posts, _log = SearchAndQueueContainmentTests._run(self, _Tree(tmp), "peer", "Music/Album")
            _user, queued, _expected, _remote = result
            self.assertEqual(list(queued), ["Music/Album/01 Song.flac"])
            self.assertIsInstance(queued[0], QueuedRemote)
            self.assertEqual(queued[0].size, 10)
            self.assertGreaterEqual(queued[0].queued_at, before)


if __name__ == "__main__":
    unittest.main()
