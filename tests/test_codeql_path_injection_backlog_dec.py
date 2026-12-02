"""CodeQL py/path-injection backlog (Dec 2026) disposition evidence.

All five alerts below are MODELING FALSE POSITIVES: the flagged call is the
containment/normalization step of a barrier (``Path.resolve`` /
``Path.is_symlink``), inspecting path metadata -- never file CONTENT -- and is
gated by lexical/root containment checks CodeQL does not model across the
function boundary. The barriers must NOT be weakened to silence CodeQL; the
owner dismisses each alert with the justification recorded here.

  #1501 backend/serializers.py:187       ``candidate.resolve(strict=False)``
        inside ``_resolve_import_review_source_path``. Lexically contained under
        an approved root (166-173) and symlink-component/leaf rejected (174-177)
        BEFORE resolve; resolved path RE-checked ``_path_is_under`` (197-200)
        after. Relocation of already-dismissed serializers-barrier FPs
        (#1263-#1276) shifted by #854's ``raise_on_error`` plumbing.

  #1500 backend/app_runtime.py:893        ``current.is_symlink()`` inside
        ``_path_has_symlink_component_under`` -- the symlink-detection barrier
        itself. Walks only components of ``path.relative_to(root)`` (885), so it
        never leaves the root; ``is_symlink`` lstats a component, reads nothing.
        Relocation of already-dismissed #1158 (line 892 -> 893, #455 shift).

  #1490 backend/recover_service.py:2551   ``p.resolve(strict=True)`` inside
        ``_validate_staged_recover_file``. Symlink-chain rejected (2548) before
        resolve; resolved path confined out of MUSIC_ROOT and under
        DOWNLOADS_ROOT/recovered (2559-2582) before any content access.
        (Line-shifted from :2455 by the #860 follow-up's new
        ``_open_recovered_leaf_readonly`` helper; barrier unchanged.)

  NEW (pending alert #): backend/recover_service.py ``os.open`` inside
        ``_open_recovered_leaf_readonly`` (the #860 follow-up read twin of the
        in-place WRITE sink). A request-derived resolved path reaches ``os.open``
        only AFTER the containment gate: ``_has_symlink_in_chain`` reject,
        ``resolve(strict=True)``, confinement under ``DOWNLOADS_ROOT/recovered``
        and out of ``MUSIC_ROOT``, and ``rel_parts[0] == "recovered"``; the leaf
        is then opened via an ``O_DIRECTORY|O_NOFOLLOW`` dir-fd descent from the
        trusted downloads anchor. A new py/path-injection alert on this content
        open is the expected barrier-internal modeling FP (CodeQL does not model
        the cross-function containment gate); the owner dismisses it with this
        justification. The ``*_refuses_file_outside_recovered`` cases in
        tests/test_recover_toctou_hardening.py and tests/test_recover_inode_pin_793.py
        prove the containment barrier gates this sink. The barrier must NOT be
        weakened to silence CodeQL.

  #1483 backend/library_service.py:684    ``path.resolve(strict=False)`` inside
        ``_app_managed_download_path``. A bool location probe: resolve feeds a
        ``_path_is_under`` root gate (687-689) that returns False for anything
        outside the validated downloads/playlist roots; opens/mutates nothing.

  #1482 backend/pending_review_store.py:965 ``Path(raw).resolve(...).replace(..)``
        inside ``_pending_review_path_key``. Produces a comparison KEY string
        for the deletion-protection overlap guard; the key is never used as a
        filesystem path -- no read/write/delete follows.

Each test proves the barrier GATES its sink: an out-of-root / traversal /
symlink input is refused (or normalized to a contained key), while a legitimate
in-root input still resolves. If a future change lets an untrusted path reach a
real sink, a case here fails.

Everything runs against real temp directories (not "/etc/passwd" literals) so
containment is meaningful regardless of the host's path semantics.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.app_runtime as rt
import backend.library_service as ls
import backend.pending_review_store as prs
import backend.recover_service as rs
import backend.serializers as ser


def _can_symlink() -> bool:
    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink(d, os.path.join(d, "l"), target_is_directory=True)
            return True
        except (OSError, NotImplementedError, AttributeError):
            return False


CAN_SYMLINK = _can_symlink()


class ImportReviewResolveBarrierTests(unittest.TestCase):
    """#1501 serializers.py:187 -- resolve() runs only on a path already proven
    lexically under an approved root with no symlink components."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.music = root / "music"
        self.album = self.music / "album"
        self.album.mkdir(parents=True)
        (self.album / "01 - Track.flac").write_bytes(b"x")
        self.outside = root / "outside"
        self.outside.mkdir(parents=True)
        for attr, val in (
            ("MUSIC_ROOT", self.music),
            ("PLAYLIST_DOWNLOAD_ALLOWED_ROOTS", []),
            ("_DOWNLOADS_ROOTS", []),
            ("TORRENT_SOURCE_ROOTS", []),
        ):
            p = mock.patch.object(ser, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def test_out_of_root_is_refused(self):
        resolved, err = ser._resolve_import_review_source_path(
            str(self.outside / "x.flac"), allow_music=True)
        self.assertIsNone(resolved)
        self.assertTrue(err)

    def test_traversal_is_refused(self):
        resolved, err = ser._resolve_import_review_source_path(
            str(self.album) + "/../../outside", allow_music=True)
        self.assertIsNone(resolved)
        self.assertTrue(err)

    def test_in_root_resolves_inside_the_root(self):
        resolved, err = ser._resolve_import_review_source_path(
            str(self.album), allow_music=True, expected_type="dir")
        self.assertIsNone(err, err)
        self.assertIsNotNone(resolved)
        self.assertTrue(ser._path_is_under(resolved, self.music.resolve()))

    @unittest.skipUnless(CAN_SYMLINK, "needs symlink support")
    def test_symlink_component_is_refused_before_resolve(self):
        link = self.music / "link"
        os.symlink(self.outside, link, target_is_directory=True)
        resolved, err = ser._resolve_import_review_source_path(
            str(link / "x.flac"), allow_music=True)
        self.assertIsNone(resolved)
        self.assertEqual(err, "Source path cannot contain symlink components.")


class SymlinkComponentBarrierTests(unittest.TestCase):
    """#1500 app_runtime.py:893 -- the is_symlink() is the detection barrier;
    it only ever walks components under the root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "a" / "b").mkdir(parents=True)

    def test_clean_path_has_no_symlink_component(self):
        self.assertFalse(rt._path_has_symlink_component_under(self.root / "a" / "b", self.root))

    def test_path_outside_root_is_refused(self):
        # relative_to(root) fails -> treated as unsafe (True).
        self.assertTrue(rt._path_has_symlink_component_under(Path(self.tmp.name).parent, self.root))

    @unittest.skipUnless(CAN_SYMLINK, "needs symlink support")
    def test_symlinked_component_is_detected(self):
        target = self.root / "target"
        target.mkdir()
        os.symlink(target, self.root / "a" / "link", target_is_directory=True)
        self.assertTrue(rt._path_has_symlink_component_under(self.root / "a" / "link" / "c", self.root))


class StagedRecoverFileBarrierTests(unittest.TestCase):
    """#1490 recover_service.py:2455 -- resolve() is gated by symlink-chain
    rejection before and recovered-root confinement after."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.music = root / "music"
        self.music.mkdir()
        self.dl = root / "downloads"
        self.recovered = self.dl / "recovered"
        self.recovered.mkdir(parents=True)
        self.outside = root / "outside"
        self.outside.mkdir()
        for attr, val in (("MUSIC_ROOT", self.music),):
            p = mock.patch.object(rs, attr, val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(rs, "validated_downloads_root", return_value=self.dl)
        p.start()
        self.addCleanup(p.stop)

    def _staged(self, base: Path) -> Path:
        f = base / "track.flac"
        f.write_bytes(b"x")
        (base / "track.flac.recover.json").write_text(
            json.dumps({"source_url": "https://example/x"}), encoding="utf-8")
        return f

    def test_valid_recovered_file_is_accepted(self):
        f = self._staged(self.recovered)
        resolved, sidecar, err = rs._validate_staged_recover_file(str(f))
        self.assertEqual(err, "")
        self.assertIsNotNone(resolved)
        self.assertEqual(sidecar.get("source_url"), "https://example/x")

    def test_outside_recovered_root_is_refused(self):
        f = self._staged(self.outside)
        resolved, _sidecar, err = rs._validate_staged_recover_file(str(f))
        self.assertIsNone(resolved)
        self.assertIn("recovered", err)

    @unittest.skipUnless(CAN_SYMLINK, "needs symlink support")
    def test_symlinked_staged_path_is_refused(self):
        real = self._staged(self.outside)
        link = self.recovered / "track.flac"
        os.symlink(real, link)
        resolved, _sidecar, err = rs._validate_staged_recover_file(str(link))
        self.assertIsNone(resolved)
        self.assertIn("symlink", err)


class AppManagedDownloadRootGateTests(unittest.TestCase):
    """#1483 library_service.py:684 -- resolve() feeds a root gate; anything
    outside the validated roots is denied (False) before any ownership proof."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        for attr in ("DOWNLOADS_ALLOWED_ROOTS", "PLAYLIST_DOWNLOAD_ALLOWED_ROOTS"):
            p = mock.patch.object(ls, attr, [])
            p.start()
            self.addCleanup(p.stop)

    def test_path_outside_all_validated_roots_is_not_app_managed(self):
        self.assertFalse(ls._app_managed_download_path(self.root / "whatever"))
        self.assertFalse(ls._app_managed_download_path(self.root / ".." / "escape"))


class PendingReviewKeyBarrierTests(unittest.TestCase):
    """#1482 pending_review_store.py:965 -- resolve() output is only a
    comparison key; no filesystem access follows it."""

    def test_key_is_normalized_and_forward_slashed(self):
        key = prs._pending_review_path_key("/a/b/../b/album/")
        self.assertFalse(key.endswith("/"))
        self.assertNotIn("..", key)
        self.assertNotIn("\\", key)

    def test_overlap_matches_only_on_folder_boundaries(self):
        a = prs._pending_review_path_key("/music/album")
        sibling = prs._pending_review_path_key("/music/album-2")
        child = prs._pending_review_path_key("/music/album/disc1")
        self.assertTrue(prs._pending_review_keys_overlap(a, a))
        self.assertTrue(prs._pending_review_keys_overlap(a, child))
        self.assertFalse(prs._pending_review_keys_overlap(a, sibling))


if __name__ == "__main__":
    unittest.main()
