"""QA for #939: a job whose first durable "running" record cannot be written
never runs its function, and nothing that waits for the function to clean up
is left holding a reservation."""
import itertools
import json
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from job_engine import JobStartNotRecordedError, JobStore, PythonJob
from tests import test_job_cancel_outcome as _tco
from tests.test_staging_mutation_hardening import _RouteEnv


def _wait(job, timeout=5.0):
    deadline = time.time() + timeout
    while job.status == "running" and time.time() < deadline:
        time.sleep(0.01)


def _refused_start(store, *args, **kwargs):
    """start_python refuses synchronously (#939); return the refused job."""
    before = {j.job_id for j in store.all()}
    with unittest.TestCase().assertRaises(JobStartNotRecordedError):
        store.start_python(*args, **kwargs)
    (job,) = [j for j in store.all() if j.job_id not in before]
    return job


def _fail_running_writes(real=JobStore._write):
    """A store whose "running" writes fail and every other write lands."""
    def write(store_self, job):
        if job.status == "running":
            raise OSError("disk full")
        real(store_self, job)
    return mock.patch.object(JobStore, "_write", write)


class EngineTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "jobs"

    def test_disk_shows_failed_never_running(self):
        store = JobStore(self.dir)
        self.addCleanup(store.close)
        calls = []
        with _fail_running_writes():
            job = _refused_start(store, lambda log: calls.append(1), label="x")
            _wait(job)
            store.close()
        self.assertEqual(calls, [])
        rec = json.loads((self.dir / f"{job.job_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["state"]["error_code"], "start_not_recorded")
        api = job.to_dict()
        self.assertEqual((api["status"], api["returncode"]), ("failed", 1))
        # Not recovered as interrupted on restart: nothing claims it ran.
        again = JobStore(self.dir)
        self.addCleanup(again.close)
        self.assertEqual(again.get(job.job_id).status, "failed")
        self.assertEqual(again.recovered, [])

    def test_no_persistence_store_unchanged(self):
        for store in (JobStore(), None):
            calls = []
            job = (store.start_python(lambda log: calls.append(1)) if store
                   else PythonJob("j", lambda log: calls.append(1)))
            _wait(job)
            self.assertEqual((calls, job.status), ([1], "success"))


class TransactionRefusedTests(_RouteEnv):
    """A hook-created transaction of a refused job settles Failed, not Running."""
    _hooked = _tco.TransactionOutcomeTests._hooked
    _tx_settled = _tco.TransactionOutcomeTests._tx_settled

    def test_refused_job_transaction_is_failed(self):
        store_jobs = self._hooked()
        calls = []
        with _fail_running_writes():
            job = _refused_start(store_jobs, lambda log: calls.append(1), label="Import: album",
                                 metadata={"transaction": {"operation_type": "Import"}})
            _wait(job)
            self.assertTrue(self._tx_settled(job))
        self.assertEqual(calls, [])
        tx = self.store.get(job.metadata["transaction_id"])
        self.assertEqual((job.status, tx["status"]), ("failed", "Failed"))


class AiBatchRefusedStartTests(unittest.TestCase):
    """The batch worker's own finally releases its registry entry; a refused
    job never runs it, so the entry must still be released."""
    def setUp(self):
        import tempfile
        import app as app_module
        import backend.ai_service as ai
        import routes_import as ri
        self.ai, self.ri = ai, ri
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.store = JobStore(Path(tmp.name) / "jobs")
        self.addCleanup(self.store.close)
        for target, name, kw in (
            (ri, "jobs", {"new": self.store}),
            (ri, "_resolve_import_scan_root", {"side_effect": lambda p: (Path(p), None)}),
            (ri, "_ai_batch_commit", {}),
            (ri, "_ai_batch_persist_job_association", {}),
            (ri, "_ai_batch_load_state", {"return_value": None}),
            (ri, "_ai_batch_public_state", {"return_value": {}}),
            (ri._acquisition_service, "qbit_import_filter", {"return_value": None}),
        ):
            p = mock.patch.object(target, name, **kw)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._forget)
        ctx = app_module.app.test_request_context()
        ctx.push()
        self.addCleanup(ctx.pop)

    def _forget(self):
        with self.ai._ai_batch_worker_lock:
            for b in ("qa", "qb"):
                self.ai._ai_batch_active_workers.pop(b, None)
            self.ai._ai_batch_qbit_slot.clear()

    def start(self, batch_id):
        with mock.patch.object(self.ri.uuid, "uuid4", return_value=types.SimpleNamespace(hex=batch_id)):
            out = self.ri._start_ai_batch_job("/downloads", source="qbittorrent")
        resp, code = out if isinstance(out, tuple) else (out, out.status_code)
        return code, resp.get_json()

    def test_refused_batch_job_releases_its_worker_registration(self):
        with _fail_running_writes():
            # The start is refused before any worker exists (#939).
            with self.assertRaises(JobStartNotRecordedError):
                self.start("qa")
            (job,) = self.store.all()
            _wait(job)
            self.assertEqual(job.status, "failed")
            deadline = time.time() + 2
            while "qa" in self.ai._ai_batch_active_workers and time.time() < deadline:
                time.sleep(0.01)
        self.assertNotIn("qa", self.ai._ai_batch_active_workers)
        code, body = self.start("qb")  # the qBittorrent slot is free again
        self.assertNotEqual(code, 409, body)


if __name__ == "__main__":
    unittest.main()
