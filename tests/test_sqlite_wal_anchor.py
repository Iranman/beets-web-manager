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


if __name__ == "__main__":
    unittest.main()
