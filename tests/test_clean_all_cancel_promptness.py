"""Clean All cancel on production (2026-12-28): the cancel landed only after
the Release Group Merge scan finished an artist folder, so a large folder
(every untracked album's tags read) held it for many minutes, and the Jobs
page showed nothing between the click and the stop.

- The kill request returns at once and the job reports ``cancelling``
  until it stops; a repeat click changes nothing and says so.
- The release-group scan checks the cancel per album folder.
- The apply stops between issues (each issue is a whole group of engine
  transactions), never inside one, and the job's transaction is settled.
"""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import backend.cleanup_service as cs
from job_engine import CancelSignal, JobStore
from tests.test_staging_mutation_hardening import _RouteEnv


def _wait(pred, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not pred():
        time.sleep(0.01)
    return pred()


class ReleaseGroupScanCancelTests(unittest.TestCase):
    def test_scan_stops_within_one_album_folder_of_the_cancel(self):
        cancel = CancelSignal()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for n in range(40):  # one large artist folder
                (root / "Various Artists" / f"Album {n:02d}").mkdir(parents=True)
            calls = []

            def record(album_dir, db_index):
                calls.append(album_dir.name)
                if len(calls) == 3:
                    cancel.set()  # the operator clicks Cancel while folder 3 is read
                return {"path": str(album_dir), "is_empty": True, "db_item_count": 0}

            with mock.patch.object(cs, "_album_cleanup_db_index", return_value={}), \
                    mock.patch.object(cs, "_album_cleanup_folder_record", side_effect=record), \
                    self.assertRaisesRegex(RuntimeError, "cancelled"):
                cs._album_folder_cleanup_plan(root, cancel_event=cancel)
        self.assertEqual(len(calls), 3)  # was 40: the check ran only per artist folder

    def test_apply_stops_between_issues_never_inside_one(self):
        cancel = CancelSignal()
        issues = [{"id": f"i{n}", "safe": True, "artist": "A", "album": f"B{n}",
                   "proposed_action": "Merge"} for n in range(5)]
        applied = []

        def apply_issue(issue, *args, **kwargs):
            applied.append(issue["id"])
            cancel.set()  # cancel arrives while the first group is being merged
            return {"status": "Completed"}

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(cs, "_album_folder_cleanup_plan",
                                  return_value={"issues": issues, "summary": {}}), \
                mock.patch.object(cs, "_album_cleanup_apply_issue", side_effect=apply_issue), \
                mock.patch.object(cs, "METADATA_CACHE_ROOT", Path(td)), \
                self.assertRaisesRegex(RuntimeError, "cancelled"):
            cs._album_folder_cleanup_apply_safe(Path(td), [], cancel_event=cancel)
        self.assertEqual(applied, ["i0"])  # the started group finished whole; no other began


class KillAcknowledgementTests(unittest.TestCase):
    def setUp(self):
        self.store = JobStore()
        self.addCleanup(self.store.close)

    def test_kill_reports_cancelling_at_once_and_a_repeat_changes_nothing(self):
        release = threading.Event()

        def body(log, cancel):
            release.wait(5)  # a long step that has not reached its next cancel check
            return {"ok": True} if not cancel.is_set() else (_ for _ in ()).throw(RuntimeError("cancelled"))

        job = self.store.start_python(body, label="slow")
        self.addCleanup(release.set)
        started = time.monotonic()
        self.assertTrue(job.kill())
        self.assertLess(time.monotonic() - started, 1.0)
        row = job.to_dict()
        self.assertEqual(row["status"], "running")
        self.assertTrue(row["cancelling"])
        self.assertIsInstance(row["cancel_requested_at"], float)
        self.assertFalse(job.kill())  # second click
        self.assertEqual(job.log.count("[cancel requested]"), 1)
        release.set()
        self.assertTrue(_wait(lambda: job.status != "running"))
        self.assertEqual(job.status, "cancelled")
        self.assertFalse(job.to_dict()["cancelling"])

    def test_kill_of_a_finished_job_is_a_no_op(self):
        job = self.store.start_python(lambda log: {"ok": True}, label="quick")
        self.assertTrue(_wait(lambda: job.status != "running"))
        self.assertFalse(job.kill())
        self.assertEqual(job.status, "success")
        self.assertNotIn("[cancel requested]", job.log)
        self.assertNotIn("cancelling", job.to_dict())


class KillRouteTests(_RouteEnv):
    def setUp(self):
        super().setUp()
        import routes_jobs
        self.jobs = JobStore()
        self.addCleanup(self.jobs.close)
        p = mock.patch.object(routes_jobs, "jobs", self.jobs)
        p.start()
        self.addCleanup(p.stop)

    def test_route_acknowledges_cancelling_and_repeat_clicks(self):
        release = threading.Event()
        self.addCleanup(release.set)
        job = self.jobs.start_python(lambda log, cancel: release.wait(5), label="slow")
        first = self.client.post(f"/api/jobs/{job.job_id}/kill")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json(), {"ok": True, "status": "running", "cancelling": True,
                                            "already_requested": False})
        again = self.client.post(f"/api/jobs/{job.job_id}/kill").get_json()
        self.assertEqual((again["cancelling"], again["already_requested"]), (True, True))
        listed = {row["job_id"]: row for row in self.client.get("/api/jobs").get_json()["jobs"]}
        self.assertTrue(listed[job.job_id]["cancelling"])


