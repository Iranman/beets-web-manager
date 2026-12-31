import inspect
import json
import threading
import time
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import app as app_module
from backend import artist_consolidation
try:  # ARCH-001: patch app.py and the modules extracted from it
    from _app_family import patch_app_family  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_family import patch_app_family  # noqa: E402


class InlineJob:
    def __init__(self, job_id, fn, label="", metadata=None):
        self.job_id = job_id
        self._fn = fn
        self.label = label or ""
        self.metadata = metadata or {}
        self.log = []
        self.result = None
        self.state = {}
        self.created_at = time.time()
        self.started_at = None
        self.finished_at = None
        self.returncode = None
        self._cancel = threading.Event()

    @property
    def status(self):
        if self.finished_at is None:
            return "running"
        return "success" if self.returncode == 0 else "failed"

    def update_state(self, updates=None, **kwargs):
        payload = {}
        if updates:
            payload.update(updates)
        payload.update(kwargs)
        self.state.update(payload)

    def kill(self):
        self._cancel.set()
        self.log.append("[cancel requested]")
        if self.finished_at is None:
            self.returncode = 1
            self.finished_at = time.time()

    def run(self):
        self.started_at = time.time()
        try:
            sig = inspect.signature(self._fn)
            if len(sig.parameters) >= 3:
                ret = self._fn(self.log, self._cancel, self.update_state)
            elif len(sig.parameters) >= 2:
                ret = self._fn(self.log, self._cancel)
            else:
                ret = self._fn(self.log)
            if ret is not None:
                self.result = ret
            self.returncode = 0
        except Exception as exc:
            self.log.append(f"ERROR: {exc}")
            self.returncode = 1
        finally:
            self.finished_at = time.time()
        return self


class InlineJobStore:
    def __init__(self):
        self._jobs = {}
        self.started = []
        self._next_id = 1

    def start_python(self, fn, label="", metadata=None):
        job = InlineJob(f"inline-{self._next_id}", fn, label=label, metadata=metadata)
        self._next_id += 1
        self._jobs[job.job_id] = job
        self.started.append(job)
        return job.run()

    def get(self, job_id):
        return self._jobs.get(job_id)

    def all(self):
        return list(self.started)

    def prune_finished(self, **_kwargs):
        return None


def _task_results():
    return {
        "library_health": {
            "ok": True,
            "duplicate_album_count": 0,
            "rgid_duplicate_group_count": 0,
            "orphaned_item_count": 0,
            "empty_album_count": 0,
        },
        "missing_files": {
            "ok": True,
            "missing_files": 0,
            "removed_db_rows": 0,
            "final_summary": {"missing_files": 0, "removed_db_rows": 0},
        },
        "root_folder_repair": {
            "ok": True,
            "summary": {"items_moved": 0},
            "final_summary": {"items_moved": 0},
        },
        "artist_alias": {
            "ok": True,
            "count": 0,
            "groups": [],
            "final_summary": {"count": 0},
        },
    }


def _checkpoint_with_first_four_complete(path: Path):
    completed = set(_task_results())
    tasks = []
    for task in app_module._maintenance_initial_task_state():
        item = dict(task)
        if item["id"] in completed:
            item["status"] = "complete"
            item["detail"] = "restored from checkpoint"
        tasks.append(item)
    results = _task_results()
    report = dict(results)
    report["last_run"] = {
        "status": "partial",
        "workflow": "clean-all",
        "started_at": time.time() - 60,
        "updated_at": time.time() - 30,
        "completed_task_ids": list(completed),
        "next_task": "artist_folder_merge",
        "next_task_label": "Artist Folder Merge",
        "tasks": tasks,
        "results": results,
        "result_task_ids": sorted(results),
    }
    path.write_text(json.dumps(report), encoding="utf-8")


def _preview(operation_ids=()):
    """An artist_consolidation.preview() answer with ``operation_ids`` batches."""
    report = {"artists_audited": 0, "duplicate_folders": {"total": 0}, "album_moves": len(operation_ids)}
    return {"ok": True, "report": report, "unresolved": [],
            "batches": [{"operation_id": op} for op in operation_ids]}


def _last_run(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))["last_run"]


class CleanAllResumeRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.checkpoint = Path(self.tmpdir.name) / "maintenance-runner-last.json"
        self.music_root = Path(self.tmpdir.name) / "music"
        self.music_root.mkdir()
        self.store = InlineJobStore()
        self.call_order = []
        self.client = app_module.app.test_client()
        self.patchers = []
        self._patch(patch_app_family(app_module, "MAINTENANCE_RUNNER_LAST_FILE", self.checkpoint))
        self._patch(patch_app_family(app_module, "MUSIC_ROOT", self.music_root))
        self._patch(patch_app_family(app_module, "_security_auth_disabled", return_value=True))
        self._patch(patch_app_family(app_module, "jobs", self.store))
        self._patch(patch_app_family(app_module, "_scan_folder_name_placeholders", side_effect=self._scan_placeholders))
        self._patch(patch_app_family(app_module, "_maintenance_release_group_merge", side_effect=self._release_group_merge))
        self._patch(patch_app_family(app_module, "_maintenance_full_duplicate_scan", side_effect=self._duplicates))
        self._patch(patch_app_family(app_module, "_maintenance_final_verification", side_effect=self._final_verification))
        self._patch(patch_app_family(app_module, "start_fetch_missing_art", side_effect=self._child_route("artwork", {"saved": 0})))
        self._patch(patch_app_family(app_module, "start_library_fix_genres", side_effect=self._child_route("genres", {"changed_count": 0})))
        self._patch(patch_app_family(app_module,
            "playlist_sync_status_payload",
            return_value={"enabled": False, "running": False},
        ))

    def tearDown(self):
        for patcher in reversed(self.patchers):
            patcher.stop()

    def _patch(self, patcher):
        self.patchers.append(patcher)
        return patcher.start()

    def _child_route(self, name, result):
        def service(_payload=None):
            job = app_module.jobs.start_python(lambda log, cancel_event=None: result, label=f"fake {name}", metadata={"type": name})
            return {"ok": True, "job_id": job.job_id}, 200
        return service

    def _scan_placeholders(self, *args, **kwargs):
        self.call_order.append("folder_scan")
        scan_meta = kwargs.get("scan_meta")
        if isinstance(scan_meta, dict):
            scan_meta["total_folders_scanned"] = 0
        return []

    def _release_group_merge(self, *args, **kwargs):
        self.call_order.append("release_group_merge")
        return {"ok": True, "skipped": False, "final_summary": {"files_moved": 0, "folders_deleted": 0}}

    def _duplicates(self, *args, **kwargs):
        self.call_order.append("duplicates")
        return {"ok": True, "skipped": False, "final_summary": {"deleted_files": 0}}

    def _final_verification(self, *args, **kwargs):
        self.call_order.append("final_verification")
        return {"ok": True, "final_summary": {"manual_review_items": 0, "submission_queue_items": 0}}

    def _post_clean_all(self, force_fresh=False, resume=False):
        payload = {"force_fresh": True} if force_fresh else {"resume": True} if resume else {}
        response = self.client.post("/api/jobs/maintenance-runner", headers={"X-Beets-CSRF": "1"}, json=payload)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        data = response.get_json()
        self.assertTrue(data.get("ok"), data)
        parent = self.store.get(data["job_id"])
        self.assertIsNotNone(parent)
        return parent, data

    def test_resume_from_artist_folder_merge_checkpoint_does_not_reference_undefined_root_str(self):
        _checkpoint_with_first_four_complete(self.checkpoint)
        library_health = self._patch(patch_app_family(app_module, "_library_health_payload", side_effect=AssertionError("library health reran")))
        missing_files = self._patch(patch_app_family(app_module, "_maintenance_remove_missing_file_rows", side_effect=AssertionError("missing files reran")))
        root_repair = self._patch(patch_app_family(app_module, "_maintenance_root_folder_repair", side_effect=AssertionError("root repair reran")))
        artist_alias = self._patch(patch_app_family(app_module, "_artist_id_alias_groups", side_effect=AssertionError("artist alias reran")))
        self._patch(mock.patch.object(artist_consolidation, "preview", side_effect=self._artist_scan_success))

        parent, data = self._post_clean_all()

        self.assertEqual(parent.returncode, 0, parent.log)
        self.assertTrue(data.get("resumed"), data)
        self.assertNotIn("root_str", "\n".join(parent.log))
        self.assertIn("artist_folder_merge", self._completed_ids(parent.result["tasks"]))
        self.assertEqual(library_health.call_count, 0)
        self.assertEqual(missing_files.call_count, 0)
        self.assertEqual(root_repair.call_count, 0)
        self.assertEqual(artist_alias.call_count, 0)
        self.assertEqual(self.call_order[:4], ["artist_folder_merge", "release_group_merge", "duplicates", "folder_scan"])
        self.assertIn("final_verification", self.call_order)
        # hotfix v0.1.17 follow-up (ARCH-020 / Clean All resume reattachment):
        # the artist_folder_merge step now calls
        # _maintenance_artist_folder_merge_step() directly instead of
        # spawning a child "stamp-mbid-folders" job via the HTTP route, so
        # it can persist the engine operation_id to the Clean All checkpoint
        # itself and detect/reattach to it on a later resume. No child job
        # of that type is expected anymore; artist_consolidation.preview() (the
        # mocked call this test asserts on) is still invoked exactly once,
        # confirmed by self.call_order above.
        stamp_jobs = [job for job in self.store.started if job.metadata.get("type") == "stamp-mbid-folders"]
        self.assertEqual(len(stamp_jobs), 0)

    def test_resume_skips_already_completed_folder_scan_and_safe_renames(self):
        # #533 item 8: folder_scan and folder_safe_renames gained a resume
        # skip. A checkpoint that already completed them must not re-run the
        # placeholder scan (nor re-mark the renames) on resume.
        results = _task_results()
        results["artist_folder_merge"] = {"ok": True, "final_summary": {}}
        results["release_group_merge"] = {"ok": True, "skipped": False, "final_summary": {}}
        results["duplicates"] = {"ok": True, "skipped": False, "final_summary": {}}
        results["folder_scan"] = {"total": 0, "safe_rename": 0, "skipped_unsafe": 0,
                                  "final_summary": {"total": 0}}
        results["folder_safe_renames"] = {"renamed": 0, "skipped_unsafe": 0,
                                          "final_summary": {"renamed": 0, "skipped_unsafe": 0}}
        completed = set(results)
        tasks = []
        for task in app_module._maintenance_initial_task_state():
            item = dict(task)
            if item["id"] == "folder_safe_renames":
                item["status"] = "skipped"; item["detail"] = "restored from checkpoint"
            elif item["id"] in completed:
                item["status"] = "complete"; item["detail"] = "restored from checkpoint"
            tasks.append(item)
        report = dict(results)
        report["last_run"] = {
            "status": "partial", "workflow": "clean-all",
            "started_at": time.time() - 60, "updated_at": time.time() - 30,
            "completed_task_ids": sorted(completed),
            "next_task": "artwork", "next_task_label": "Artwork Fetch",
            "tasks": tasks, "results": results, "result_task_ids": sorted(results),
        }
        self.checkpoint.write_text(json.dumps(report), encoding="utf-8")
        # Earlier phases are complete too; none should re-run. If the skip were
        # missing, _scan_folder_name_placeholders would re-append "folder_scan".
        self._patch(mock.patch.object(artist_consolidation, "preview", side_effect=self._artist_scan_success))

        parent, data = self._post_clean_all()

        self.assertEqual(parent.returncode, 0, parent.log)
        self.assertTrue(data.get("resumed"), data)
        self.assertNotIn("folder_scan", self.call_order)  # placeholder scan not re-run
        last = _last_run(self.checkpoint)
        by_id = {t["id"]: t for t in last["tasks"]}
        self.assertIn(by_id["folder_scan"]["status"], ("complete", "skipped"))
        self.assertIn(by_id["folder_safe_renames"]["status"], ("complete", "skipped"))

    def test_fresh_clean_all_still_runs_all_phases(self):
        self._patch(patch_app_family(app_module, "_library_health_payload", return_value=_task_results()["library_health"]))
        self._patch(patch_app_family(app_module, "_maintenance_remove_missing_file_rows", return_value=_task_results()["missing_files"]))
        self._patch(patch_app_family(app_module, "_maintenance_root_folder_repair", return_value=_task_results()["root_folder_repair"]))
        self._patch(patch_app_family(app_module, "_artist_id_alias_groups", return_value=[]))
        self._patch(mock.patch.object(artist_consolidation, "preview", side_effect=self._artist_scan_success))

        parent, data = self._post_clean_all(force_fresh=True)

        self.assertEqual(parent.returncode, 0, parent.log)
        self.assertFalse(data.get("resumed"), data)
        completed = self._completed_ids(parent.result["tasks"])
        for task_id in ["library_health", "missing_files", "root_folder_repair", "artist_alias", "artist_folder_merge", "release_group_merge", "duplicates", "final_verification"]:
            self.assertIn(task_id, completed)
        self.assertEqual(self.call_order[:4], ["artist_folder_merge", "release_group_merge", "duplicates", "folder_scan"])

    def test_artist_folder_merge_failure_preserves_checkpoint_and_resume_retries_only_that_phase(self):
        _checkpoint_with_first_four_complete(self.checkpoint)
        self._patch(patch_app_family(app_module, "_library_health_payload", side_effect=AssertionError("library health reran")))
        self._patch(patch_app_family(app_module, "_maintenance_remove_missing_file_rows", side_effect=AssertionError("missing files reran")))
        self._patch(patch_app_family(app_module, "_maintenance_root_folder_repair", side_effect=AssertionError("root repair reran")))
        self._patch(patch_app_family(app_module, "_artist_id_alias_groups", side_effect=AssertionError("artist alias reran")))
        artist_scan_attempts = []

        def fail_once_then_succeed(*_args, **_kwargs):
            self.call_order.append("artist_folder_merge")
            artist_scan_attempts.append(1)
            if len(artist_scan_attempts) == 1:
                raise RuntimeError("artist folder merge boom")
            return _preview()

        scan = self._patch(mock.patch.object(artist_consolidation, "preview", side_effect=fail_once_then_succeed))

        failed_parent, _data = self._post_clean_all()
        failed_last_run = _last_run(self.checkpoint)

        self.assertEqual(failed_parent.returncode, 0, failed_parent.log)
        self.assertTrue(failed_parent.result.get("partial"), failed_parent.result)
        self.assertEqual(failed_last_run["status"], "partial")
        self.assertEqual(failed_last_run["next_task"], "artist_folder_merge")
        failed_tasks = {task["id"]: task for task in failed_last_run["tasks"]}
        self.assertEqual(failed_tasks["artist_folder_merge"]["status"], "failed")
        self.assertNotIn("artist_folder_merge", failed_last_run.get("result_task_ids", []))
        for task_id in _task_results():
            self.assertEqual(failed_tasks[task_id]["status"], "complete")

        self.call_order.clear()
        recovered_parent, recovered_data = self._post_clean_all()
        recovered_last_run = _last_run(self.checkpoint)

        self.assertEqual(scan.call_count, 2)
        self.assertTrue(recovered_data.get("resumed"), recovered_data)
        self.assertEqual(recovered_parent.returncode, 0, recovered_parent.log)
        self.assertEqual(recovered_last_run["status"], "complete")
        self.assertIn("artist_folder_merge", recovered_last_run.get("result_task_ids", []))
        self.assertEqual(self.call_order[:4], ["artist_folder_merge", "release_group_merge", "duplicates", "folder_scan"])

    def test_stuck_root_folder_does_not_stop_clean_all(self):
        """#298 N5: a root folder repair failure is recorded, the folder merges
        wait for the next run, independent tasks still run, the job is partial,
        and the next run retries root repair."""
        self._patch(patch_app_family(app_module, "_library_health_payload", return_value=_task_results()["library_health"]))
        self._patch(patch_app_family(app_module, "_maintenance_remove_missing_file_rows", return_value=_task_results()["missing_files"]))
        root_repair = self._patch(patch_app_family(app_module, "_maintenance_root_folder_repair",
                                                   side_effect=RuntimeError("folder stuck: permission denied")))
        self._patch(patch_app_family(app_module, "_artist_id_alias_groups", return_value=[]))
        self._patch(mock.patch.object(artist_consolidation, "preview", side_effect=self._artist_scan_success))

        parent, _data = self._post_clean_all(force_fresh=True)

        self.assertEqual(parent.returncode, 0, parent.log)
        self.assertTrue(parent.result.get("partial"), parent.result)
        self.assertFalse(parent.result.get("ok"))
        self.assertTrue(parent.state.get("mutation_started"))  # #317 signal
        tasks = {task["id"]: task["status"] for task in parent.result["tasks"]}
        self.assertEqual(tasks["root_folder_repair"], "failed")
        self.assertEqual(tasks["artist_folder_merge"], "failed")
        self.assertEqual(tasks["release_group_merge"], "failed")
        self.assertEqual(tasks["duplicates"], "complete")
        self.assertNotIn("artist_folder_merge", self.call_order)
        self.assertNotIn("release_group_merge", self.call_order)
        self.assertIn("duplicates", self.call_order)
        self.assertIn("final_verification", self.call_order)
        self.assertEqual(_last_run(self.checkpoint)["status"], "partial")

        root_repair.side_effect = None
        root_repair.return_value = _task_results()["root_folder_repair"]
        self.call_order.clear()
        retried, _ = self._post_clean_all()
        self.assertEqual(root_repair.call_count, 2)
        self.assertEqual(retried.returncode, 0, retried.log)
        self.assertEqual(_last_run(self.checkpoint)["status"], "complete")
        self.assertIn("artist_folder_merge", self.call_order)

    def test_a_second_clean_all_never_runs_while_one_holds_the_lock(self):
        """D1: a duplicate start is refused at once instead of queueing a full
        second mutating run behind the first -- and (NB-1) refused before a
        job or a transaction is recorded, so nothing shows as Failed."""
        import subprocess
        import sys
        from backend.resource_locks import locks
        from tests.test_job_contract import _HOLDER, REPO
        health = self._patch(patch_app_family(app_module, "_library_health_payload",
                                              return_value=_task_results()["library_health"]))
        # The running Clean All lives in another Web Manager process.
        proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(locks().root), "workflow:maintenance-runner"],
                                cwd=str(REPO), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(lambda: proc.stdin.closed or proc.stdin.close())
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        started = time.time()
        jobs_before = list(self.store.started)
        response = self.client.post("/api/jobs/maintenance-runner", headers={"X-Beets-CSRF": "1"},
                                    json={"force_fresh": True})
        self.assertLess(time.time() - started, 30)
        self.assertEqual((response.status_code, response.get_json()["code"]), (409, "workflow_busy"))
        self.assertEqual(self.store.started, jobs_before)
        self.assertEqual(health.call_count, 0)

    def test_cancelled_run_is_recorded_and_reported_as_cancelled(self):
        """D15: the checkpoint and the resume summary say cancelled, not failed."""
        self._patch(patch_app_family(app_module, "_library_health_payload", return_value=_task_results()["library_health"]))

        def cancel_now(*_a, **_k):
            self.store.started[-1]._cancel.set()
            return _task_results()["missing_files"]
        self._patch(patch_app_family(app_module, "_maintenance_remove_missing_file_rows", side_effect=cancel_now))
        self._post_clean_all(force_fresh=True)
        self.assertEqual(_last_run(self.checkpoint)["status"], "cancelled")

        self._patch(patch_app_family(app_module, "_maintenance_root_folder_repair", return_value=_task_results()["root_folder_repair"]))
        self._patch(patch_app_family(app_module, "_artist_id_alias_groups", return_value=[]))
        self._patch(mock.patch.object(artist_consolidation, "preview", side_effect=self._artist_scan_success))
        # Owner 2026-12-28: a plain start never resumes a cancelled run; it must be asked for.
        plain = self.client.post("/api/jobs/maintenance-runner", headers={"X-Beets-CSRF": "1"}, json={})
        self.assertEqual((plain.status_code, plain.get_json()["code"]), (409, "cancelled_checkpoint"))
        _parent, data = self._post_clean_all(resume=True)
        self.assertTrue(data["resumed"], data)
        self.assertEqual(data["start_mode"], "resume-cancelled", data)
        self.assertEqual(data["resume"]["previous_status"], "cancelled", data)

    def _artist_scan_success(self, *args, **kwargs):
        self.call_order.append("artist_folder_merge")
        return _preview()

    def _completed_ids(self, tasks):
        return {task["id"] for task in tasks if task.get("status") == "complete"}

    def test_saved_legacy_operation_is_not_resumed_and_the_preview_runs(self):
        """Clean All's Artist Folder Merge only previews now
        (backend/artist_consolidation.py): a checkpoint holding an
        operation id from the retired reconcile is not polled, re-planned or
        applied. The preview runs, the task completes and lists the Preview
        transactions awaiting approval."""
        _checkpoint_with_first_four_complete(self.checkpoint)
        report = json.loads(self.checkpoint.read_text(encoding="utf-8"))
        for task in report["last_run"]["tasks"]:
            if task["id"] == "artist_folder_merge":
                task.update(status="running", operation_id="op-123")
        self.checkpoint.write_text(json.dumps(report), encoding="utf-8")
        self._patch(patch_app_family(app_module, "_artist_id_alias_groups", side_effect=AssertionError("artist alias reran")))
        legacy = [self._patch(mock.patch.object(app_module.composite_workflows, name,
                                                side_effect=AssertionError(f"{name} called")))
                  for name in ("plan_artist_folder_reconcile", "apply_artist_folder_reconcile", "get_transaction")]
        self._patch(mock.patch.object(artist_consolidation, "preview", side_effect=lambda *a, **k: (
            self.call_order.append("artist_folder_merge"), _preview(["txn_1_aaaaaaaaaaaa"]))[1]))

        parent, data = self._post_clean_all()

        self.assertEqual(parent.returncode, 0, parent.log)
        self.assertTrue(data.get("resumed"), data)
        task = {t["id"]: t for t in _last_run(self.checkpoint)["tasks"]}["artist_folder_merge"]
        self.assertEqual(task["status"], "complete")
        self.assertNotIn("operation_id", task)
        self.assertIn("1 batch(es) await approval", task["detail"])
        self.assertIn("Nothing was moved", task["detail"])
        self.assertEqual(self.call_order[:2], ["artist_folder_merge", "release_group_merge"])
        for m in legacy:
            m.assert_not_called()

if __name__ == "__main__":
    unittest.main()
