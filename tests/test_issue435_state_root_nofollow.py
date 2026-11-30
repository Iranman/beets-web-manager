"""Issue #435: state-file writes/reads must not follow a symlink planted
inside the state roots (pre-existing, found in #423 QA).

Two gaps covered here (one per TestCase):

1. ``TransactionStore._read``/``_write`` followed a symlink at the record LEAF
   (``_path`` only realpaths the store ROOT). _read now opens O_NOFOLLOW and
   _write refuses a symlinked leaf -- both fail closed.
2. ``_trusted_stored_review_path`` rejected an entry stored through a SYMLINKED
   configured root (lexical vs resolved mismatch), making it undeletable; it
   now compares RESOLVED paths on both sides.

The third gap -- the ``_playlist_atomic_json_replace`` parent-dir check-then-use
race -- is intentionally DEFERRED to a follow-up: a correct dir_fd/openat pin
plus its race test must be authored and validated on Linux (os.supports_dir_fd
is empty on the Windows dev host, so the mechanism and its test cannot be
exercised here).

Symlink creation needs privilege on Windows and O_NOFOLLOW is POSIX-only, so
the symlinked-leaf cases skip there and run on Linux CI.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.transaction_engine as te
import backend.pending_review_store as prs

_CAN_SYMLINK = bool(getattr(os, "O_NOFOLLOW", 0)) and os.name != "nt"


class TransactionLeafNoFollowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = te.TransactionStore(self._tmp.name)

    @unittest.skipUnless(_CAN_SYMLINK, "needs symlink + O_NOFOLLOW support")
    def test_read_fails_closed_on_symlinked_leaf(self):
        tx = self.store.create(operation_type="Repair")
        tid = tx["id"]
        path = self.store._path(tid)
        # A valid JSON file elsewhere; the leaf becomes a symlink to it.
        decoy = Path(self._tmp.name) / "decoy.json"
        decoy.write_text(json.dumps({"id": tid, "leaked": True}), encoding="utf-8")
        path.unlink()
        os.symlink(decoy, path)
        with self.assertRaises(KeyError):
            self.store.get(tid)  # -> _read; must not follow into decoy

    @unittest.skipUnless(_CAN_SYMLINK, "needs symlink + O_NOFOLLOW support")
    def test_write_refuses_symlinked_leaf_and_leaves_target_untouched(self):
        tx = self.store.create(operation_type="Repair")
        tid = tx["id"]
        path = self.store._path(tid)
        victim = Path(self._tmp.name) / "victim.json"
        victim.write_text("KEEP", encoding="utf-8")
        path.unlink()
        os.symlink(victim, path)
        with self.assertRaises(ValueError):
            self.store._write({**tx, "id": tid})
        # The symlink target was never written through.
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP")

    def test_normal_roundtrip_still_works(self):
        tx = self.store.create(operation_type="Repair", summary="hello")
        got = self.store.get(tx["id"])
        self.assertEqual(got["summary"], "hello")
        self.store.update(tx["id"], summary="world")
        self.assertEqual(self.store.get(tx["id"])["summary"], "world")


class TrustedStoredReviewPathSymlinkedRootTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        # Roots come back already resolved from _import_review_cleanup_roots.
        self.real_root = self.root / "real" / "review"
        self.real_root.mkdir(parents=True)
        p1 = mock.patch.object(prs._serializers, "_import_review_cleanup_roots",
                               lambda **k: [self.real_root])
        p2 = mock.patch.object(prs, "MUSIC_ROOT", self.root / "music")
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)

    @unittest.skipUnless(_CAN_SYMLINK, "needs symlink support")
    def test_entry_under_symlinked_root_is_trusted(self):
        link_root = self.root / "link"
        os.symlink(self.real_root, link_root)
        stored = str(link_root / "Artist - Album")
        (self.real_root / "Artist - Album").mkdir()
        # Before #435 this returned None (lexical path not under resolved root),
        # so the entry could not be deleted.
        self.assertEqual(prs._trusted_stored_review_path(stored), os.path.normpath(stored))

    def test_entry_outside_roots_still_rejected(self):
        self.assertIsNone(prs._trusted_stored_review_path(str(self.root / "elsewhere" / "x")))

    def test_root_itself_still_rejected(self):
        self.assertIsNone(prs._trusted_stored_review_path(str(self.real_root)))


if __name__ == "__main__":
    unittest.main()
