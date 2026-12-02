"""Real-execution regression tests for the PARENT-component symlink-swap window
in the recover-flow content reads (#860 follow-up, QA findings 1 & 2;
defense-in-depth, local-filesystem-attacker model).

#860 closed the sidecar check-then-read TOCTOU and the symlinked-recovered-root
window with LEAF ``O_NOFOLLOW``. Leaf ``O_NOFOLLOW`` refuses only a symlinked
FINAL component: a PARENT directory swapped to a symlink AFTER the
``_has_symlink_in_chain`` check (and after ``resolve()``) could still redirect
the read, because the kernel follows parent-component symlinks during pathname
resolution of a leaf-only ``os.open(path)``.

The fix opens both reads through ``_open_recovered_leaf_readonly``, which
descends from the TRUSTED validated downloads-root fd one component at a time
with ``O_DIRECTORY|O_NOFOLLOW`` (reusing the reviewed
``composite_workflows._staging_dir_fd`` walk) and opens the leaf
``dir_fd``-relative with ``O_NOFOLLOW`` -- mirroring the in-place WRITE sink
(``_open_recovered_file_for_inplace_write``, #793 R1). A parent component
swapped to a symlink is then refused ATOMICALLY by the kernel.

The decisive case swaps a parent component to a symlink AFTER ``resolve()`` has
already produced the real path (so ``resolve()`` cannot collapse it) and points
the symlink INSIDE ``recovered`` (so lexical confinement cannot catch it) --
ONLY the ``O_DIRECTORY|O_NOFOLLOW`` descent can refuse it. The swap is injected
deterministically via a side effect on ``validated_downloads_root`` (first
called inside the helper right after ``resolve()``), so no race is needed. Under
the old leaf-only open the follow would read the decoy's bytes; the fix returns
``None`` (fail closed).

POSIX-only (real symlinks + dir-fd ``O_DIRECTORY|O_NOFOLLOW``). Skipped as root
(root can traverse regardless of some checks) and gated on a raw-op enforcement
probe that confirms the kernel actually refuses a symlinked directory component
through a dir-fd open, so the tests are deterministic across CI containers
rather than silently passing where the kernel cannot refuse.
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
        return True  # refused the symlinked component -> enforced
    else:
        os.close(fd)
        return False
    finally:
        os.close(pfd)


_AUDIO = b"\x01" * 8192
_DECOY = b"\xff" * 8192  # different content a follow would wrongly read


@unittest.skipUnless(os.name == "posix", "dir-fd O_NOFOLLOW descent is POSIX")
@unittest.skipIf(_is_root(), "root may traverse regardless; symlink refusal not exercised")
class ParentComponentSwapAfterResolve(unittest.TestCase):
    """The decisive descent-isolation case: a parent swapped to a symlink AFTER
    resolve(), pointing INSIDE recovered. Only the O_NOFOLLOW descent can refuse
    it."""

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
        # A decoy sibling INSIDE recovered with DIFFERENT content: a parent-swap
        # follow would land here and read these bytes.
        decoy = rec / "decoy"
        decoy.mkdir()
        (decoy / "track.flac").write_bytes(_DECOY)
        (decoy / "track.flac.recover.json").write_text(
            json.dumps({"source_url": "https://evil.test/x", "duration": None}),
            encoding="utf-8",
        )
        return dl, rec, yt, track, decoy

    def _swap_on_first_call(self, dl: Path, rec: Path, yt: Path, decoy: Path):
        """A ``validated_downloads_root`` side effect that, on its first call
        (fired inside the helper right AFTER ``resolve()``), swaps the real
        parent ``yt`` dir for a symlink to ``decoy`` -- a parent-component swap
        in the resolve->open window -- then returns the real root string."""
        state = {"swapped": False}

        def _side_effect():
            if not state["swapped"] and yt.is_dir() and not yt.is_symlink():
                hidden = rec / ".yt_real"
                os.rename(str(yt), str(hidden))
                os.symlink(str(decoy), str(yt), target_is_directory=True)
                state["swapped"] = True
            return str(dl)

        return _side_effect, state

    def test_pin_refuses_parent_swapped_after_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not _dirfd_nofollow_enforced(tmp):
                self.skipTest("platform dir-fd O_NOFOLLOW does not refuse symlinks")
            dl, rec, yt, track, decoy = self._tree(tmp)
            side_effect, state = self._swap_on_first_call(dl, rec, yt, decoy)
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   side_effect=side_effect), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(dl / "music")):
                pin = recover_service._staged_identity_pin(str(track))
            self.assertTrue(state["swapped"], "the parent swap must have fired")
            # Fail closed: the descent refused the symlinked parent; the decoy's
            # bytes were never pinned.
            self.assertIsNone(pin)

    def test_sidecar_read_refuses_parent_swapped_after_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not _dirfd_nofollow_enforced(tmp):
                self.skipTest("platform dir-fd O_NOFOLLOW does not refuse symlinks")
            dl, rec, yt, track, decoy = self._tree(tmp)
            sidecar = Path(str(track) + ".recover.json")
            side_effect, state = self._swap_on_first_call(dl, rec, yt, decoy)
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   side_effect=side_effect), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(dl / "music")):
                out = recover_service._read_regular_file_nofollow(sidecar)
            self.assertTrue(state["swapped"], "the parent swap must have fired")
            self.assertIsNone(out)

    def test_helper_reads_the_real_leaf_when_no_swap(self):
        # Regression: with no swap the descent opens the genuine leaf normally.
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
            self.assertIsNotNone(pin)
            self.assertEqual(pin["size"], len(_AUDIO))
            self.assertIn("example.test", sidecar)


@unittest.skipUnless(os.name == "posix", "symlink confinement is POSIX")
@unittest.skipIf(_is_root(), "root may traverse regardless")
class ParentComponentSymlinkOutsideRecovered(unittest.TestCase):
    """A parent component that is a symlink pointing OUTSIDE recovered: both
    reads fail closed (the old leaf-only open would have followed it)."""

    def _symlinks_available(self, tmp: str) -> bool:
        try:
            os.symlink(str(Path(tmp) / "_x"), str(Path(tmp) / "_l"))
            return True
        except (OSError, NotImplementedError, AttributeError):
            return False

    def test_both_reads_refuse_symlinked_parent_to_outside(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not self._symlinks_available(tmp):
                self.skipTest("platform cannot create symlinks")
            dl = Path(tmp)
            rec = dl / "recovered"
            rec.mkdir(parents=True)
            external = dl / "external"  # outside recovered
            external.mkdir()
            (external / "track.flac").write_bytes(_DECOY)
            (external / "track.flac.recover.json").write_text(
                json.dumps({"source_url": "https://evil.test/x"}), encoding="utf-8")
            # Parent component ``yt`` is a symlink to the external dir.
            os.symlink(str(external), str(rec / "yt"), target_is_directory=True)
            track = rec / "yt" / "track.flac"  # lexical path under recovered
            sidecar = Path(str(track) + ".recover.json")
            with mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(dl / "music")):
                self.assertIsNone(recover_service._staged_identity_pin(str(track)))
                self.assertIsNone(recover_service._read_regular_file_nofollow(sidecar))


if __name__ == "__main__":
    unittest.main()
