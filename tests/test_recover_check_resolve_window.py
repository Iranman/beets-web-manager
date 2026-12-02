"""Real-execution regression tests for the two bounded residuals the #862 QA
flagged in the recover-flow path I/O (defense-in-depth, local-filesystem-attacker
model). Covers BOTH the read sinks and the in-place WRITE sink for parity.

NB1 (check->resolve window)
---------------------------
``_open_recovered_leaf_readonly`` / ``_open_recovered_file_for_inplace_write``
check the chain for symlinks (``_has_symlink_in_chain``) and THEN ``resolve()``.
A parent directory swapped to a symlink pointing at a DECOY INSIDE recovered in
the window BETWEEN that check and ``resolve()`` is collapsed by ``resolve()``:
the resolved path becomes the decoy's REAL components. The old descent walked
``resolved``'s parts, so it would walk the decoy's real (non-symlink) dirs --
the per-component ``O_NOFOLLOW`` descent never saw a symlink to refuse.
Confinement (decoy is inside recovered) and the #793 inode pin still fail the
operation downstream, so this was bounded + fail-closed, not a live escape; but
the walk should not be redirected onto attacker-chosen components at all.

The fix descends the ORIGINAL symlink-free components (``os.path.normpath`` of
the request path, lexical only -- no fs access, no symlink following) instead of
``resolved``'s. The swapped parent is then the leaf of a descent step and is
refused ATOMICALLY by ``O_DIRECTORY|O_NOFOLLOW``.

The swap is injected deterministically via a ``_has_symlink_in_chain`` side
effect (it returns False -- modelling the real check running while the parent is
still a genuine directory -- and performs the swap just before ``resolve()``
runs), so no race is needed. Under the old code the descent would open the
decoy; the fix refuses it (read -> None pin / None sidecar; write -> None fd).

NB2 (RuntimeError on setup-block)
---------------------------------
``validated_downloads_root()`` raises ``RuntimeError`` (not ``OSError``) when
DOWNLOADS_ROOT is "/" or overlaps the library (#251 F-1, setup-blocked). Both
sinks called it inside an ``except OSError``-only block, so the RuntimeError
would propagate. It fails CLOSED (the job errors; never fail-open), but should
be caught cleanly -> the sinks now return ``None``. This part is pure exception
handling and runs on every platform.

POSIX-only for NB1 (real symlinks + dir-fd ``O_DIRECTORY|O_NOFOLLOW``). Skipped
as root (root may traverse regardless) and gated on a raw-op enforcement probe
that confirms the kernel actually refuses a symlinked directory component
through a dir-fd open, so the tests skip -- never silently pass -- where the
kernel cannot refuse.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as app_module  # noqa: F401  (boots the app family)
from backend import recover_service


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _dirfd_nofollow_enforced(tmpdir: str) -> bool:
    """True iff a dir-fd-relative ``os.open(symlinked_dir, O_DIRECTORY|
    O_NOFOLLOW)`` refuses the symlink on this platform. Probed with raw
    ``os.open`` independently of the helper under test."""
    if not (hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd):
        return False
    d = Path(tmpdir)
    real = d / "_p_real"
    real.mkdir()
    link = d / "_p_link"
    try:
        os.symlink(str(real), str(link), target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError):
        return False
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    pfd = os.open(str(d), flags)
    try:
        fd = os.open("_p_link", flags, dir_fd=pfd)
    except OSError:
        return True
    else:
        os.close(fd)
        return False
    finally:
        os.close(pfd)


_AUDIO = b"\x01" * 8192
_DECOY = b"\xff" * 8192  # different content a redirected walk would wrongly open


@unittest.skipUnless(os.name == "posix", "dir-fd O_NOFOLLOW descent is POSIX")
@unittest.skipIf(_is_root(), "root may traverse regardless; symlink refusal not exercised")
class CheckResolveWindowSwap(unittest.TestCase):
    """NB1: a parent swapped to a symlink -> decoy INSIDE recovered BETWEEN the
    symlink-chain check and resolve(). The original-component descent refuses
    it; the old resolved-component descent would have walked the decoy."""

    def _tree(self, tmp: str):
        dl = Path(tmp)
        rec = dl / "recovered"
        yt = rec / "yt"
        yt.mkdir(parents=True)
        track = yt / "track.flac"
        track.write_bytes(_AUDIO)
        (Path(str(track) + ".recover.json")).write_text(
            json.dumps({"source_url": "https://example.test/x", "duration": None}),
            encoding="utf-8",
        )
        # Decoy sibling INSIDE recovered: its dirs are REAL (not symlinks), so a
        # descent that walks the *resolved* (collapsed) components would open it.
        decoy = rec / "decoy"
        decoy.mkdir()
        (decoy / "track.flac").write_bytes(_DECOY)
        (decoy / "track.flac.recover.json").write_text(
            json.dumps({"source_url": "https://evil.test/x", "duration": None}),
            encoding="utf-8",
        )
        return dl, rec, yt, track, decoy

    def _swap_during_check(self, dl: Path, rec: Path, yt: Path, decoy: Path):
        """A ``_has_symlink_in_chain`` side effect modelling the between-check-
        and-resolve swap: it returns False (the real check saw a genuine dir)
        and, on first call, swaps the real parent ``yt`` for a symlink to
        ``decoy`` -- so the subsequent ``resolve()`` collapses yt -> decoy."""
        state = {"swapped": False}

        def _side_effect(_path):
            if not state["swapped"] and yt.is_dir() and not yt.is_symlink():
                hidden = rec / ".yt_real"
                os.rename(str(yt), str(hidden))
                os.symlink(str(decoy), str(yt), target_is_directory=True)
                state["swapped"] = True
            return False

        return _side_effect, state

    def test_pin_refuses_parent_swapped_between_check_and_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not _dirfd_nofollow_enforced(tmp):
                self.skipTest("platform dir-fd O_NOFOLLOW does not refuse symlinks")
            dl, rec, yt, track, decoy = self._tree(tmp)
            side_effect, state = self._swap_during_check(dl, rec, yt, decoy)
            with mock.patch.object(recover_service, "_has_symlink_in_chain",
                                   side_effect=side_effect), \
                 mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(dl / "music")):
                pin = recover_service._staged_identity_pin(str(track))
            self.assertTrue(state["swapped"], "the between-check-resolve swap must have fired")
            self.assertIsNone(pin, "descent must not be redirected onto the decoy")

    def test_sidecar_read_refuses_parent_swapped_between_check_and_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not _dirfd_nofollow_enforced(tmp):
                self.skipTest("platform dir-fd O_NOFOLLOW does not refuse symlinks")
            dl, rec, yt, track, decoy = self._tree(tmp)
            sidecar = Path(str(track) + ".recover.json")
            side_effect, state = self._swap_during_check(dl, rec, yt, decoy)
            with mock.patch.object(recover_service, "_has_symlink_in_chain",
                                   side_effect=side_effect), \
                 mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(dl / "music")):
                out = recover_service._read_regular_file_nofollow(sidecar)
            self.assertTrue(state["swapped"], "the between-check-resolve swap must have fired")
            self.assertIsNone(out, "read must not be redirected onto the decoy sidecar")

    def test_inplace_write_refuses_parent_swapped_between_check_and_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not _dirfd_nofollow_enforced(tmp):
                self.skipTest("platform dir-fd O_NOFOLLOW does not refuse symlinks")
            dl, rec, yt, track, decoy = self._tree(tmp)
            side_effect, state = self._swap_during_check(dl, rec, yt, decoy)
            with mock.patch.object(recover_service, "_has_symlink_in_chain",
                                   side_effect=side_effect), \
                 mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(dl / "music")):
                fd = recover_service._open_recovered_file_for_inplace_write(str(track))
            self.assertTrue(state["swapped"], "the between-check-resolve swap must have fired")
            try:
                self.assertIsNone(fd, "write sink must not be redirected onto the decoy")
            finally:
                if fd is not None:
                    os.close(fd)

    def test_happy_paths_unchanged_when_no_swap(self):
        # Regression: with no swap, normpath(original) == resolved and all three
        # sinks operate on the genuine leaf exactly as before.
        with tempfile.TemporaryDirectory() as tmp:
            if not _dirfd_nofollow_enforced(tmp):
                self.skipTest("platform dir-fd O_NOFOLLOW does not refuse symlinks")
            dl, rec, yt, track, decoy = self._tree(tmp)
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(dl / "music")):
                pin = recover_service._staged_identity_pin(str(track))
                sidecar = recover_service._read_regular_file_nofollow(
                    Path(str(track) + ".recover.json"))
                fd = recover_service._open_recovered_file_for_inplace_write(str(track))
            self.assertIsNotNone(pin)
            self.assertEqual(pin["size"], len(_AUDIO))
            self.assertIn("example.test", sidecar)
            self.assertIsNotNone(fd)
            try:
                self.assertEqual(os.read(fd, len(_AUDIO)), _AUDIO)
            finally:
                os.close(fd)


class SetupBlockRuntimeErrorFailsClosed(unittest.TestCase):
    """NB2: validated_downloads_root() raising RuntimeError (setup-blocked /
    unsafe config, #251 F-1) is caught by both sinks -> None, not propagated.
    Pure exception handling; runs on every platform."""

    def _staged_file(self, tmp: str) -> Path:
        # A real regular file so the earlier checks (non-empty, no NUL, no
        # symlink, resolve(strict=True)) pass and execution reaches the
        # validated_downloads_root() call that raises.
        rec = Path(tmp) / "recovered" / "yt"
        rec.mkdir(parents=True)
        track = rec / "track.flac"
        track.write_bytes(_AUDIO)
        return track

    def test_read_leaf_returns_none_on_setup_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            track = self._staged_file(tmp)
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   side_effect=RuntimeError("unsafe DOWNLOADS_ROOT")):
                self.assertIsNone(recover_service._open_recovered_leaf_readonly(str(track)))

    def test_inplace_write_returns_none_on_setup_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            track = self._staged_file(tmp)
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   side_effect=RuntimeError("unsafe DOWNLOADS_ROOT")):
                fd = recover_service._open_recovered_file_for_inplace_write(str(track))
            try:
                self.assertIsNone(fd)
            finally:
                if fd is not None:
                    os.close(fd)


def _dirfd_branch_capable() -> bool:
    """True iff the sinks take the dir-fd descent branch on this host
    (``use_dirfd``: POSIX ``O_DIRECTORY`` + ``os.open`` dir_fd support)."""
    return hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd


class DotDotRequestPathRefused(unittest.TestCase):
    """NB1 follow-up (fail-closed, defense-in-depth): a request path containing
    a ".." component is refused (-> None) before the dir-fd descent in BOTH
    sinks, because os.path.normpath would LEXICALLY collapse "a/.." and the
    collapsed "a" would never be walked by the per-component O_NOFOLLOW descent.
    Pure lexical guard; runs on every platform. The ".." round-trips
    (yt/../yt) so normpath still equals resolved -- isolating the ".." check
    from the normpath-divergence check."""

    def _staged_dotdot(self, tmp: str):
        dl = Path(tmp)
        yt = dl / "recovered" / "yt"
        yt.mkdir(parents=True)
        track = yt / "track.flac"
        track.write_bytes(_AUDIO)
        # Round-trip ".." so the file still exists and normpath == resolved;
        # only the literal ".." component should trigger the refusal.
        dotdot = dl / "recovered" / "yt" / ".." / "yt" / "track.flac"
        self.assertIn("..", Path(str(dotdot)).parts)
        return dl, str(dotdot)

    def test_read_leaf_refuses_dotdot_request_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            dl, dotdot = self._staged_dotdot(tmp)
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(dl / "music")):
                self.assertIsNone(recover_service._open_recovered_leaf_readonly(dotdot))

    def test_inplace_write_refuses_dotdot_request_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            dl, dotdot = self._staged_dotdot(tmp)
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(dl / "music")):
                fd = recover_service._open_recovered_file_for_inplace_write(dotdot)
            try:
                self.assertIsNone(fd, "write sink must refuse a '..'-containing path")
            finally:
                if fd is not None:
                    os.close(fd)


@unittest.skipUnless(_dirfd_branch_capable(), "dir-fd descent branch not taken on this host")
class SetupBlockRuntimeErrorInDirFdBranchFailsClosed(unittest.TestCase):
    """NB2 follow-up (test gap): the FIRST validated_downloads_root() call
    succeeds, the SECOND (the dir-fd setup) raises RuntimeError -- exercising
    the dir-fd-branch ``except (OSError, RuntimeError, ...)`` clause, which the
    existing SetupBlockRuntimeErrorFailsClosed test cannot reach (its mock
    raises on the first call). Both sinks must fail CLOSED (-> None)."""

    def _staged_file(self, tmp: str) -> Path:
        rec = Path(tmp) / "recovered" / "yt"
        rec.mkdir(parents=True)
        track = rec / "track.flac"
        track.write_bytes(_AUDIO)
        return track

    def test_read_leaf_returns_none_on_dirfd_setup_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            track = self._staged_file(tmp)
            # 1st call (recovered_root check) succeeds; 2nd call (dl_anchor in the
            # dir-fd branch) raises -> dir-fd-branch RuntimeError catch -> None.
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   side_effect=[str(Path(tmp)),
                                                RuntimeError("unsafe DOWNLOADS_ROOT")]), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(Path(tmp) / "music")):
                self.assertIsNone(recover_service._open_recovered_leaf_readonly(str(track)))

    def test_inplace_write_returns_none_on_dirfd_setup_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            track = self._staged_file(tmp)
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   side_effect=[str(Path(tmp)),
                                                RuntimeError("unsafe DOWNLOADS_ROOT")]), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(Path(tmp) / "music")):
                fd = recover_service._open_recovered_file_for_inplace_write(str(track))
            try:
                self.assertIsNone(fd)
            finally:
                if fd is not None:
                    os.close(fd)


if __name__ == "__main__":
    unittest.main()
