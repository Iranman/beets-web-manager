"""#893 external review: invariant T for import rollback and undo.

Every import rollback and undo has an idempotent outcome that cannot be
raced (F2), survives a restart (F3), moves files through pinned directory
descriptors (F4), and leaves resumable state when it fails part-way (F1).
"""

import os
import threading
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask

import backend.composite_workflows as cw
import beetsplug.webmanager.operations as ops
import beetsplug.webmanager.restore_ops as restore_ops
from tests.test_arch004_023_real_restore import RealRestoreBase, _image, _sha
from tests.test_wb01_import_transaction_audit import REL, _RealErrorsBridge


class ReserveRaceTests(unittest.TestCase):
    """Review F2: looking up and reserving a key is one step, and a request
    forgets only its own reservation."""

    def setUp(self):
        self.app = Flask(__name__)
        self.addCleanup(ops._operations.clear)
        ops._operations.clear()

    def _precheck(self, key):
        with self.app.test_request_context(headers={"Idempotency-Key": key}):
            op_id, _fp, early, token = ops._idempotency_precheck("import_rollback", {"a": 1}, with_token=True)
            return op_id, (None if early is None else early[1]), token

    def test_a_duplicate_never_runs_when_the_first_request_forgets_its_key(self):
        _op, early, first = self._precheck("k1")
        self.assertIsNone(early)
        orig = ops.get_operation

        def forget_in_between(op_id):
            ops.forget_operation(op_id, first)  # the first request refused just now
            return orig(op_id)

        ops.get_operation = forget_in_between
        try:
            _op, early, token = self._precheck("k1")
        finally:
            ops.get_operation = orig
        # The duplicate saw a running reservation: it waits (202), it never runs.
        self.assertEqual((early, token), (202, None))

    def test_a_stale_forget_never_removes_a_later_reservation(self):
        _op, _early, first = self._precheck("k2")
        ops.forget_operation("k2", first)
        _op, early, third = self._precheck("k2")
        self.assertIsNone(early)
        ops.forget_operation("k2", first)  # a late, stale forget
        self.assertEqual(ops.get_operation("k2")["status"], "running")
        ops.forget_operation("k2", third)
        self.assertIsNone(ops.get_operation("k2"))

    def test_three_concurrent_requests_run_once(self):
        gate, results = threading.Barrier(3), []

        def worker():
            gate.wait()
            results.append(self._precheck("k3"))

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(10)
        self.assertEqual(len([r for r in results if r[1] is None]), 1)
        self.assertEqual(sorted(r[1] for r in results if r[1] is not None), [202, 202])


class _RollbackBase(RealRestoreBase):
    def _album_with_art(self, folder="Artist/Album", count=2):
        album, paths = self._add_wav_album(count=count, folder=folder)
        art = os.path.join(self.music, folder, "cover.jpg")
        Path(art).write_bytes(_image())
        album.artpath = art
        album.store()
        self.lib._connection().commit()
        return album, paths, art

    def _payload(self, album):
        return {"album_id": album.id, "item_ids": sorted(i.id for i in album.items()), "move_files": True}

    def _restart(self, *, drop_registry=False):
        """Beets restarts (the in-memory registry is gone); with
        ``drop_registry`` the saved registry has expired too."""
        ops._operations.clear()
        if drop_registry and ops._durable_file and os.path.exists(ops._durable_file):
            os.remove(ops._durable_file)
        ops._durable_file = None


class DurableOutcomeTests(_RollbackBase):
    """Review F3: a replayed key returns the recorded outcome after a restart
    and after the registry entry expired, and never runs again."""

    def test_a_success_replays_after_restart_even_when_the_ids_are_reused(self):
        album, _paths, _art = self._album_with_art(folder="Old/Album", count=2)
        payload = self._payload(album)
        first = self._post("/webmanager/import/rollback", payload, key="txn_1_aaaaaaaaaaaa:rollback")
        self.assertEqual(first.status_code, 200, first.get_json())
        for drop in (False, True):
            with self.subTest(registry_expired=drop):
                self._restart(drop_registry=drop)
                if not drop:
                    new, new_paths = self._add_wav_album(count=2, folder="New/Album")
                    # Beets reuses the highest freed ids: the new import now
                    # has the old album's and items' ids.
                    self.assertEqual(self._payload(new), payload)
                again = self._post("/webmanager/import/rollback", payload, key="txn_1_aaaaaaaaaaaa:rollback")
                self.assertEqual(again.status_code, 200, again.get_json())
                self.assertEqual(again.get_json()["result"]["quarantine_id"], first.get_json()["quarantine_id"])
                self.assertIsNotNone(self.lib.get_album(new.id))
                self.assertTrue(all(os.path.isfile(p) for p in new_paths))

    def test_a_partial_failure_replays_after_restart_and_changes_nothing(self):
        album, paths, _art = self._album_with_art(folder="Part/Album", count=1)
        payload = self._payload(album)
        with mock.patch.object(restore_ops, "_prune_empty_dirs", side_effect=OSError("disk")), \
                mock.patch.object(restore_ops, "_restore_album_row", side_effect=OSError("db")):
            first = self._post("/webmanager/import/rollback", payload, key="txn_2_bbbbbbbbbbbb:rollback")
        self.assertEqual((first.status_code, first.get_json()["error_code"]), (500, "ROLLBACK_FAILED"))
        state = (self.lib.get_album(album.id) is None, os.path.exists(paths[0]))
        for drop in (False, True):
            with self.subTest(registry_expired=drop):
                self._restart(drop_registry=drop)
                again = self._post("/webmanager/import/rollback", payload, key="txn_2_bbbbbbbbbbbb:rollback")
                self.assertEqual((again.status_code, again.get_json()["error_code"]), (500, "ROLLBACK_FAILED"))
                self.assertEqual((self.lib.get_album(album.id) is None, os.path.exists(paths[0])), state)


