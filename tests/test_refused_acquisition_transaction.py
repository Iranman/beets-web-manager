"""A download refused before anything happened (Lidarr already has the files,
a review or staging copy exists) is not a failed library change: its job's
transaction ends Cancelled with a "Not started" note, never Failed (v0.32.0
production: txn_1798737725 was an empty Failed Import for 112 "Forever")."""

import time
import unittest
from unittest import mock

from job_engine import JobStore
from tests.test_staging_mutation_hardening import _RouteEnv


class RefusedAcquisitionTransactionTests(_RouteEnv):
    def _run(self, body):
        import backend.transaction_service as ts
        store_jobs = JobStore(self.data / "jobs")
        for p in (mock.patch.object(ts, "jobs", store_jobs), mock.patch.object(ts, "transactions", self.store)):
            p.start()
            self.addCleanup(p.stop)
        ts._install_transaction_job_hooks()
        self.addCleanup(store_jobs.close)
        from backend.acquisition_service import _with_failure_contract
        job = store_jobs.start_python(_with_failure_contract(body), label="Soulseek Import: 112 – Forever",
                                      metadata={"type": "download-import", "mutating": True})
        deadline = time.time() + 5
        while time.time() < deadline:
            tx = self.store.get(job.metadata["transaction_id"])
            if tx["status"] != "Running" and job.status != "running":
                return job, tx
            time.sleep(0.01)
        self.fail("transaction never settled")

    def test_refused_download_is_not_a_failed_change(self):
        from backend.acquisition_service import DownloadRefused

        def body(log, cancel=None, update_state=None):
            raise DownloadRefused("lidarr_has_files", "Lidarr album 2832 already has every wanted recording "
                                                      "on disk; nothing was downloaded.")
        job, tx = self._run(body)
        self.assertEqual(job.status, "failed")  # the job still reports the refusal
        self.assertEqual(tx["operation_type"], "Import")
        self.assertEqual(tx["status"], "Cancelled")
        logs = tx.get("logs") or []
        self.assertTrue(any(line.startswith("Not started: Lidarr album 2832") and "Nothing in the library" in line
                            for line in logs), logs)

    def test_refusal_after_a_mutation_started_stays_failed(self):
        from backend.acquisition_service import DownloadRefused

        def body(log, cancel=None, update_state=None):
            update_state(mutation_started=True)
            raise DownloadRefused("lidarr_has_files")
        _job, tx = self._run(body)
        self.assertEqual(tx["status"], "Failed")

    def test_other_errors_stay_failed(self):
        def body(log, cancel=None, update_state=None):
            raise RuntimeError("slskd GET /searches timed out")
        _job, tx = self._run(body)
        self.assertEqual(tx["status"], "Failed")


if __name__ == "__main__":
    unittest.main()
