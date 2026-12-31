"""The web-manager-data SQLite stores must not create/unlink -wal/-shm per call.

SQLite deletes a WAL database's -wal and -shm files when its last connection
closes. Both stores open a connection per call, so without a held connection
every read churned the store directory and broke the production backup
(``tar: ./ai_batch_jobs: file changed as we read it``).
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from backend.ai_batch_state_store import AiBatchStateStore
from backend.recovery_carrier import RecoveryCarrierStore


def _snapshot(directory: Path):
    return sorted((e.name, e.inode()) for e in os.scandir(directory))


class _WalAnchorCases:
    def make_store(self, db_path: Path):  # pragma: no cover - overridden
        raise NotImplementedError

    def read(self, store):  # pragma: no cover - overridden
        raise NotImplementedError

    def write(self, store, i: int):  # pragma: no cover - overridden
        raise NotImplementedError

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.store = self.make_store(self.dir / "state.db")
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.store.close)

    def test_repeated_reads_leave_directory_unchanged(self):
        self.write(self.store, 0)
        self.read(self.store)
        before = _snapshot(self.dir)
        self.assertIn("state.db-wal", dict(before))
        for _ in range(50):
            self.read(self.store)
            self.assertEqual(_snapshot(self.dir), before)

    def test_concurrent_readers_and_writers(self):
        self.write(self.store, 0)
        errors = []

        def reader():
            try:
                for _ in range(40):
                    self.read(self.store)
            except Exception as ex:  # surfaced below
                errors.append(ex)

        def writer(base):
            try:
                for i in range(20):
                    self.write(self.store, base + i)
            except Exception as ex:
                errors.append(ex)

        threads = [threading.Thread(target=reader) for _ in range(4)]
        threads += [threading.Thread(target=writer, args=(b,)) for b in (100, 200)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        # Durable: a fresh store on the same file sees every write.
        other = self.make_store(self.dir / "state.db")
        self.addCleanup(other.close)
        self.assert_all_written(other)


class AiBatchStateStoreWalAnchorTest(_WalAnchorCases, unittest.TestCase):
    def make_store(self, db_path):
        return AiBatchStateStore(db_path)

    def read(self, store):
        store.load_suggestions_cache()

    def write(self, store, i):
        store.save_batch_state({"batch_job_id": f"b{i}", "status": "queued"})

    def assert_all_written(self, store):
        ids = {s["batch_job_id"] for s in store.list_batch_states()}
        self.assertTrue({f"b{i}" for i in (0, *range(100, 120), *range(200, 220))} <= ids)


class RecoveryCarrierStoreWalAnchorTest(_WalAnchorCases, unittest.TestCase):
    def make_store(self, db_path):
        return RecoveryCarrierStore(db_path)

    def read(self, store):
        store.get("c0")

    def write(self, store, i):
        store.upsert(f"c{i}", {"state": "created"}, {})

    def assert_all_written(self, store):
        for i in (0, *range(100, 120), *range(200, 220)):
            self.assertIsNotNone(store.get(f"c{i}"))


class ServiceEntryPointsTest(unittest.TestCase):
    """Drive the real entry points that run without a user action -- the
    Jobs list / Now Working bar poll (routes_jobs._present_job_row ->
    _ai_batch_find_state), Library > Missing IDs, review-queue prune
    (_record_ai_review_decision), batch writes, and the recovery advancer's
    scheduled sweep -- through the process-wide store registries."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self.ai_dir = root / "ai_batch_jobs"
        self.rc_dir = root / "recovery_carriers"
        env = mock.patch.dict(os.environ, {
            "AI_BATCH_STATE_DIR": str(self.ai_dir),
            "RECOVERY_CARRIER_STATE_DIR": str(self.rc_dir),
            "RECOVERY_ADVANCE_CACHE_DIR": str(root / "advance_cache"),
        })
        env.start()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(env.stop)
        self.addCleanup(self._drop_stores)

    def _drop_stores(self):
        from backend import ai_batch_state_service as abs_
        from backend import recovery_carrier as rc
        prefix = os.path.normpath(self._tmp.name)
        for registry in (abs_._ai_batch_store_registry, rc._store_registry):
            for key in [k for k in registry if k.startswith(prefix)]:
                registry.pop(key).close()

    def test_background_and_polling_paths_leave_ai_batch_dir_unchanged(self):
        from backend import ai_batch_state_service as abs_
        from backend import ai_service
        from backend.pending_review_store import _record_ai_review_decision
        import routes_jobs

        abs_._ai_batch_write_state({"batch_job_id": "b1", "status": "running"})
        job = mock.Mock()
        job.to_dict.return_value = {"job_id": "j1", "status": "running",
                                    "metadata": {"type": "ai-batch-import", "batch_job_id": "b1"}}
        routes_jobs._present_job_row(job)
        before = _snapshot(self.ai_dir)
        self.assertIn("ai_batch_state.db-wal", dict(before))
        for i in range(20):
            routes_jobs._present_job_row(job)
            ai_service._ai_batch_latest_state()
            abs_._load_album_mb_suggestions()
            _record_ai_review_decision("auto_resolved", f"/x/{i}", {}, {})
            abs_._ai_batch_write_state({"batch_job_id": f"w{i}", "status": "queued"})
            self.assertEqual(_snapshot(self.ai_dir), before)

    def test_recovery_advancer_sweep_leaves_carrier_dir_unchanged(self):
        from backend import recovery_carrier as rc
        from backend import recovery_service

        rc.get_carrier("none")  # opens the store, as startup / the first sweep does
        recovery_service.run_advance_sweep(log=[], trigger="scheduled")
        before = _snapshot(self.rc_dir)
        self.assertIn("recovery_carriers.db-wal", dict(before))
        for _ in range(10):
            recovery_service.run_advance_sweep(log=[], trigger="scheduled")
            rc.list_carriers_by_state(["created", "review_required"])
            self.assertEqual(_snapshot(self.rc_dir), before)


if __name__ == "__main__":
    unittest.main()
