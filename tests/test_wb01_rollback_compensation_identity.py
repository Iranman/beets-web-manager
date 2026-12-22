"""Release train 1, QA_INSTALL review A: an import rollback's compensation
counts a path as restored only when it moved the quarantined file back.
Another writer's file at an original path keeps the import's file in
quarantine, gets no re-added row, and leaves the record incomplete.
Linux only: the moves need dir_fd."""

import os
from pathlib import Path
from unittest import mock

import beetsplug.webmanager.restore_ops as restore_ops
from tests.test_arch004_023_real_restore import _sha
from tests.test_wb01_rollback_invariant_t import _RollbackBase


class CompetingFileBeforeCompensationTests(_RollbackBase):
    def _rollback_with_competitor(self, album, target):
        def competitor_then_fail(*_a, **_k):
            Path(target).write_bytes(b"another writer's file")
            raise OSError("disk")

        with mock.patch.object(restore_ops, "_prune_empty_dirs", side_effect=competitor_then_fail):
            return self._post("/webmanager/import/rollback", self._payload(album))

    def _check(self, res, kept_quarantined, target):
        body = res.get_json()
        self.assertEqual((res.status_code, body.get("error_code")), (500, "ROLLBACK_FAILED"), body)
        self.assertNotIn("nothing was changed", body["error"])
        self.assertIn(target, body["error"])
        self.assertEqual(Path(target).read_bytes(), b"another writer's file")
        qid = next(n for n in os.listdir(self.quarantine) if restore_ops._manifest_dir(n))
        manifest = self._read_manifest(qid)
        self.assertEqual(manifest["status"], "incomplete")
        self.assertTrue(os.path.isfile(kept_quarantined))
        return qid, manifest

    def test_a_competing_track_keeps_the_original_in_quarantine_and_its_row_removed(self):
        album, paths, _art = self._album_with_art(folder="Rival/Album", count=2)
        shas = [_sha(p) for p in paths]
        ids = {os.fsdecode(i.path): i.id for i in album.items()}
        res = self._rollback_with_competitor(album, paths[0])
        qid = next(n for n in os.listdir(self.quarantine) if restore_ops._manifest_dir(n))
        contested = next(r for r in self._read_manifest(qid)["items"] if r["original_path"] == paths[0])
        self._check(res, contested["quarantine_path"], paths[0])
        # The quarantined copy of the contested track is the import's file.
        self.assertEqual(_sha(contested["quarantine_path"]), shas[0])
        self.assertTrue(contested.get("restore_conflict"))
        # No library row points at the other writer's file.
        self.assertIsNone(self.lib.get_item(ids[paths[0]]))
        self.assertFalse([i for i in self.lib.items() if os.fsdecode(i.path) == paths[0]])
        # The uncontested track was put back with its row.
        self.assertEqual(_sha(paths[1]), shas[1])
        self.assertIsNotNone(self.lib.get_item(ids[paths[1]]))
        # Recovery refuses to clobber the other writer's file.
        undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        self.assertEqual((undo.status_code, undo.get_json()["error_code"]), (409, "ORIGINAL_PATH_OCCUPIED"))
        self.assertEqual(Path(paths[0]).read_bytes(), b"another writer's file")

    def test_undo_finishes_once_the_other_writer_moves_its_file_away(self):
        # QA: the incomplete record is recoverable, not just refused.
        album, paths, _art = self._album_with_art(folder="RivalGone/Album", count=2)
        shas = [_sha(p) for p in paths]
        ids = {os.fsdecode(i.path): i.id for i in album.items()}
        self._rollback_with_competitor(album, paths[0])
        qid = next(n for n in os.listdir(self.quarantine) if restore_ops._manifest_dir(n))
        os.remove(paths[0])
        undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        self.assertEqual(undo.status_code, 200, undo.get_json())
        self.assertEqual([_sha(p) for p in paths], shas)
        for p in paths:
            self.assertEqual([os.fsdecode(i.path) for i in self.lib.items() if os.fsdecode(i.path) == p], [p])
        self.assertIsNotNone(self.lib.get_item(ids[paths[1]]))

    def test_a_competing_cover_keeps_the_cover_in_quarantine(self):
        album, _paths, art = self._album_with_art(folder="RivalArt/Album", count=1)
        art_sha = _sha(art)
        res = self._rollback_with_competitor(album, art)
        qid = next(n for n in os.listdir(self.quarantine) if restore_ops._manifest_dir(n))
        q_art = self._read_manifest(qid)["art"]["quarantine_path"]
        _qid, manifest = self._check(res, q_art, art)
        self.assertEqual(_sha(q_art), art_sha)
        self.assertTrue(manifest["art"].get("restore_conflict"))