class NothingChangedTests(_RollbackBase):
    """QA F2: a rollback that changed nothing, or put everything back, is a
    refusal: the key is forgotten and the transaction keeps its status."""

    def _tx(self, album):
        self.adapter = _RealErrorsBridge(self.client)
        return self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "mb_albumid": REL,
            "engine_result": {"album_id": album.id, "item_ids": sorted(i.id for i in album.items()),
                              "move_files": True}})["id"]

    def _check_refused_then_retry(self, album, paths, tid, code, patcher):
        with patcher:
            res = cw.rollback_import_folder(tid, adapter=self.adapter, store=self.store)
        self.assertEqual((res.get("code"), res.get("refusal_code")), ("rollback_refused", code), res)
        tx = self.store.get(tid)
        self.assertEqual(tx["status"], "Completed")
        self.assertTrue(any(code in line for line in tx["logs"]), tx["logs"])
        self.assertIsNotNone(self.lib.get_album(album.id))
        self.assertTrue(all(os.path.isfile(p) for p in paths))
        again = cw.rollback_import_folder(tid, adapter=self.adapter, store=self.store)
        self.assertTrue(again["ok"], again)
        self.assertEqual(self.store.get(tid)["status"], "Rolled Back")

    def test_an_io_error_in_the_in_lock_hash_check_changes_nothing(self):
        album, paths, _art = self._album_with_art(folder="Hash/Album", count=1)
        real, calls = restore_ops._sha256_file, []

        def second_fails(path):
            calls.append(path)
            if len(calls) == 3:  # item and cover before the lock, then the item under it
                raise OSError("read error")
            return real(path)

        self._check_refused_then_retry(album, paths, self._tx(album), "ROLLBACK_NOT_STARTED",
                                       mock.patch.object(restore_ops, "_sha256_file", side_effect=second_fails))

    def test_a_prepare_failure_changes_nothing(self):
        album, paths, _art = self._album_with_art(folder="Prep/Album", count=1)
        self._check_refused_then_retry(album, paths, self._tx(album), "ROLLBACK_NOT_STARTED",
                                       mock.patch.object(restore_ops, "_sha256_file",
                                                         side_effect=OSError("read error")))

    def test_a_fully_compensated_failure_changes_nothing(self):
        album, paths, art = self._album_with_art(folder="Comp/Album", count=2)
        art_sha = _sha(art)
        self._check_refused_then_retry(album, paths, self._tx(album), "ROLLBACK_COMPENSATED",
                                       mock.patch.object(restore_ops, "_prune_empty_dirs",
                                                         side_effect=OSError("disk")))
        self.assertIsNone(self.lib.get_album(album.id))  # the retry rolled it back
        del art_sha


class PreviewMatchesApplyTests(_RollbackBase):
    """QA F5: the preview gives the refusal the rollback gives, in the same
    order of checks."""

    def _tx(self, album_id, item_ids):
        self.adapter = _RealErrorsBridge(self.client)
        return self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "mb_albumid": REL,
            "engine_result": {"album_id": album_id, "item_ids": item_ids, "move_files": True}})["id"]

    def _both(self, tid):
        preview = cw.preview_import_rollback(tid, adapter=self.adapter, store=self.store)
        applied = cw.rollback_import_folder(tid, adapter=self.adapter, store=self.store)
        return preview["refusal_code"], applied.get("refusal_code")

    def test_an_extra_track_in_the_album(self):
        album, _paths = self._add_wav_album(count=2, folder="Extra/Album")
        ids = sorted(i.id for i in album.items())
        tid = self._tx(album.id, ids[:1])  # the import added one; the album now holds two
        self.assertEqual(self._both(tid), ("ALBUM_MEMBERSHIP_CHANGED", "ALBUM_MEMBERSHIP_CHANGED"))

    def test_a_recorded_track_left_the_library(self):
        album, _paths = self._add_wav_album(count=2, folder="Gone/Album")
        ids = sorted(i.id for i in album.items())
        self.lib.get_item(ids[1]).remove(delete=False, with_album=False)
        self.lib._connection().commit()
        tid = self._tx(album.id, ids)
        self.assertEqual(self._both(tid), ("ITEM_NOT_FOUND", "ITEM_NOT_FOUND"))

    def test_a_recorded_track_moved_to_another_album(self):
        album, _paths = self._add_wav_album(count=2, folder="Moved/Album")
        other, _ = self._add_wav_album(count=1, folder="Moved/Other")
        ids = sorted(i.id for i in album.items())
        item = self.lib.get_item(ids[1])
        item.album_id = other.id
        item.store()
        self.lib._connection().commit()
        tid = self._tx(album.id, ids)
        self.assertEqual(self._both(tid), ("ITEM_NOT_IN_ALBUM", "ITEM_NOT_IN_ALBUM"))


if __name__ == "__main__":
    unittest.main()
