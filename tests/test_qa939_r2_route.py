"""QA r2 for #939: the 503 a refused start returns, and the browser's retry."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from job_engine import JobStore

_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)


class RefusedStartRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with mock.patch.dict(os.environ, {"WEB_MANAGER_DATA_DIR": _tmp.name}):
            import app  # noqa: F401

    def setUp(self):
        import app as app_module
        import routes_cleanup
        self.store = JobStore(Path(_tmp.name) / "qa-jobs")
        self.addCleanup(self.store.close)
        for p in (mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}),
                  mock.patch.object(routes_cleanup, "jobs", self.store),
                  mock.patch.object(routes_cleanup, "_album_cleanup_running_job", return_value=None),
                  mock.patch.object(routes_cleanup, "_album_folder_cleanup_plan",
                                    return_value={"summary": {}, "issues": []}),
                  mock.patch.object(routes_cleanup, "_album_cleanup_save_report")):
            p.start()
            self.addCleanup(p.stop)
        self.client = app_module.app.test_client()

    def post(self, key):
        return self.client.post("/api/clean/album-folders/scan",
                                headers={"X-Beets-CSRF": "1", "Idempotency-Key": key})

    def test_refused_start_is_503_with_a_code(self):
        with mock.patch.object(JobStore, "_write", _failing_running_writes()):
            resp = self.post("qa939-code-key-1")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 503, body)
        self.assertEqual(body["code"], "job_start_not_recorded")
        # frontend/src/lib/api.ts apiFetch reads only error_code; without it a
        # 503 is shown as "Beets engine is unavailable."
        self.assertEqual(body.get("error_code"), "job_start_not_recorded")

    def test_browser_retry_with_the_same_key_starts_a_job(self):
        with mock.patch.object(JobStore, "_write", _failing_running_writes()):
            self.assertEqual(self.post("qa939-retry-key-1").status_code, 503)
        # The browser keeps the key after a 5xx and retries with it (#344).
        # Nothing ran, so the retry must start a job, not replay the refused one.
        again = self.post("qa939-retry-key-1")
        self.assertEqual(again.status_code, 200, again.get_json())
        self.assertFalse(again.get_json().get("already_running"), again.get_json())


def _failing_running_writes(real=JobStore._write):
    def write(store_self, job):
        if job.status == "running":
            raise OSError("disk full")
        real(store_self, job)
    return write


if __name__ == "__main__":
    unittest.main()
