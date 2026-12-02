"""Real-execution regression tests for two TOCTOU/symlink windows in
``_validate_staged_recover_file`` (defense-in-depth, local-filesystem-attacker
model).

Window A -- symlinked ``recovered`` root: ``(dl_root / "recovered").resolve()``
follows a symlink planted AT ``recovered``, so a submitted REAL-path file under
the symlink target passed confinement while living outside the validated
downloads root. Fix: refuse when ``recovered`` is itself a symlink.

Window B -- sidecar-read TOCTOU: the provenance sidecar was symlink-checked and
then read via ``read_text`` (a local writer could swap the path to a symlink
between the two). Fix: read through a single ``O_NOFOLLOW`` fd
(``_read_regular_file_nofollow``), so the symlink refusal and the bytes read
describe one open file.

POSIX-only (real symlinks + ``O_NOFOLLOW``). Each symlink/nofollow assertion is
gated on a raw-``os.open`` probe that confirms the platform actually enforces
the semantics the code path relies on, so the tests are deterministic across CI
containers rather than silently passing where the kernel can't refuse.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as app_module  # noqa: F401  (boots the app family)
from backend import recover_service


def _nofollow_enforced(tmpdir: str) -> bool:
    """True iff raw ``os.open(symlink, O_NOFOLLOW)`` refuses the symlink on this
    platform. Probed independently of the helper under test."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        return False
    target = Path(tmpdir) / "_nf_target"
    target.write_bytes(b"x")
    link = Path(tmpdir) / "_nf_link"
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError, AttributeError):
        return False
    try:
        fd = os.open(str(link), os.O_RDONLY | nofollow)
    except OSError:
        return True  # refused the symlink -> enforced
    os.close(fd)
    return False


def _symlinks_available(tmpdir: str) -> bool:
    try:
        os.symlink(str(Path(tmpdir) / "_x"), str(Path(tmpdir) / "_l"))
        return True
    except (OSError, NotImplementedError, AttributeError):
        return False


_AUDIO = b"\x01" * 8192


def _stage(dir_path: Path, name: str = "track.flac") -> Path:
    dir_path.mkdir(parents=True, exist_ok=True)
    f = dir_path / name
    f.write_bytes(_AUDIO)
    (dir_path / (name + ".recover.json")).write_text(
        json.dumps({"source_url": "https://example.test/x", "duration": None}),
        encoding="utf-8",
    )
    return f


@unittest.skipUnless(os.name == "posix", "symlink confinement is POSIX")
class SymlinkedRecoveredRoot(unittest.TestCase):
    """Window A."""

    def test_refuses_file_under_symlinked_recovered_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            if not _symlinks_available(tmp):
                self.skipTest("platform cannot create symlinks")
            root = Path(tmp)
            dl_root = root / "downloads"
            dl_root.mkdir()
            external = root / "external"  # outside the validated downloads root
            staged = _stage(external)
            # Plant ``recovered`` as a symlink pointing at the external dir.
            os.symlink(str(external), str(dl_root / "recovered"))

            with mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl_root)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(root / "music")):
                # Submit the REAL path (not via the symlink), so the existing
                # per-path symlink check at the top does NOT fire -- only the
                # new recovered-root symlink gate can catch it.
                resolved, sidecar, err = recover_service._validate_staged_recover_file(str(staged))

            self.assertIsNone(resolved)
            self.assertIsNone(sidecar)
            self.assertEqual(err, "refusing symlinked recovered root")

    def test_real_recovered_root_still_validates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl_root = root / "downloads"
            staged = _stage(dl_root / "recovered" / "yt")

            with mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl_root)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(root / "music")):
                resolved, sidecar, err = recover_service._validate_staged_recover_file(str(staged))

            self.assertEqual(err, "")
            self.assertIsNotNone(resolved)
            self.assertEqual(sidecar.get("source_url"), "https://example.test/x")


@unittest.skipUnless(os.name == "posix", "O_NOFOLLOW read is POSIX")
class SidecarNofollowRead(unittest.TestCase):
    """Window B."""

    def setUp(self):
        # The sidecar read now opens via a dir-fd descent anchored at the
        # trusted downloads root (#860 follow-up: parent-swap-safe), so fixtures
        # must live under <downloads>/recovered to be openable.
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.rec = Path(self._tmp.name) / "recovered"
        self.rec.mkdir()
        for patcher in (
            mock.patch.object(recover_service, "validated_downloads_root",
                              return_value=self._tmp.name),
            mock.patch.object(recover_service, "MUSIC_ROOT",
                              str(Path(self._tmp.name) / "music")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_reads_real_regular_file(self):
        p = self.rec / "s.json"
        p.write_text('{"a": 1}', encoding="utf-8")
        self.assertEqual(recover_service._read_regular_file_nofollow(p), '{"a": 1}')

    def test_refuses_symlinked_sidecar(self):
        if not _nofollow_enforced(self._tmp.name):
            self.skipTest("platform O_NOFOLLOW does not refuse symlinks")
        target = self.rec / "real.json"
        target.write_text('{"source_url": "https://example.test/x"}', encoding="utf-8")
        link = self.rec / "s.json"
        os.symlink(str(target), str(link))
        # A path swapped to a symlink (what a post-check swap produces) is
        # refused by the O_NOFOLLOW open -- fail closed.
        self.assertIsNone(recover_service._read_regular_file_nofollow(link))

    def test_refuses_non_regular_file(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("no mkfifo on this platform")
        fifo = self.rec / "s.json"
        os.mkfifo(str(fifo))
        self.assertIsNone(recover_service._read_regular_file_nofollow(fifo))

    def test_caps_oversized_file(self):
        p = self.rec / "s.json"
        p.write_bytes(b"x" * 2048)
        self.assertIsNone(recover_service._read_regular_file_nofollow(p, max_bytes=1024))

    def test_refuses_file_outside_recovered(self):
        # Confinement is intrinsic to the dir-fd descent's trusted anchor.
        outside = Path(self._tmp.name) / "s.json"
        outside.write_text('{"a": 1}', encoding="utf-8")
        self.assertIsNone(recover_service._read_regular_file_nofollow(outside))

    def test_validation_refuses_symlinked_sidecar_end_to_end(self):
        """Through the full validator: a symlinked sidecar next to a genuine
        staged audio file is rejected (the check-then-read gap is closed)."""
        with tempfile.TemporaryDirectory() as tmp:
            if not _nofollow_enforced(tmp):
                self.skipTest("platform O_NOFOLLOW does not refuse symlinks")
            root = Path(tmp)
            dl_root = root / "downloads"
            staged_dir = dl_root / "recovered" / "yt"
            staged_dir.mkdir(parents=True)
            staged = staged_dir / "track.flac"
            staged.write_bytes(_AUDIO)
            # Sidecar is a symlink to an attacker-controlled file elsewhere.
            evil = root / "evil.json"
            evil.write_text('{"source_url": "https://evil.test/x"}', encoding="utf-8")
            os.symlink(str(evil), str(staged) + ".recover.json")

            with mock.patch.object(recover_service, "validated_downloads_root",
                                   return_value=str(dl_root)), \
                 mock.patch.object(recover_service, "MUSIC_ROOT", str(root / "music")):
                resolved, sidecar, err = recover_service._validate_staged_recover_file(str(staged))

            self.assertIsNone(resolved)
            self.assertEqual(err, "missing .recover.json provenance sidecar")


if __name__ == "__main__":
    unittest.main()
