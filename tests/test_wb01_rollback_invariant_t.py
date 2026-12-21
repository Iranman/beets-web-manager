"""#893 external review: invariant T for import rollback and undo.

Every import rollback and undo has an idempotent outcome that cannot be
raced (F2), survives a restart (F3), moves files through pinned directory
descriptors (F4), and leaves resumable state when it fails part-way (F1).
"""

import threading
import unittest

from flask import Flask

import beetsplug.webmanager.operations as ops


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


if __name__ == "__main__":
    unittest.main()