class CleanAllCancelAuditTests(_RouteEnv):
    """A cancel during Release Group Merge ends the Clean All job Cancelled and
    its transaction settled (never left Running), with the checkpoint saying
    cancelled and the merge still to do."""

    def setUp(self):
        super().setUp()
        import backend.transaction_service as ts
        import routes_jobs
        import routes_maintenance as rm
        self.rm = rm
        self.jobs = JobStore(self.data / "jobs")
        self.addCleanup(self.jobs.close)
        self.saved = {}
        for p in (mock.patch.object(ts, "jobs", self.jobs), mock.patch.object(ts, "transactions", self.store),
                  mock.patch.object(rm, "jobs", self.jobs), mock.patch.object(routes_jobs, "jobs", self.jobs),
                  mock.patch.object(rm, "_maintenance_running_job", return_value=None),
                  mock.patch.object(rm, "_maintenance_load_last_report", return_value={}),
                  mock.patch.object(rm, "_maintenance_save_last_report",
                                    side_effect=lambda payload, log=None: self.saved.update(payload))):
            p.start()
            self.addCleanup(p.stop)
        ts._install_transaction_job_hooks()

    def test_cancel_during_release_group_scan(self):
        in_scan = threading.Event()
        scanned = []

        def rg_merge(log, cancel_event=None, progress=None):
            in_scan.set()
            for n in range(10_000):  # the per-folder scan loop
                if cancel_event.is_set():
                    raise RuntimeError("cancelled")
                scanned.append(n)
                time.sleep(0.001)
            return {"ok": True}

        done = {"ok": True, "final_summary": {}}
        rm = self.rm
        def step(task_id, ret=None):
            def run_step(run, *args):
                run.set_task(task_id, "complete", "done", {"ok": True})
                return ret
            return run_step

        with mock.patch.object(rm, "_clean_all_library_health", side_effect=step("library_health", {})), \
                mock.patch.object(rm, "_clean_all_missing_files", side_effect=step("missing_files")), \
                mock.patch.object(rm, "_clean_all_root_folder_repair", side_effect=step("root_folder_repair", "")), \
                mock.patch.object(rm, "_clean_all_artist_alias", side_effect=step("artist_alias")), \
                mock.patch.object(rm, "_clean_all_artist_folder_merge", side_effect=step("artist_folder_merge")), \
                mock.patch.object(rm, "_maintenance_release_group_merge", side_effect=rg_merge), \
                mock.patch.object(rm, "_maintenance_full_duplicate_scan", return_value=done) as dup:
            started = self.client.post("/api/jobs/maintenance-runner", json={})
            self.assertEqual(started.status_code, 200, started.get_json())
            job = self.jobs.get(started.get_json()["job_id"])
            self.assertTrue(in_scan.wait(10))
            kill = self.client.post(f"/api/jobs/{job.job_id}/kill").get_json()
            self.assertTrue(kill["cancelling"])
            self.assertTrue(_wait(lambda: job.status != "running"))
        self.assertEqual(job.status, "cancelled")
        self.assertLess(len(scanned), 10_000)
        dup.assert_not_called()  # nothing after the cancelled step ran
        tx = self.store.get(job.metadata["transaction_id"])
        self.assertIn(tx["status"], {"Cancelled", "Failed"})  # settled, never Running
        if tx["status"] == "Failed":  # #317: a started mutating step is audited partial
            self.assertTrue(tx["metadata"]["engine_result"]["partial_cancel"])
        tasks = {t["id"]: t["status"] for t in job.state.get("maintenance_tasks") or []}
        self.assertEqual(tasks.get("release_group_merge"), "failed")
        last_run = self.saved["last_run"]  # the checkpoint a later (Resume) start reads
        self.assertEqual(last_run["status"], "cancelled")
        self.assertEqual(last_run["next_task"], "release_group_merge")


if __name__ == "__main__":
    unittest.main()
