"""Owner decision 2026-12-28: after a CANCELLED Clean All the next start is a
choice. A plain start never silently resumes the cancelled run (nor redoes its
finished steps): it is refused with 409 ``cancelled_checkpoint``, and only
``{"resume": true}`` or ``{"force_fresh": true}`` starts anything. Failed or
interrupted checkpoints still resume on a plain start (D15). Every start
records who sent it in ``metadata.started_by``, without a credential.
"""

import threading
import time
import unittest
from unittest import mock

from job_engine import JobStore
from tests.test_staging_mutation_hardening import _RouteEnv


def _wait(pred, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not pred():
        time.sleep(0.01)
    return pred()


def _checkpoint(status):
    done = ("library_health", "missing_files", "root_folder_repair", "artist_alias")
    tasks = [{"id": t, "label": t.replace("_", " ").title(), "status": "complete"} for t in done]
    tasks.append({"id": "artist_folder_merge", "label": "Artist Folder Merge", "status": "skipped"})
    tasks.append({"id": "release_group_merge", "label": "Release Group Merge", "status": "failed"})
    return {"last_run": {"status": status, "tasks": tasks, "updated_at": 1798434187.0,
                         "next_task": "release_group_merge"},
            **{t: {"ok": True} for t in done}}


class ResumeChoiceTests(_RouteEnv):
    def setUp(self):
        super().setUp()
        import routes_maintenance as rm
        self.rm = rm
        self.jobs = JobStore()
        self.addCleanup(self.jobs.close)
        self.report = {}
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        for p in (mock.patch.object(rm, "jobs", self.jobs),
                  mock.patch.object(rm, "_maintenance_running_job", return_value=None),
                  mock.patch.object(rm, "_maintenance_load_last_report", side_effect=lambda: self.report),
                  mock.patch.object(rm, "_clean_all_execute", side_effect=lambda run: self.release.wait(5) and {"ok": True})):
            p.start()
            self.addCleanup(p.stop)

    def _start(self, body=None, headers=None):
        return self.client.post("/api/jobs/maintenance-runner", json=body or {}, headers=headers or {})

    def _finish(self, resp):
        job = self.jobs.get(resp.get_json()["job_id"])
        self.release.set()
        self.assertTrue(_wait(lambda: job.status != "running"))
        return job

    def test_plain_start_after_a_cancel_is_refused_and_starts_nothing(self):
        self.report = _checkpoint("cancelled")
        resp = self._start()
        self.assertEqual(resp.status_code, 409)
        body = resp.get_json()
        self.assertEqual(body["code"], "cancelled_checkpoint")
        self.assertEqual(body["resume"]["previous_status"], "cancelled")
        self.assertEqual(body["resume"]["next_task"], "release_group_merge")
        self.assertEqual(self.jobs.all(), [])  # nothing started, nothing recorded

    def test_explicit_resume_of_a_cancelled_run(self):
        self.report = _checkpoint("cancelled")
        resp = self._start({"resume": True})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual((resp.get_json()["resumed"], resp.get_json()["start_mode"]), (True, "resume-cancelled"))
        job = self._finish(resp)
        self.assertEqual(job.metadata["started_by"]["start_mode"], "resume-cancelled")

    def test_start_fresh_after_a_cancel(self):
        self.report = _checkpoint("cancelled")
        resp = self._start({"force_fresh": True})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual((resp.get_json()["resumed"], resp.get_json()["start_mode"]), (False, "fresh"))
        self._finish(resp)

    def test_failed_checkpoint_still_resumes_on_a_plain_start(self):  # D15 unchanged
        self.report = _checkpoint("failed")
        resp = self._start()
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual((resp.get_json()["resumed"], resp.get_json()["start_mode"]), (True, "resume"))
        self._finish(resp)

    def test_resume_with_no_checkpoint_left_is_refused(self):
        self.report = {}
        resp = self._start({"resume": True})
        self.assertEqual((resp.status_code, resp.get_json()["code"]), (409, "nothing_to_resume"))
        self.assertEqual(self.jobs.all(), [])

    def test_started_by_records_the_client_without_a_credential(self):
        token = "t" * 48
        resp = self._start(headers={"Authorization": f"Bearer {token}", "User-Agent": "pytest-agent/1.0"})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        job = self._finish(resp)
        by = job.metadata["started_by"]
        self.assertEqual(by["start_mode"], "fresh")
        self.assertEqual(by["auth"], "token")
        self.assertEqual(by["user_agent"], "pytest-agent/1.0")
        self.assertTrue(by["client_ip"])
        self.assertTrue(by["actor"])
        self.assertEqual(len(by["credential_sha256_8"]), 8)
        self.assertNotIn(token, repr(job.to_record()))  # never the raw credential

    def test_basic_credentials_get_no_fingerprint(self):
        import base64
        cred = base64.b64encode(b"admin:secret-password").decode()
        resp = self._start(headers={"Authorization": f"Basic {cred}"})
        job = self._finish(resp)
        self.assertEqual(job.metadata["started_by"]["auth"], "basic")
        self.assertNotIn("credential_sha256_8", job.metadata["started_by"])


class CancelBeforeAnyTaskTests(unittest.TestCase):
    def test_cancel_with_zero_completed_tasks_reads_cancelled_not_failed(self):
        import routes_maintenance as rm
        states = []
        with mock.patch.object(rm, "_maintenance_save_last_report"):
            run = rm._clean_all_run_context([], None, states.append, {}, False)
            run.set_task("library_health", "running", "Running DB health check")
            try:
                raise RuntimeError("cancelled")
            except RuntimeError as exc:
                with self.assertRaises(RuntimeError):  # it re-raises for the job engine
                    rm._clean_all_handle_failure(run, exc)
        final = [s for s in states if "maintenance_status" in s][-1]
        self.assertEqual(final["maintenance_status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
