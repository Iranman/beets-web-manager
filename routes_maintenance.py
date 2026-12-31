"""Maintenance runner and transaction routes (ARCH-001): HTTP handlers over the maintenance/transaction services.
"""

from __future__ import annotations

import functools, math, os, time, uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Optional
from flask import Response, jsonify, request
from backend.beets_adapter import BeetsError, BeetsUnavailableError
import backend.composite_workflows as composite_workflows
from backend import artist_consolidation
import backend.duplicate_cleanup as duplicate_cleanup
import backend.album_row_merge as album_row_merge
import backend.untracked_recovery_service as untracked_recovery
from job_engine import DuplicateJobError
from backend.app_runtime import MAINTENANCE_RUNNER_LAST_FILE, MUSIC_ROOT, _app_logger, _s, jobs, registered_flask_app, transactions
from backend.dedup_service import _maintenance_full_duplicate_scan
import backend.job_contract as job_contract
from backend.transaction_engine import RECOVER_IMPORT_FAMILY, validated_settings
from backend.ai_service import _forget_recent_import_target, _recent_import_target
from backend.app_runtime import DOWNLOADS_ALLOWED_ROOTS, _path_is_under
from backend.pending_review_store import _add_to_pending, _load_pending_reviews
from backend.job_service import _running_job_of_type, _wait_for_child_job
from backend.library_service import _artist_id_alias_groups, _folder_placeholder_summary, _run_item_metadata_restore, _run_item_recording_id_restore, _scan_folder_name_placeholders, start_fetch_missing_art, start_library_fix_genres
from backend.maintenance_service import _library_health_payload, _maintenance_artist_folder_merge_step, _maintenance_clean_all_counts, _maintenance_extract_child_job_id, _maintenance_final_verification, _maintenance_initial_task_state, _maintenance_load_last_report, _maintenance_release_group_merge, _maintenance_remove_missing_file_rows, _maintenance_resume_from_report, _maintenance_resume_summary, _maintenance_root_folder_repair, _maintenance_running_job, _maintenance_save_last_report, _maintenance_task_result_summary
from backend.transaction_service import CANCELLABLE_STATUSES, _start_metadata_apply_transaction, _sync_transactions_from_jobs, overlay_running_jobs, transaction_cancel_eligibility
from backend.cleanup_service import album_cleanup_apply_response, controlled_apply_error, controlled_rollback_error
from backend.playlist_service import playlist_sync_status_payload
from backend.auth_service import request_auth_audit
from app import app  # noqa: E402  (route modules load after app.py defines app)

# ── ARCH-001 extracted code ──


@app.post("/api/restart")
def restart_app():
    """Restart the app process by re-executing the current command."""
    import threading, os, sys
    def _restart():
        import time
        time.sleep(0.3)
        argv = list(sys.argv or [])
        if argv:
            try:
                if argv[0].endswith(".py"):
                    os.execv(sys.executable, [sys.executable] + argv)
                else:
                    os.execvp(argv[0], argv)
            except Exception:
                pass
        os._exit(1)
    threading.Thread(target=_restart, daemon=True).start()
    return jsonify({"ok": True, "message": "Restarting…"})


CLEAN_ALL_PIPELINE_STEPS = [
    "Scanning",
    "Fingerprinting",
    "Matching",
    "Verifying",
    "Repairing",
    "Replacing",
    "Organizing",
    "Syncing",
]


CLEAN_ALL_TASK_PHASES = {
    "duplicates": "Fingerprinting",
    "genres": "Repairing",
    "artwork": "Repairing",
    "folder_scan": "Scanning",
    "folder_safe_renames": "Organizing",
    "library_health": "Verifying",
    "missing_files": "Verifying",
    "root_folder_repair": "Organizing",
    "artist_alias": "Matching",
    "artist_folder_merge": "Organizing",
    "release_group_merge": "Organizing",
    "final_verification": "Verifying",
    "stale_jobs": "Organizing",
    "playlist_refs": "Syncing",
}

#: Clean All tasks that can change the library (#317): once one starts, a
#: cancel is no longer audited as "nothing happened".
CLEAN_ALL_MUTATING_TASKS = frozenset({
    "missing_files", "root_folder_repair", "artist_folder_merge", "release_group_merge",
    "duplicates", "artwork", "genres",
})


@app.get("/api/jobs/maintenance-runner/report")
def maintenance_runner_report():
    try:
        exists = MAINTENANCE_RUNNER_LAST_FILE.exists()
        report = _maintenance_load_last_report() if exists else {}
    except Exception as exc:
        _app_logger.warning("Could not read maintenance report: %s", type(exc).__name__)
        return jsonify({"ok": False, "error": "Could not read maintenance report."}), 500
    last_run = report.get("last_run") if isinstance(report.get("last_run"), dict) else None
    if last_run is not None and _s(last_run.get("status")).strip().lower() == "running" and not _maintenance_running_job():
        # jobs.JobStore is in-memory only, so a "running" checkpoint left
        # behind by an app restart mid-run has no live job backing it
        # anymore -- same stale-state class already handled for playlist
        # download checkpoints (_playlist_job_is_live). Relabel here rather
        # than leaving the UI showing "running" forever for a job that
        # cannot possibly still be progressing.
        last_run["status"] = "interrupted"
        report["last_run"] = last_run
    resume = _maintenance_resume_summary(report)
    summary_only = _s(request.args.get("summary")).strip().lower() in {"1", "true", "yes"}
    report_payload = {} if summary_only else report
    return jsonify({
        "ok": True,
        "exists": exists,
        "report": report_payload,
        "resumable": bool(resume.get("resumable")),
        "resume": resume,
    })


def _run_with_app_context(fn):
    @functools.wraps(fn)
    def _wrapped(log, cancel_event=None, update_state=None):
        with registered_flask_app().app_context():
            return fn(log, cancel_event, update_state)
    return _wrapped


@app.post("/api/jobs/maintenance-runner")
def start_maintenance_runner():
    """Start the Clean All parent job using the existing maintenance framework.

    This entry point coordinates the current safe cleanup/report steps and emits
    Clean All progress fields without creating a second cleanup job system.
    """
    running = _maintenance_running_job()
    if running:
        return jsonify({"ok": True, "job_id": running.job_id, "already_running": True})
    if job_contract.live_holder("maintenance-runner"):
        # NB-1: another process runs Clean All. Refuse before a job or a
        # transaction is recorded; nothing was started or changed. (The guard
        # below still refuses a start that races past this check.)
        return jsonify({"ok": False, "code": "workflow_busy",
                        "error": "Clean All is already running in another Web Manager process; "
                                 "nothing new was started. Try again when it has finished."}), 409

    # A checkpoint can be resumable but not worth resuming -- e.g. left
    # behind by an app restart mid-run (JobStore is in-memory only and
    # doesn't survive one) with a task already marked "skipped" that will
    # never be retried by resuming. Only a real fresh run re-attempts it,
    # so the UI needs an explicit way to bypass resume instead of always
    # being forced into it whenever a checkpoint happens to exist.
    body = request.get_json(silent=True) or {}
    force_fresh = bool(body.get("force_fresh"))
    resume_snapshot = {} if force_fresh else _maintenance_resume_from_report(_maintenance_load_last_report())
    resume_requested = bool(resume_snapshot.get("resumable"))
    cancelled_checkpoint = resume_requested and resume_snapshot.get("previous_status") == "cancelled"
    if cancelled_checkpoint and not body.get("resume"):
        # The operator cancelled the last run. A plain start neither resumes it
        # nor silently redoes the finished steps: nothing starts until the
        # caller says which one it wants ({"resume": true} or {"force_fresh": true}).
        return jsonify({"ok": False, "code": "cancelled_checkpoint",
                        "error": "The last Clean All was cancelled. Choose Start fresh or Resume; nothing was started.",
                        "resume": _maintenance_resume_summary({"last_run": {
                            "status": "cancelled", "tasks": resume_snapshot.get("tasks") or [],
                            "results": resume_snapshot.get("results") or {},
                            "updated_at": resume_snapshot.get("updated_at")}})}), 409
    if body.get("resume") and not force_fresh and not resume_requested:
        return jsonify({"ok": False, "code": "nothing_to_resume",
                        "error": "There is no Clean All checkpoint to resume any more; nothing was started."}), 409
    start_mode = "fresh" if not resume_requested else ("resume-cancelled" if cancelled_checkpoint else "resume")
    started_by = {**request_auth_audit(), "start_mode": start_mode}

    def _run(
        log,
        cancel_event=None,
        update_state=None,
        resume_snapshot=resume_snapshot,
        resume_requested=resume_requested,
    ):
        # A new context per invocation: a re-run starts from the snapshot, not
        # from the previous invocation's task state.
        return _clean_all_execute(
            _clean_all_run_context(log, cancel_event, update_state, resume_snapshot, resume_requested)
        )
    try:
        # D1: the workflow key makes the running check and the start one atomic
        # step under the JobStore lock; the check above is only a fast path. The
        # guard is the cross-process half: a duplicate in another process fails
        # at once instead of waiting to run after it, and a lock left by a dead
        # process is reclaimed by acquire() once stale.
        job = jobs.start_python(
            job_contract.guarded(_run_with_app_context(_run), workflow="maintenance-runner",
                                 fail_fast_in_process=True, wait_seconds=0),
            label="Clean All",
            metadata={"type": "maintenance-runner", "workflow": "clean-all", "category": "Cleanup", "resumed": resume_requested,
                      "started_by": started_by,
                      "dedupe_key": "workflow:maintenance-runner",
                      **job_contract.contract_metadata("maintenance-runner")},
        )
    except DuplicateJobError as exc:
        if exc.replay:
            raise
        return jsonify({"ok": True, "job_id": exc.job.job_id, "already_running": True})
    resume_payload = _maintenance_resume_summary({
        "last_run": {
            "status": resume_snapshot.get("previous_status") or "failed",  # D15: e.g. cancelled
            "tasks": resume_snapshot.get("tasks") or [],
            "results": resume_snapshot.get("results") or {},
        }
    }) if resume_requested else {"resumable": False}
    return jsonify({
        "ok": True,
        "job_id": job.job_id,
        "resumed": resume_requested,
        "start_mode": start_mode,
        "resume": resume_payload,
    })


# The Clean All job body. These stay directly after the route: tests slice the
# source from the route onward, and tests patch collaborators on this module.


def _clean_all_finished_count(tasks) -> int:
    return sum(1 for task in tasks if task["status"] in {"complete", "failed", "skipped"})


def _clean_all_next_resume_task(tasks) -> Optional[Dict[str, Any]]:
    return next((task for task in tasks if task.get("status") not in {"complete", "skipped"}), None)


def _clean_all_final_summary(tasks, clean_counts) -> Dict[str, Any]:
    return {
        "tasks_complete": sum(1 for task in tasks if task["status"] == "complete"),
        "tasks_skipped": sum(1 for task in tasks if task["status"] == "skipped"),
        "tasks_failed": sum(1 for task in tasks if task["status"] == "failed"),
        "clean_all_counts": clean_counts,
    }


def _clean_all_progress_payload(tasks, results, total, current_id: str, message: str) -> Dict[str, Any]:
    completed = _clean_all_finished_count(tasks)
    current = next((task for task in tasks if task["id"] == current_id), None)
    current_task = current["label"] if current else (message or "Clean All")
    current_phase = CLEAN_ALL_TASK_PHASES.get(current_id, "Scanning" if not completed else "Syncing")
    return {
        "category": "Cleanup",
        "workflow": "clean-all",
        "current_task": current_task,
        "current_result": message,
        "current_phase": current_phase,
        "last_completed_action": message,
        "last_heartbeat_at": time.time(),
        "maintenance_status": "running",
        "maintenance_tasks": tasks,
        "clean_all_pipeline": CLEAN_ALL_PIPELINE_STEPS,
        "clean_all_counts": _maintenance_clean_all_counts(tasks, results),
        "progress_percent": round((completed / total) * 100),
        "scanned_count": completed,
        "total_count": total,
        "remaining_count": max(0, total - completed),
    }


def _clean_all_checkpoint_record(tasks, results, run_started_at, resume_requested, status: str, error: str) -> Dict[str, Any]:
    next_task = _clean_all_next_resume_task(tasks)
    last_run = {
        "status": status,
        "workflow": "clean-all",
        "started_at": run_started_at,
        "updated_at": time.time(),
        "resumed": resume_requested,
        "completed_task_ids": [task.get("id") for task in tasks if task.get("status") in {"complete", "skipped"}],
        "next_task": next_task.get("id") if next_task else "",
        "next_task_label": next_task.get("label") if next_task else "",
        "tasks": tasks,
        "result_task_ids": sorted(str(key) for key in results.keys()),
    }
    if status == "complete":
        last_run["completed_at"] = time.time()
    if status in {"failed", "cancelled", "partial"}:
        last_run["failed_at"] = time.time()
    if error:
        last_run["error"] = error
    return last_run


def _clean_all_partial_payload(tasks, next_task, clean_counts, progress_percent, failed_message: str) -> Dict[str, Any]:
    return {
        "category": "Cleanup",
        "workflow": "clean-all",
        "maintenance_status": "partial",
        "current_task": next_task["label"] if next_task else "Clean All paused",
        "current_result": failed_message,
        "current_phase": CLEAN_ALL_TASK_PHASES.get((next_task or {}).get("id", ""), "Verifying"),
        "last_completed_action": failed_message,
        "last_heartbeat_at": time.time(),
        "error_summary": failed_message,
        "maintenance_tasks": tasks,
        "clean_all_pipeline": CLEAN_ALL_PIPELINE_STEPS,
        "clean_all_counts": clean_counts,
        "progress_percent": progress_percent,
        "final_summary": {"status": "partial", **_clean_all_final_summary(tasks, clean_counts)},
    }


def _clean_all_complete_payload(tasks, results, total) -> Dict[str, Any]:
    clean_counts = _maintenance_clean_all_counts(tasks, results)
    return {
        "category": "Cleanup",
        "workflow": "clean-all",
        "maintenance_status": "complete",
        "current_task": "Clean All complete",
        "current_result": "All current cleanup steps finished",
        "current_phase": "Syncing",
        "last_completed_action": "All current cleanup steps finished",
        "last_heartbeat_at": time.time(),
        "maintenance_tasks": tasks,
        "clean_all_pipeline": CLEAN_ALL_PIPELINE_STEPS,
        "clean_all_counts": clean_counts,
        "progress_percent": 100,
        "scanned_count": total,
        "total_count": total,
        "remaining_count": 0,
        "final_summary": _clean_all_final_summary(tasks, clean_counts),
    }


def _clean_all_failed_payload(tasks, results, total, running_task, failed_message: str) -> Dict[str, Any]:
    return {
        "category": "Cleanup",
        "workflow": "clean-all",
        "maintenance_status": "failed",
        "current_task": running_task["label"] if running_task else "Clean All failed",
        "current_result": failed_message,
        "current_phase": CLEAN_ALL_TASK_PHASES.get((running_task or {}).get("id", ""), "Verifying"),
        "last_completed_action": failed_message,
        "last_heartbeat_at": time.time(),
        "error_summary": failed_message,
        "maintenance_tasks": tasks,
        "clean_all_pipeline": CLEAN_ALL_PIPELINE_STEPS,
        "clean_all_counts": _maintenance_clean_all_counts(tasks, results),
        "progress_percent": round((_clean_all_finished_count(tasks) / total) * 100),
    }


def _clean_all_run_context(log, cancel_event, update_state, resume_snapshot, resume_requested) -> SimpleNamespace:
    """One invocation's task state and the helpers that change it.

    The helpers are closures with plain names, and the steps below unpack them,
    because existing source-text tests pin call forms such as
    ``if skip_completed_task("library_health"):``.
    """
    tasks = [dict(task) for task in (resume_snapshot.get("tasks") or _maintenance_initial_task_state())]
    task_index = {task["id"]: idx for idx, task in enumerate(tasks)}
    raw_results = resume_snapshot.get("results") if resume_requested else {}
    results: Dict[str, Any] = dict(raw_results) if isinstance(raw_results, dict) else {}
    total = len(tasks)
    run_started_at = time.time()

    def emit(current_id: str = "", message: str = ""):
        payload = _clean_all_progress_payload(tasks, results, total, current_id, message)
        if update_state:
            update_state(payload)

    def persist_checkpoint(status: str = "running", error: str = ""):
        last_run = _clean_all_checkpoint_record(tasks, results, run_started_at, resume_requested, status, error)
        _maintenance_save_last_report({"last_run": last_run}, log)
        if update_state:
            # The resumable position, also in the durable job record.
            update_state({"checkpoint": {
                "workflow": "maintenance-runner", "stage": status,
                "completed_task_ids": last_run["completed_task_ids"], "next_task": last_run["next_task"],
                "at": last_run["updated_at"]}})

    def skip_completed_task(task_id: str) -> bool:
        task = tasks[task_index[task_id]]
        if task.get("status") not in {"complete", "skipped"}:
            return False
        message = f"Resuming from checkpoint; {task['label']} already {task['status']}"
        log.append(f"[Clean All Resume] {message}.")
        emit(task_id, message)
        return True

    def set_task(task_id: str, status: str, detail: str = "", result: Any = None):
        if status == "running" and task_id in CLEAN_ALL_MUTATING_TASKS and update_state:
            # #317: from here a cancel may leave the library partly changed.
            update_state({"mutation_started": True})
        idx = task_index[task_id]
        tasks[idx] = {**tasks[idx], "status": status}
        if detail:
            tasks[idx]["detail"] = detail
        if result is not None:
            summary = _maintenance_task_result_summary(result)
            if summary:
                tasks[idx]["detail"] = summary
            results[task_id] = result
            if status in {"complete", "skipped"}:
                _maintenance_save_last_report({task_id: result}, log)
        emit(task_id, detail)
        persist_checkpoint('running')

    def ensure_not_cancelled():
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("cancelled")

    def finish_partial(failed_message: str, status: str = "partial") -> Dict[str, Any]:
        clean_counts = _maintenance_clean_all_counts(tasks, results)
        progress_percent = round((_clean_all_finished_count(tasks) / total) * 100)
        next_task = _clean_all_next_resume_task(tasks)
        if update_state:
            update_state(_clean_all_partial_payload(tasks, next_task, clean_counts, progress_percent, failed_message))
        persist_checkpoint(status, failed_message)  # D15: "cancelled" when the operator cancelled
        log.append(f"Clean All partially completed: {failed_message}")
        return {"ok": False, "partial": True, "status": status, "error": failed_message, "tasks": tasks, "results": results}

    return SimpleNamespace(
        log=log, cancel_event=cancel_event, update_state=update_state,
        resume_snapshot=resume_snapshot, resume_requested=resume_requested,
        tasks=tasks, task_index=task_index, results=results, total=total,
        emit=emit, persist_checkpoint=persist_checkpoint, skip_completed_task=skip_completed_task,
        set_task=set_task, ensure_not_cancelled=ensure_not_cancelled, finish_partial=finish_partial,
    )


def _clean_all_progress(run, task_id: str):
    return lambda updates: run.emit(task_id, _s(updates.get("current_result") or ""))


def _clean_all_library_health(run) -> Dict[str, Any]:
    """1. Library DB health establishes current duplicate and path state."""
    log, results, set_task, skip_completed_task = run.log, run.results, run.set_task, run.skip_completed_task
    if skip_completed_task("library_health"):
        return results.get("library_health") if isinstance(results.get("library_health"), dict) else {}
    set_task("library_health", "running", "Running DB health check")
    health = _library_health_payload(progress=_clean_all_progress(run, "library_health"))
    log.append(
        "[Library DB Health] "
        f"{health.get('duplicate_album_count', 0)} duplicate album group(s), "
        f"{health.get('rgid_duplicate_group_count', 0)} same Release Group ID group(s), "
        f"{health.get('orphaned_item_count', 0)} missing file row(s), "
        f"{health.get('empty_album_count', 0)} empty album row(s)."
    )
    set_task("library_health", "complete", "DB health report refreshed", health)
    return health


def _clean_all_missing_files(run, health) -> None:
    """2. Missing files are reported before mutation; DB rows are not blindly removed."""
    log, results, set_task, skip_completed_task = run.log, run.results, run.set_task, run.skip_completed_task
    if skip_completed_task("missing_files"):
        missing_summary = results.get("missing_files") if isinstance(results.get("missing_files"), dict) else {}
        if int(missing_summary.get("removed_db_rows") or 0) > 0:
            _library_health_payload(progress=_clean_all_progress(run, "library_health"))
        return
    set_task("missing_files", "running", "Reconciling missing file DB rows")
    missing_summary = _maintenance_remove_missing_file_rows(health, log)
    if int(missing_summary.get("removed_db_rows") or 0) > 0:
        _library_health_payload(progress=_clean_all_progress(run, "library_health"))
    skip_reason = _s(missing_summary.get("skip_reason") or "")
    log.append(
        f"[Missing Files Scan] {missing_summary['missing_files']} missing file row(s); "
        f"removed {missing_summary['removed_db_rows']} DB row(s)."
        + (f" skipped: {skip_reason}." if skip_reason else "")
    )
    set_task("missing_files", "complete", "Missing files reconciled", missing_summary)


def _clean_all_root_folder_repair(run) -> str:
    """3. Re-home root-level album/singleton folders missing their artist-folder
    wrapper before anything downstream assumes a clean two-level artist/album
    layout. Returns the failure text, or "" when the folder merges may run."""
    log, cancel_event, set_task = run.log, run.cancel_event, run.set_task
    if run.skip_completed_task("root_folder_repair"):
        return ""
    set_task("root_folder_repair", "running", "Repairing misplaced root-level folders")
    try:
        root_repair_result = _maintenance_root_folder_repair(
            log,
            cancel_event=cancel_event,
            progress=_clean_all_progress(run, "root_folder_repair"),
        )
    except Exception as ex:
        # #298 N5: one stuck folder no longer stops Clean All. The
        # failure is recorded, the layout-dependent folder merges
        # wait for the next run, every independent task still runs,
        # and the job ends partial (_clean_all_finish routes a failed
        # task through finish_partial, status "partial"), not failed.
        if _s(ex).strip().lower() == "cancelled" or (cancel_event and cancel_event.is_set()):
            raise
        root_repair_error = _s(ex) or "root folder repair failed"
        log.append(f"[root-folder-repair] failed: {root_repair_error}; continuing with the "
                   "tasks that do not depend on the folder layout.")
        set_task("root_folder_repair", "failed", f"Root folder repair failed: {root_repair_error}")
        return root_repair_error
    set_task(
        "root_folder_repair",
        "complete" if not root_repair_result.get("skipped") else "skipped",
        "Root folder repair complete",
        root_repair_result,
    )
    return ""


def _clean_all_artist_alias(run) -> None:
    """4. Resolve artist identity variants before album-level moves."""
    log, set_task, skip_completed_task = run.log, run.set_task, run.skip_completed_task
    if skip_completed_task("artist_alias"):
        return
    set_task("artist_alias", "running", "Checking MusicBrainz artist alias groups")
    try:
        alias_groups = _artist_id_alias_groups()
        alias_result = {
            "ok": True,
            "count": len(alias_groups),
            "groups": alias_groups[:50],
            "truncated": len(alias_groups) > 50,
            "final_summary": {"count": len(alias_groups)},
        }
        log.append(f"[Artist Alias Check] {len(alias_groups)} same-MusicBrainz artist alias group(s).")
        _maintenance_save_last_report({"artist_alias": alias_result}, log)
        set_task("artist_alias", "complete", "Artist alias report refreshed", alias_result)
    except Exception as ex:
        alias_result = {"ok": False, "count": 0, "error": str(ex)}
        log.append(f"[Artist Alias Check] skipped: {ex}")
        set_task("artist_alias", "skipped", "Artist alias check skipped", alias_result)


def _clean_all_artist_folder_merge(run, root_repair_error: str) -> None:
    log, tasks, task_index, set_task, skip_completed_task = run.log, run.tasks, run.task_index, run.set_task, run.skip_completed_task
    persist_checkpoint = run.persist_checkpoint
    if skip_completed_task("artist_folder_merge"):
        return
    if root_repair_error:
        set_task("artist_folder_merge", "failed",
                 "Not run: root folder repair failed; retried on the next run")
        return
    resume_op_id = _s(tasks[task_index["artist_folder_merge"]].get("operation_id")).strip()
    set_task("artist_folder_merge", "running", "Previewing artist folder consolidation by Artist MBID")
    # A running consolidation preview/apply owns the Preview
    # transactions; a Clean All preview would supersede them under it.
    if not resume_op_id and _running_job_of_type({"artist-folder-merge", "stamp-mbid-folders",
                                                  "artist-consolidation-preview",
                                                  "artist-consolidation-apply"}):
        set_task("artist_folder_merge", "skipped", "Artist folder merge already running")
        return
    if resume_op_id:
        log.append(
            f"[Clean All Resume] Artist folder merge: found a saved engine operation "
            f"({resume_op_id}) from before this run was interrupted; checking its status "
            f"before creating any new plan."
        )

    def _persist_artist_folder_merge_operation_id(op_id: str) -> None:
        idx = task_index["artist_folder_merge"]
        tasks[idx] = {**tasks[idx], "operation_id": op_id}
        persist_checkpoint("running")

    result = _maintenance_artist_folder_merge_step(
        log, run.cancel_event, str(MUSIC_ROOT),
        resume_operation_id=resume_op_id,
        on_operation_planned=_persist_artist_folder_merge_operation_id,
    )
    _clean_all_record_artist_folder_merge(run, result)


def _clean_all_record_artist_folder_merge(run, result) -> None:
    log, tasks, task_index, set_task = run.log, run.tasks, run.task_index, run.set_task
    renamed = int((result or {}).get("renamed") or 0) if isinstance(result, dict) else 0
    merged = int((result or {}).get("merged") or 0) if isinstance(result, dict) else 0
    _maintenance_save_last_report({"artist_folder_merge": result}, log)
    if (result or {}).get("error_code") == "artist_folder_mode_unsupported":
        # Decided gap, not a failure (TECHNICAL_DEBT): Clean All finishes without it.
        # The result has no counts, so set_task keeps the reason as the task's detail.
        tasks[task_index["artist_folder_merge"]].pop("operation_id", None)
        reason = _s(result.get("error"))
        # A "Not applied: …" reason already says it was skipped.
        lead = "" if reason.startswith("Not applied") else "skipped: "
        log.append(f"[Artist Folder Merge] {lead}{reason}")
        set_task("artist_folder_merge", "skipped", reason,
                 {"error_code": result["error_code"], "reason": reason})
    elif isinstance(result, dict) and result.get("ok") and result.get("preview_only"):
        tasks[task_index["artist_folder_merge"]].pop("operation_id", None)
        report = result.get("report") or {}
        ops = result.get("operation_ids") or []
        detail = (f"Preview: {report.get('album_moves', 0)} album move(s) in {len(ops)} batch(es) await approval; "
                  f"{len(result.get('unresolved') or [])} unresolved. Nothing was moved.")
        log.append(f"[Artist Folder Merge] {detail}")
        set_task("artist_folder_merge", "complete", detail,
                 {"preview_only": True, "operation_ids": ops, "report": report})
    elif (result or {}).get("ok", True):
        tasks[task_index["artist_folder_merge"]].pop("operation_id", None)
        set_task(
            "artist_folder_merge", "complete",
            f"Artist folder merge complete: {renamed} renamed, {merged} merged", result,
        )
    elif (result or {}).get("still_running"):
        # The engine operation's outcome is still genuinely
        # unresolved (Apply's response was lost and the poll
        # deadline was reached while status was still
        # "Running") -- this is not a failure of the merge
        # itself, just of Web Manager's ability to keep
        # watching it in this run. Raise into the existing
        # partial-run handling rather than marking it
        # "failed": the task stays "running" with its
        # operation_id intact (see _clean_all_handle_failure's
        # special-case guard for this task id), so a later
        # resume checks that same operation's authoritative
        # status instead of discarding it and creating a
        # duplicate one.
        raise RuntimeError(
            f"Artist folder merge: engine operation "
            f"{(result or {}).get('operation_id', '')} is still in progress; will be "
            f"reconciled on the next run."
        )
    else:
        tasks[task_index["artist_folder_merge"]].pop("operation_id", None)
        set_task(
            "artist_folder_merge", "failed",
            f"Artist folder merge failed: {(result or {}).get('error', '')}", result,
        )


def _clean_all_release_group_merge(run, root_repair_error: str) -> None:
    """5. Release Group ID drives album-folder consolidation."""
    set_task, skip_completed_task = run.set_task, run.skip_completed_task
    if skip_completed_task("release_group_merge"):
        return
    if root_repair_error:
        set_task("release_group_merge", "failed",
                 "Not run: root folder repair failed; retried on the next run")
        return
    set_task("release_group_merge", "running", "Merging duplicate Release Group album folders")
    result = _maintenance_release_group_merge(
        run.log,
        cancel_event=run.cancel_event,
        progress=_clean_all_progress(run, "release_group_merge"),
    )
    set_task("release_group_merge", "complete" if not result.get("skipped") else "skipped", "Release Group merge complete", result)


def _clean_all_track_scan(run) -> None:
    """6. Full duplicate scan and verified duplicate cleanup."""
    set_task, skip_completed_task = run.set_task, run.skip_completed_task
    if skip_completed_task("duplicates"):
        return
    set_task("duplicates", "running", "Running full duplicate track scan")
    result = _maintenance_full_duplicate_scan(
        run.log,
        cancel_event=run.cancel_event,
        progress=_clean_all_progress(run, "duplicates"),
    )
    set_task("duplicates", "complete" if not result.get("skipped") else "skipped", "Duplicate track scan complete", result)


def _clean_all_folder_scan(run) -> list:
    """7. Placeholder scan stays diagnostic after RGID repair; no blind rename."""
    set_task = run.set_task
    if run.skip_completed_task("folder_scan"):
        # #533 item 8: already scanned on a prior run; don't repeat it. Only the
        # row count feeds folder_safe_renames, so return a count-accurate stub.
        saved = run.results.get("folder_scan") if isinstance(run.results.get("folder_scan"), dict) else {}
        return [None] * int(saved.get("skipped_unsafe") or saved.get("total") or 0)
    set_task("folder_scan", "running", "Scanning remaining folder placeholder names")
    scan_meta: Dict[str, Any] = {}
    rows = _scan_folder_name_placeholders(
        progress=_clean_all_progress(run, "folder_scan"),
        cancel_event=run.cancel_event,
        scan_meta=scan_meta,
    )
    folder_scan_result = {
        "total": len(rows),
        "safe_rename": 0,
        "skipped_unsafe": len(rows),
        "final_summary": _folder_placeholder_summary(
            rows,
            total_scanned=scan_meta.get("total_folders_scanned"),
        ),
    }
    run.log.append(
        f"[Folder Name Scan] {len(rows)} placeholder folder(s) remain after identity repair; "
        "unresolved folders were left for review/submission instead of blind rename."
    )
    set_task("folder_scan", "complete", "Folder placeholder scan complete", folder_scan_result)
    return rows


def _clean_all_folder_safe_renames(run, rows) -> None:
    if run.skip_completed_task("folder_safe_renames"):  # #533 item 8: don't repeat on resume
        return
    run.set_task("folder_safe_renames", "skipped", "Placeholder-only renames disabled; Release Group merge handles resolvable IDs", {
        "renamed": 0,
        "skipped_unsafe": len(rows),
        "final_summary": {"renamed": 0, "skipped_unsafe": len(rows)},
    })


def _clean_all_artwork(run) -> None:
    """8. Artwork and genres run after filesystem consolidation."""
    log, cancel_event, set_task = run.log, run.cancel_event, run.set_task
    if run.skip_completed_task("artwork"):
        return
    if _running_job_of_type({"fetch-missing-art", "album-art-rebuild"}):
        set_task("artwork", "skipped", "Artwork job already running")
        return
    set_task("artwork", "running", "Fetching missing artwork only")
    child_id = _maintenance_extract_child_job_id(start_fetch_missing_art({}))
    result = _wait_for_child_job(child_id, log, cancel_event, prefix="artwork", timeout=3600)
    set_task("artwork", "complete", "Missing artwork fetch complete", result)


def _clean_all_genres(run) -> None:
    log, cancel_event, set_task = run.log, run.cancel_event, run.set_task
    if run.skip_completed_task("genres"):
        return
    if _running_job_of_type({"fix-genres"}):
        set_task("genres", "skipped", "Genre tagging already running")
        return
    set_task("genres", "running", "Tagging missing genres only")
    child_id = _maintenance_extract_child_job_id(start_library_fix_genres({"force": False, "use_ai": False}))
    result = _wait_for_child_job(child_id, log, cancel_event, prefix="genres", timeout=3600)
    set_task("genres", "complete", "Missing genre tagging complete", result)


def _clean_all_final_verification(run) -> None:
    """9. Final verification reports remaining identity and path issues."""
    set_task = run.set_task
    if run.skip_completed_task("final_verification"):
        return
    set_task("final_verification", "running", "Verifying final cleanup state")
    result = _maintenance_final_verification(
        run.log,
        cancel_event=run.cancel_event,
        progress=_clean_all_progress(run, "final_verification"),
    )
    set_task("final_verification", "complete", "Final verification complete", result)


def _clean_all_stale_jobs(run) -> None:
    set_task = run.set_task
    set_task("stale_jobs", "running", "Pruning stale completed job history")
    jobs.prune_finished(max_age_seconds=21600, metadata_max_age_seconds=604800, max_finished=250)
    stale_result = {"pruned": True, "removed_running_jobs": 0}
    run.log.append("[Stale Job Cleanup] pruned old finished jobs within retention limits.")
    set_task("stale_jobs", "complete", "Old successful job history pruned", stale_result)


def _clean_all_playlist_refs(run) -> None:
    set_task = run.set_task
    set_task("playlist_refs", "running", "Checking playlist references")
    playlist_report = playlist_sync_status_payload()
    run.log.append(
        "[Playlist Reference Check] "
        f"enabled={bool(playlist_report.get('enabled'))}, "
        f"running={bool(playlist_report.get('running'))}."
    )
    set_task("playlist_refs", "complete", "Playlist reference status checked", playlist_report)


def _clean_all_finish(run) -> Dict[str, Any]:
    log, tasks, results, update_state, persist_checkpoint = run.log, run.tasks, run.results, run.update_state, run.persist_checkpoint
    failed_tasks = [task["label"] for task in tasks if task["status"] == "failed"]
    if failed_tasks:
        return run.finish_partial("Finished with failed task(s): " + ", ".join(failed_tasks))
    if update_state:
        update_state(_clean_all_complete_payload(tasks, results, run.total))
    persist_checkpoint("complete")
    log.append("Clean All complete.")
    return {"ok": True, "tasks": tasks, "results": results}


def _clean_all_run_steps(run) -> Dict[str, Any]:
    """The pipeline: its order, and a cancel check before every task."""
    ensure_not_cancelled = run.ensure_not_cancelled
    ensure_not_cancelled()
    health = _clean_all_library_health(run)
    ensure_not_cancelled()
    _clean_all_missing_files(run, health)
    ensure_not_cancelled()
    root_repair_error = _clean_all_root_folder_repair(run)
    ensure_not_cancelled()
    _clean_all_artist_alias(run)
    ensure_not_cancelled()
    _clean_all_artist_folder_merge(run, root_repair_error)
    ensure_not_cancelled()
    _clean_all_release_group_merge(run, root_repair_error)
    ensure_not_cancelled()
    _clean_all_track_scan(run)
    ensure_not_cancelled()
    rows = _clean_all_folder_scan(run)
    ensure_not_cancelled()
    _clean_all_folder_safe_renames(run, rows)
    ensure_not_cancelled()
    _clean_all_artwork(run)
    ensure_not_cancelled()
    _clean_all_genres(run)
    ensure_not_cancelled()
    _clean_all_final_verification(run)
    ensure_not_cancelled()
    _clean_all_stale_jobs(run)
    ensure_not_cancelled()
    _clean_all_playlist_refs(run)
    return _clean_all_finish(run)


def _clean_all_handle_failure(run, exc: Exception) -> Dict[str, Any]:
    """Called from the job's except block; the final bare raise re-raises exc."""
    log, tasks, results, update_state, set_task = run.log, run.tasks, run.results, run.update_state, run.set_task
    persist_checkpoint, finish_partial = run.persist_checkpoint, run.finish_partial
    failed_message = _s(exc) or "maintenance failed"
    cancelled = failed_message.strip().lower() == "cancelled" or bool(run.cancel_event and run.cancel_event.is_set())
    completed_before_failure = sum(1 for task in tasks if task["status"] in {"complete", "skipped"})
    running_task = next((task for task in tasks if task["status"] == "running"), None)
    # Clean All resume reattachment: a running_task carrying a saved
    # artist-folder-merge operation_id is not a crash -- it is a
    # real engine operation whose outcome is still genuinely
    # unresolved (see the "still_running" raise above). Forcing it
    # to "failed" here would make the next resume treat a
    # possibly-still-active or already-completed engine operation
    # as conclusively dead and start a duplicate one; leave it
    # "running" (with operation_id intact) so resume checks its
    # authoritative transaction status first.
    if running_task and not (running_task.get("id") == "artist_folder_merge" and running_task.get("operation_id")):
        set_task(running_task["id"], "failed", failed_message)
    if completed_before_failure > 0:
        return finish_partial(failed_message, "cancelled" if cancelled else "partial")
    if update_state:
        payload = _clean_all_failed_payload(tasks, results, run.total, running_task, failed_message)
        if cancelled:  # cancelled before any task finished: not a failure
            payload.update(maintenance_status="cancelled", current_task="Clean All cancelled")
        update_state(payload)
    persist_checkpoint("cancelled" if cancelled else "failed", failed_message)
    log.append(f"Clean All failed: {failed_message}")
    raise


def _clean_all_execute(run) -> Dict[str, Any]:
    log, resume_requested, resume_snapshot = run.log, run.resume_requested, run.resume_snapshot
    log.append("Clean All started.")
    if resume_requested:
        log.append(
            "[Clean All Resume] Resuming from checkpoint: "
            f"{resume_snapshot.get('completed_count', 0)} completed task(s); "
            f"next: {resume_snapshot.get('next_task_label') or 'next pending task'}."
        )
    run.emit("", "Resuming Clean All" if resume_requested else "Starting Clean All")
    run.persist_checkpoint("running")
    try:
        return _clean_all_run_steps(run)
    except Exception as exc:
        return _clean_all_handle_failure(run, exc)


@app.get("/api/transactions/settings")
def api_transaction_settings():
    return jsonify({"ok": True, "settings": transactions.settings()})


@app.post("/api/transactions/settings")
def api_transaction_settings_save():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Send the settings as a JSON object."}), 400
    # D8: refused, never clamped. The text comes from the validator, not from
    # an exception, so no exception text can reach the response.
    _values, problem = validated_settings(payload)
    if problem:
        return jsonify({"ok": False, "error": problem, "code": "invalid_setting"}), 400
    try:
        settings = transactions.save_settings(payload)
    except Exception as ex:
        _app_logger.warning("Could not save transaction settings: %s", type(ex).__name__)
        return jsonify({"ok": False, "error": "Could not save transaction settings."}), 400
    return jsonify({"ok": True, "settings": settings})


@app.get("/api/transactions")
def api_transactions_list():
    # SEC-002 Wave 16 final review: this previously fell back to
    # composite_workflows.list_transactions() (browsing the ENTIRE engine
    # TransactionStore, across every mutation family and every
    # operation ever run, not just this session's own) whenever the local
    # list was empty. Nothing in the frontend calls this fallback --
    # AlbumCleanupModal only ever reads the transaction embedded directly
    # in its own Plan/Apply responses -- so it was unused, unjustified
    # attack surface (unbounded server-side path/metadata exposure for no
    # product benefit). Kept local-only until a real feature needs it.
    rows, total = transactions.list(
        offset=_transaction_int_arg("offset", 0, 0, 1_000_000),
        limit=_transaction_int_arg("limit", 50, 1, 500),
        status=str(request.args.get("status") or ""),
        operation=str(request.args.get("operation") or ""),
        query=str(request.args.get("q") or ""),
        job=str(request.args.get("job") or ""),
        # A list row omits rollback.operations; judge from the full record.
        rollback_fields=_rollback_fields,
    )
    overlay_running_jobs(rows, keys=("status", "counts"))
    return jsonify({"ok": True, "transactions": rows, "total": total})


@app.get("/api/transactions/<transaction_id>")
def api_transaction_detail(transaction_id):
    # SEC-002 Wave 16 final review: same rationale as api_transactions_list
    # above -- the engine get_transaction() fallback here was unused dead
    # surface (AlbumCleanupModal reads plan.transaction /
    # applyResult directly from the Plan/Apply responses, never a separate
    # GET). Kept local-only; add a properly scoped fallback if a real
    # feature needs to poll a specific known engine transaction by ID.
    try:
        tx = transactions.get(
            transaction_id,
            offset=_transaction_int_arg("offset", 0, 0, 1_000_000),
            limit=_transaction_int_arg("limit", 100, 1, 1000),
        )
        overlay_running_jobs([tx])
        tx.setdefault("rollback", {}).update(_rollback_fields(tx))
        tx["cancel"] = transaction_cancel_eligibility(tx)  # #356
        return jsonify({"ok": True, "transaction": tx})
    except KeyError:
        return jsonify({"ok": False, "error": "Transaction not found"}), 404


@app.get("/api/transactions/<transaction_id>/rollback-preview")
def api_transaction_rollback_preview(transaction_id):
    """What a rollback of this transaction would do, read-only (Q1b-D11), plus
    the same ``rollback.allowed`` verdict as the detail. ``preview`` is null for
    a family without a preview executor (today only confirmed imports have one)."""
    try:
        tx = transactions.get(transaction_id)
    except KeyError:
        return jsonify({"ok": False, "error": "Transaction not found"}), 404
    rollback = {**(tx.get("rollback") or {}), **_rollback_fields(tx)}
    rollback.pop("operations", None)
    preview = None
    if (tx.get("metadata") or {}).get("mutation_family") == composite_workflows.CONFIRMED_IMPORT_FAMILY:
        try:
            preview = composite_workflows.preview_import_rollback(transaction_id)
        except (BeetsError, BeetsUnavailableError) as exc:
            return jsonify({"ok": False, "error": "Beets did not answer the rollback preview.",
                            "code": exc.error_code or "beets_unavailable"}), 503
    return jsonify({"ok": True, "transaction_id": transaction_id, "rollback": rollback, "preview": preview})


@app.post("/api/transactions/<transaction_id>/approve")
def api_transaction_approve(transaction_id):
    """Approve a Preview transaction (compare-and-set, LT-16). Any other
    status -- Completed, Failed, Rolled Back, Cancelled, Running, Recovery
    Required, or already Approved -- is refused, so a finished or failed
    mutation can never be re-opened and applied again.

    An album cleanup plan that deletes the album's files additionally needs
    the explicit phrase in the body (confirm_delete_files="DELETE ALBUM
    FILES"); approving it here is otherwise refused, never implied (F5)."""
    payload = request.get_json(silent=True) or {}
    try:
        current_tx = transactions.get(transaction_id)
    except KeyError:
        return jsonify({"ok": False, "error": "Transaction not found"}), 404
    meta = current_tx.get("metadata") or {}
    if (meta.get("mutation_family") == composite_workflows.ALBUM_CLEANUP_FAMILY and meta.get("delete_files")
            and payload.get("confirm_delete_files") != composite_workflows.DELETE_ALBUM_FILES_CONFIRMATION):
        return jsonify({"ok": False, "code": "confirmation_required",
                        "error": "This album cleanup deletes files; approving it needs confirm_delete_files="
                                 f"\"{composite_workflows.DELETE_ALBUM_FILES_CONFIRMATION}\"."}), 400
    try:
        tx = transactions.transition(transaction_id, "Preview", "Approved",
                                     metadata={"approved_by": "operator (transactions approve route)"})
        if tx is None:
            current = transactions.get(transaction_id).get("status")
            return jsonify({"ok": False, "code": "not_preview",
                            "error": f"Only a Preview transaction can be approved (this one is {current})."}), 409
    except KeyError:
        return jsonify({"ok": False, "error": "Transaction not found"}), 404
    return jsonify({"ok": True, "transaction": tx})


@app.post("/api/transactions/<transaction_id>/cancel")
def api_transaction_cancel(transaction_id):
    # Compare-and-set (#187 F-6): only a not-yet-started transaction can be
    # cancelled, so a cancel racing an apply never overwrites its outcome.
    try:
        for expected in CANCELLABLE_STATUSES:
            tx = transactions.transition(transaction_id, expected, "Cancelled")
            if tx is not None:
                return jsonify({"ok": True, "transaction": tx})
        tx = transactions.get(transaction_id)
    except KeyError:
        return jsonify({"ok": False, "error": "Transaction not found"}), 404
    # One rule with the detail payload's "cancel" field (#356).
    eligibility = transaction_cancel_eligibility(tx)
    if eligibility["mode"] == "engine":
        return _cancel_engine_mbsync(transaction_id, eligibility["engine_operation_id"])
    return jsonify({"ok": False, "code": "not_cancellable",
                    "error": eligibility["reason"] if not eligibility["allowed"]
                    else "The transaction changed while it was being cancelled; try again."}), 409


def _cancel_engine_mbsync(transaction_id: str, engine_op: str):
    """#326 F6: stop a library sync Beets is still running, also one a
    restart orphaned, by the operation id its transaction recorded. Beets
    stops after the album it is on; synced albums keep their changes."""
    try:
        composite_workflows.beets_adapter.cancel_mbsync_library(engine_op)
    except BeetsError as ex:
        if ex.error_code == "NOT_RUNNING":
            return jsonify({"ok": False, "code": "engine_not_running",
                            "error": "Beets is no longer running this sync; nothing to cancel."}), 409
        return jsonify({"ok": False, "code": "engine_unavailable",
                        "error": f"Beets did not take the cancel ({ex.error_code})."}), 503
    transactions.append_log(transaction_id, f"Cancel sent to Beets operation {engine_op}: it stops after "
                                            "the album it is on; albums already synced keep their changes.")
    return jsonify({"ok": True, "code": "engine_cancelling", "engine_operation_id": engine_op}), 202


def _item_file_replacement_response(fn, transaction_id, *, rollback_family=None):
    """Run an engine-backed apply/rollback (item-file replacement, reviewed
    duplicate cleanup) with the same error mapping as the item replacement
    routes (no raw engine text leaks): every raised exception gets the
    controlled contract of cleanup_service.controlled_apply_error (#220), or
    of controlled_rollback_error when ``rollback_family`` is given (#227)."""
    try:
        res = fn(transaction_id)
    except Exception as exc:
        if rollback_family is None:
            body, status = controlled_apply_error(exc, transaction_id)
        else:
            body, status = controlled_rollback_error(
                exc, transaction_id, lock_before_write=rollback_family in _ROLLBACK_LOCKS_BEFORE_WRITE)
        return jsonify(body), status
    if rollback_family is not None and not res.get("ok") and res.get("status") == "Recovery Required":
        res = {**res, "mutated": True}  # #228 F3: it ran, then failed verification
    refused = ("not_approved", "already_applied", "rollback_not_eligible", "rollback_deferred", "conflict",
               "undo_owned_elsewhere", "rollback_refused")
    if rollback_family == composite_workflows.ALBUM_RELOCATION_FAMILY:
        refused += composite_workflows.RELOCATION_ROLLBACK_REFUSALS  # the album changed since
    status_code = 200 if res.get("ok") else (409 if res.get("code") in refused else 400)
    return jsonify(res), status_code


#: A follow-up claim older than this is from a request that died; the next
#: request takes it over (R3).
_FOLLOWUP_LEASE_SECONDS = 120.0


def _claimed_at(value: Any) -> float:
    """A follow-up claim's time; anything unreadable counts as long expired
    (security I1)."""
    try:
        when = float(value)
    except (TypeError, ValueError):
        return 0.0
    return when if math.isfinite(when) else 0.0


def _followup_step(transaction_id: str, token: str,
                   step: Callable[[Dict[str, Any], Dict[str, Any]], None]) -> bool:
    """Run one follow-up step fenced by this request's claim: under the store
    lock, only while ``token`` still holds the claim, with the step's side
    effect (a History or Review write) and its recorded outcome in the same
    locked change. A request whose lease another one took over writes
    nothing (#893 review F5, QA F7). ``step(tx, followup)`` updates
    ``followup`` in place. False when the claim was lost."""
    def change(tx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        followup = dict((tx.get("metadata") or {}).get("rollback_followup") or {})
        if followup.get("claim") != token:
            return None
        step(tx, followup)
        return {"metadata": {"rollback_followup": followup}}

    try:
        return transactions.mutate(transaction_id, change) is not None
    except KeyError:
        return False


def _run_rollback_followup(transaction_id: str) -> Optional[Dict[str, Any]]:
    """Drop a rolled-back import's Recently Imported row and put its source
    back in Review, once (QA-N4).

    Runs only while the rollback's own record says the follow-up is pending
    (``metadata.rollback_followup.pending``, written with the rollback), so a
    rollback from before that mark is never taken for an interrupted one
    (N11). The claim is a compare-and-set under the store lock (R3), and
    every step runs fenced by it (``_followup_step``). The History row to
    remove is pinned before it is removed (``history_target``), so a retry
    after a crash removes no second row (F5). Each step's outcome is kept;
    ``done`` only when both are final, so a transient failure is retried
    (R4). Returns the requeue result, or None when this request ran nothing."""
    token, now = uuid.uuid4().hex, time.time()

    def claim(tx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        followup = (tx.get("metadata") or {}).get("rollback_followup")
        if not isinstance(followup, dict) or not followup.get("pending"):
            return None
        if followup.get("claim") and now - _claimed_at(followup.get("claimed_at")) < _FOLLOWUP_LEASE_SECONDS:
            return None
        return {"metadata": {"rollback_followup": {**followup, "claim": token, "claimed_at": now}}}

    try:
        if transactions.mutate(transaction_id, claim) is None:
            return None
    except KeyError:
        return None

    def history_failed(followup: Dict[str, Any], ex: Exception) -> None:
        followup["history"] = "failed"
        _app_logger.warning("Could not update Recently Imported after a rollback: %s", type(ex).__name__)

    def pin_history(tx: Dict[str, Any], followup: Dict[str, Any]) -> None:
        if followup.get("history") in ("done", "not_applicable") or followup.get("history_target"):
            return
        meta = tx.get("metadata") or {}
        # A legacy row (no transaction id) is matched by release and folder,
        # but only for a transaction recorded before rows were keyed.
        legacy = {} if meta.get("history_keyed") else composite_workflows._recent_import_key(
            meta, (meta.get("rollback_result") or {}).get("removed"))
        try:
            target = _recent_import_target(transaction_id, legacy.get("mb_albumid") or "",
                                           legacy.get("aldir") or "")
        except Exception as ex:  # history only: never fails the rollback
            history_failed(followup, ex)
            return
        if target is None:
            followup["history"] = "not_applicable"
        else:
            followup["history_target"] = target

    def remove_history(tx: Dict[str, Any], followup: Dict[str, Any]) -> None:
        if followup.get("history") in ("done", "not_applicable") or not followup.get("history_target"):
            return
        try:
            _forget_recent_import_target(followup["history_target"])
            followup["history"] = "done"
        except Exception as ex:
            history_failed(followup, ex)

    def requeue(tx: Dict[str, Any], followup: Dict[str, Any]) -> None:
        previous = followup.get("requeue")
        if not isinstance(previous, dict) or previous.get("reason") == "requeue_failed":
            followup["requeue"] = _requeue_rolled_back_import(transaction_id, tx.get("metadata") or {})

    def finish(tx: Dict[str, Any], followup: Dict[str, Any]) -> None:
        outcome = followup.get("requeue") if isinstance(followup.get("requeue"), dict) else {}
        done = followup.get("history") in ("done", "not_applicable") and bool(outcome) \
            and outcome.get("reason") != "requeue_failed"
        followup.update(pending=not done, done=done)
        followup.pop("claim", None)
        followup.pop("claimed_at", None)

    for step in (pin_history, remove_history, requeue, finish):
        if not _followup_step(transaction_id, token, step):
            return None  # another request took the follow-up over
    try:
        outcome = (transactions.get(transaction_id).get("metadata") or {}).get("rollback_followup") or {}
    except KeyError:
        return None
    return outcome.get("requeue") if isinstance(outcome.get("requeue"), dict) else None


def _rollback_import_and_history(transaction_id: str) -> Dict[str, Any]:
    """Roll back a confirmed import, then run its follow-up: drop its
    Recently Imported row (Q1b-D13) and put its source folder back in Review
    when that restores the pre-import state (``review_requeue``).

    A repeated rollback is refused and changes nothing in the library; if a
    crash stopped the follow-up after the rollback was recorded, that request
    still finishes it (see ``_run_rollback_followup``)."""
    res = composite_workflows.rollback_import_folder(transaction_id)
    requeue = _run_rollback_followup(transaction_id)
    if requeue is None:
        if not res.get("ok"):
            res["returned_to_review"] = False  # the frontend contract (#895): always present
            return res
        requeue = _review_requeue_result("not_requeued", "already_rolled_back", "")
    res["review_requeue"] = requeue
    # The frontend contract (#895): a boolean, plus the additive reason code.
    res["returned_to_review"] = requeue["status"] == "requeued"
    res["review_return_reason"] = requeue["reason"]
    return res


#: Why a rolled-back import's source did or did not go back to Review.
_REQUEUE_MESSAGES = {
    "requeued": "The source folder is back in the Review queue.",
    "move_mode": "The import moved the source files into the library, so there is no source folder to review.",
    "in_place": "The import used files already in the library, so there is no source folder to review.",
    "source_missing": "The source folder no longer exists.",
    "outside_downloads": "The source folder is not under an allowed downloads folder.",
    "already_in_review": "The source folder is already in the Review queue.",
    "already_rolled_back": "This import was already rolled back; nothing changed.",
    "requeue_failed": "The source folder could not be added back to the Review queue.",
}


def _review_requeue_result(status: str, reason: str, folder: str) -> Dict[str, Any]:
    message = _REQUEUE_MESSAGES[reason]
    if status != "requeued" and reason != "already_rolled_back":
        message += " To review it again, re-run Import Source on its folder."
    return {"status": status, "reason": reason, "folder": folder, "message": message}


def _requeue_rolled_back_import(transaction_id: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    """Re-add the Pending Review row a rolled-back confirmed import removed, so
    the undo restores the pre-import state. Only when the import copied (not
    moved, not in place), its source folder still exists under an allowed
    downloads root, and Review has no row for that folder yet. Written through
    the Review queue's own writer; a replay finds the row and adds none."""
    source = meta.get("source_folder") or meta.get("paths") or meta.get("path") or ""
    folder = _s(source[0] if isinstance(source, list) and len(source) == 1 else source)
    if meta.get("in_place") is True:
        return _review_requeue_result("not_requeued", "in_place", folder)
    if meta.get("use_move") is True:
        return _review_requeue_result("not_requeued", "move_mode", folder)
    if not folder or not os.path.isdir(folder):
        return _review_requeue_result("not_requeued", "source_missing", folder)
    path = Path(folder)
    if not any(_path_is_under(path, root) and path.resolve(strict=False) != root.resolve(strict=False)
               for root in DOWNLOADS_ALLOWED_ROOTS):
        return _review_requeue_result("not_requeued", "outside_downloads", folder)
    try:
        wanted = os.path.normcase(os.path.normpath(os.path.abspath(folder)))
        rows = _load_pending_reviews(prune_resolved=False, strict=True)
        if any(os.path.normcase(os.path.normpath(os.path.abspath(_s(r.get("path"))))) == wanted
               for r in rows if isinstance(r, dict)):
            return _review_requeue_result("not_requeued", "already_in_review", folder)
        added = _add_to_pending(folder, {}, evidence={"requeued_after_rollback": transaction_id})
    except Exception as ex:
        _app_logger.warning("Could not re-queue a rolled-back import for review: %s", type(ex).__name__)
        added = False
    if not added:
        return _review_requeue_result("not_requeued", "requeue_failed", folder)
    try:
        transactions.append_log(transaction_id, f"Put the source folder back in the Review queue: {folder}")
    except KeyError:
        pass
    return _review_requeue_result("requeued", "requeued", folder)

#: Engine-backed transaction families: (apply, rollback). Each apply needs an
#: Approved transaction, holds its durable resource locks, records the engine
#: request first and verifies afterwards; see backend/transaction_recovery.py.
#: A single dispatch table feeds both the generic routes and rollback_eligibility().
_ENGINE_FAMILIES = {
    composite_workflows.ITEM_FILE_REPLACEMENT_FAMILY: (composite_workflows.apply_track_replacement,
                                                       composite_workflows.rollback_track_replacement),
    composite_workflows.TRACK_QUARANTINE_FAMILY: (composite_workflows.apply_track_quarantine,
                                                  composite_workflows.rollback_track_quarantine),
    duplicate_cleanup.REVIEWED_CLEANUP_FAMILY: (duplicate_cleanup.apply_reviewed_cleanup,
                                                duplicate_cleanup.rollback_reviewed_cleanup),
    album_row_merge.ALBUM_ROW_MERGE_FAMILY: (album_row_merge.apply_album_row_merge,
                                             album_row_merge.rollback_album_row_merge),
    untracked_recovery.ATTACH_FAMILY: (untracked_recovery.apply_recovery, untracked_recovery.rollback_recovery),
    untracked_recovery.QUARANTINE_FAMILY: (untracked_recovery.apply_recovery, untracked_recovery.rollback_recovery),
    untracked_recovery.ATTACH_ALBUM_FAMILY: (untracked_recovery.apply_recovery, untracked_recovery.rollback_recovery),
    composite_workflows.ALBUM_CLEANUP_FAMILY: (composite_workflows.apply_album_cleanup,
                                               composite_workflows.rollback_album_cleanup),
    # Apply runs from the artwork upload/URL job (it needs the image bytes);
    # the generic apply route refuses it with image_unavailable.
    composite_workflows.ALBUM_ART_REPLACE_FAMILY: (composite_workflows.apply_album_art_replace,
                                                   composite_workflows.rollback_album_art_replace),
    # Album rename / move to library: the rename and move-to-library jobs
    # plan, approve (the operator's click) and apply it themselves.
    composite_workflows.ALBUM_RELOCATION_FAMILY: (composite_workflows.apply_album_relocation,
                                                  composite_workflows.rollback_album_relocation),
    composite_workflows.ALBUM_ARTWORK_FETCH_FAMILY: (composite_workflows.apply_album_artwork_fetch,
                                                     composite_workflows.rollback_album_artwork_fetch),
    composite_workflows.ALBUM_ARTWORK_FAMILY: (composite_workflows.apply_album_artwork,
                                               composite_workflows.rollback_album_artwork),
    composite_workflows.ALBUM_MAINTENANCE_FAMILY: (composite_workflows.apply_album_maintenance,
                                                  composite_workflows.rollback_album_maintenance),
    composite_workflows.CONFIRMED_IMPORT_FAMILY: (composite_workflows.apply_confirmed_import,
                                                  _rollback_import_and_history),
}


#: Families applied only by their own workflow (the generic apply route
#: would skip its re-validation), whose rollback this route still offers
#: (#318). Eligibility follows the engine-family rule.
_ROLLBACK_ONLY_FAMILIES = {
    composite_workflows.ALBUM_METADATA_FAMILY: composite_workflows.rollback_album_metadata,
    composite_workflows.ITEM_METADATA_FAMILY: composite_workflows.rollback_item_metadata,
    composite_workflows.GENRE_REPAIR_FAMILY: composite_workflows.rollback_album_genre_repair,
    composite_workflows.ALBUM_MB_TRACK_REPAIR_FAMILY: composite_workflows.rollback_album_mb_track_repair,
    # The apply runs from the artist-folder job as well, but its rollback is
    # the generic route's (C3): files must move back to the plan's paths.
    "artist_folder_reconcile_v1": composite_workflows.rollback_artist_folder_reconcile,
}

#: The ``engine_result`` key each executor's rollback requires (#245 F1): a
#: result without it (an apply that failed before the engine answered) is
#: refused as not_applied by the executor, so the verdict says so too.
_ROLLBACK_EVIDENCE_KEY = {
    composite_workflows.ITEM_FILE_REPLACEMENT_FAMILY: "quarantine_id",
    composite_workflows.TRACK_QUARANTINE_FAMILY: "quarantine_id",
    duplicate_cleanup.REVIEWED_CLEANUP_FAMILY: "quarantine_id",
    album_row_merge.ALBUM_ROW_MERGE_FAMILY: "merge_id",
    untracked_recovery.ATTACH_FAMILY: "record_id",
    untracked_recovery.QUARANTINE_FAMILY: "record_id",
    untracked_recovery.ATTACH_ALBUM_FAMILY: "record_id",
    composite_workflows.ALBUM_ART_REPLACE_FAMILY: "art_id",
    composite_workflows.ALBUM_ARTWORK_FAMILY: "art_id",
    composite_workflows.ALBUM_ARTWORK_FETCH_FAMILY: "art_id",
    composite_workflows.ALBUM_MAINTENANCE_FAMILY: "album_row_id",
    composite_workflows.CONFIRMED_IMPORT_FAMILY: "album_id",
    composite_workflows.ITEM_METADATA_FAMILY: "before_state",
    composite_workflows.GENRE_REPAIR_FAMILY: "before_state",
    composite_workflows.ALBUM_MB_TRACK_REPAIR_FAMILY: "album_identity",
    composite_workflows.ALBUM_RELOCATION_FAMILY: "after",
}


def _rollback_evidence_available(family: str, engine: Any) -> bool:
    """Whether ``engine_result`` holds what the family's executor needs.

    Eligibility must not promise a rollback the executor will refuse (C1):
    every condition here mirrors the executor's own ``rollback_unavailable``
    gate. A result that merely exists is not proof of a usable snapshot.
    """
    if not isinstance(engine, dict) or not engine:
        return False
    key = _ROLLBACK_EVIDENCE_KEY.get(family)
    if key and not engine.get(key):
        return False
    if family == composite_workflows.CONFIRMED_IMPORT_FAMILY:
        try:
            album_id = int(engine.get("album_id") or 0)
        except (TypeError, ValueError):
            return False
        item_ids = [i for i in (engine.get("item_ids") or []) if str(i).strip()]
        return bool(album_id and item_ids)
    if family == composite_workflows.ITEM_METADATA_FAMILY:
        before = engine.get("before_state")
        return isinstance(before, dict) and bool(before.get("items"))
    if family == composite_workflows.GENRE_REPAIR_FAMILY:
        before = engine.get("before_state")
        return isinstance(before, dict) and bool(before.get("album") or before.get("items"))
    return True

#: Families whose rollback executor acquires its resource locks before any
#: engine call or store write, so a ResourceLockConflictError from it proves
#: nothing changed (#227). The item replacement, track quarantine and reviewed
#: cleanup rollbacks take no lock, so a conflict from them proves nothing.
_ROLLBACK_LOCKS_BEFORE_WRITE = frozenset({
    album_row_merge.ALBUM_ROW_MERGE_FAMILY, untracked_recovery.ATTACH_FAMILY,
    untracked_recovery.QUARANTINE_FAMILY, untracked_recovery.ATTACH_ALBUM_FAMILY,
    composite_workflows.ALBUM_RELOCATION_FAMILY,
})


#: Folder cleanup: rollback goes to its engine executor, apply stays on the
#: folder cleanup / Clean All paths (they approve the preview themselves).
FOLDER_CLEANUP_FAMILY = "folder_cleanup_v1"


#: Operation types the local (non-engine) rollback below can restore.
_LOCAL_ROLLBACK_OPS = frozenset({"metadata_restore", "recording_id_restore", "album_attach_undo"})


def rollback_eligibility(tx: Dict[str, Any]) -> Dict[str, Any]:
    """Would POST /api/transactions/<id>/rollback accept ``tx`` now? (#228)

    Mirrors, without changing, the gate that route and the engine rollback
    executors apply, so the UI reads it instead of copying it:

    * folder cleanup: needs ``metadata.engine_result`` and status Completed,
      Failed (a part-way apply), Partially Rolled Back (retry the rest), or
      Running with an unfinished ``rollback_request`` (a resumable crash);
    * engine family (``_ENGINE_FAMILIES``): needs ``metadata.engine_result``
      and a status an apply leaves behind (not Rolled Back, nor one of
      composite_workflows.ROLLBACK_UNAPPLIED_STATUSES); album cleanup has
      no rollback;
    * local family: needs ``rollback.available`` with only metadata /
      Recording ID restore operations, and status Completed, or Failed with
      ``metadata.engine_result``.

    Returns ``{"allowed": bool, "code": str, "reason": str}``; ``code`` is
    ``"allowed"`` and ``reason`` empty when allowed.
    ``tests/test_rollback_eligibility_228.py`` checks it against the route.
    """
    meta = tx.get("metadata") or {}
    status = tx.get("status")

    def refused(code: str, reason: str) -> Dict[str, Any]:
        return {"allowed": False, "code": code, "reason": reason}

    owner = meta.get(composite_workflows.UNDO_OWNER_KEY)
    if owner:
        # A step of a larger change (#555): only its owning row offers Undo.
        return refused("undo_owned_elsewhere", composite_workflows.undo_owner_reason(owner))

    if meta.get("mutation_family") == RECOVER_IMPORT_FAMILY:
        # recover_import_v1 undoes a Recover My Uploads singleton import. Its
        # executor (transaction_engine.rollback_recover_import) enforces the
        # content-proof guards; this mirrors only its state/availability gate so
        # the UI can offer the operator-initiated rollback button.
        rb = tx.get("rollback") or {}
        ops = rb.get("operations") or []
        if not rb.get("available") or len(ops) != 1 or (ops[0] or {}).get("type") != "remove_recovered_item":
            return refused("not_applied", rb.get("reason") or "Nothing was applied, so there is nothing to roll back.")
        if status == "Rolled Back":
            return refused("already_rolled_back", "This transaction is already rolled back.")
        # Completed is the normal case; Running / Recovery Required / Partially
        # Rolled Back let a crash mid-rollback resume (same set the executor accepts).
        if status not in ("Completed", "Running", "Recovery Required", "Partially Rolled Back"):
            return refused("not_completed", f"Only an applied transaction can be rolled back (status is {status}).")
        return {"allowed": True, "code": "allowed", "reason": ""}
    if meta.get("mutation_family") == artist_consolidation.FAMILY:
        # Steps are journaled one by one (metadata.done); rollback undoes them
        # in reverse, so a part-way apply (Failed / Recovery Required) is eligible.
        if not meta.get("done"):
            return refused("not_applied", "Nothing was applied, so there is nothing to roll back.")
        if status == "Rolled Back":
            return refused("already_rolled_back", "This transaction is already rolled back.")
        if status not in artist_consolidation.ROLLBACK_FROM:
            return refused("not_completed", f"Only an applied transaction can be rolled back (status is {status}).")
        return {"allowed": True, "code": "allowed", "reason": ""}
    if meta.get("mutation_family") == FOLDER_CLEANUP_FAMILY:
        if not meta.get("engine_result"):
            return refused("not_applied", "Nothing was applied, so there is nothing to roll back.")
        if status == "Rolled Back":
            return refused("already_rolled_back", "This transaction is already rolled back.")
        req = meta.get("rollback_request")
        resumable_rollback = (status == "Running" and isinstance(req, dict) and req
                              and not req.get("outcome"))
        if status not in ("Completed", "Failed", "Partially Rolled Back") and not resumable_rollback:
            # #298 N4: retry the rest. A crash-interrupted folder rollback is
            # resumable from the engine's durable step records (#486 C4).
            return refused("not_completed", f"Only a completed transaction can be rolled back (status is {status}).")
        return {"allowed": True, "code": "allowed", "reason": ""}
    if meta.get("mutation_family") in _ENGINE_FAMILIES or meta.get("mutation_family") in _ROLLBACK_ONLY_FAMILIES:
        if meta.get("mutation_family") == composite_workflows.ALBUM_CLEANUP_FAMILY:
            return refused("not_supported", "Album cleanup has no rollback.")
        key = _ROLLBACK_EVIDENCE_KEY.get(meta.get("mutation_family"))
        if not meta.get("engine_result") or (key and not (meta.get("engine_result") or {}).get(key)):
            return refused("not_applied", "Nothing was applied, so there is nothing to roll back.")
        if not _rollback_evidence_available(meta.get("mutation_family"), meta.get("engine_result")):
            return refused("unavailable", "This transaction recorded no usable snapshot to restore.")
        if meta.get("mutation_family") == composite_workflows.ALBUM_METADATA_FAMILY:
            before = meta.get("before_state")
            if not isinstance(before, dict) or not (before.get("album") or before.get("items")):
                return refused("unavailable", "This transaction recorded no before-state to restore.")
        if meta.get("mutation_family") == composite_workflows.ALBUM_MB_TRACK_REPAIR_FAMILY:
            before = meta.get("before_state")
            if not isinstance(before, dict) or not (before.get("album") or before.get("items")):
                return refused("unavailable", "This transaction recorded no before-state to restore.")
        if meta.get("mutation_family") == "artist_folder_reconcile_v1":
            before = meta.get("before_state")
            usable = isinstance(before, list) and any(
                isinstance(snap, dict) and snap.get("album_id") and snap.get("albumartist")
                for snap in before)
            if not usable:
                return refused("unavailable", "This transaction recorded no usable before-state to restore.")
        if status == "Rolled Back":
            return refused("already_rolled_back", "This transaction is already rolled back.")
        if (meta.get("mutation_family") in _ROLLBACK_ONLY_FAMILIES
                and status not in ("Completed", "Failed", "Partially Rolled Back")):
            # Its executor claims only these (composite_workflows._claim_rollback).
            return refused("not_completed", f"Only an applied transaction can be rolled back (status is {status}).")
        if status in composite_workflows.ROLLBACK_UNAPPLIED_STATUSES:
            return refused("not_completed", f"Only an applied transaction can be rolled back (status is {status}).")
        return {"allowed": True, "code": "allowed", "reason": ""}
    rollback = tx.get("rollback") or {}
    operations = rollback.get("operations") or []
    if not rollback.get("available") or not operations:
        return refused("unavailable", rollback.get("reason") or "Rollback unavailable.")
    if any(op.get("type") not in _LOCAL_ROLLBACK_OPS for op in operations):
        return refused("unsupported_operation", "Rollback unavailable for one or more recorded operation types.")
    if status in ("Completed", "Partially Rolled Back") or (status == "Failed" and meta.get("engine_result")):
        return {"allowed": True, "code": "allowed", "reason": ""}
    return refused("not_completed", f"Only a completed transaction can be rolled back (status is {status}).")


def _rollback_fields(tx: Dict[str, Any]) -> Dict[str, Any]:
    """``rollback.allowed`` / ``allowed_code`` / ``allowed_reason`` for a
    response; ``rollback.available`` and ``rollback.reason`` stay as stored."""
    verdict = rollback_eligibility(tx)
    return {"allowed": verdict["allowed"], "allowed_code": verdict["code"], "allowed_reason": verdict["reason"]}


@app.post("/api/transactions/<transaction_id>/apply")
def api_transaction_apply(transaction_id):
    try:
        tx = transactions.get(transaction_id)
        family = (tx.get("metadata") or {}).get("mutation_family")
        if family == composite_workflows.ALBUM_CLEANUP_FAMILY:
            # Same classification and controlled errors as
            # /api/albums/cleanup/apply (PR #204 QA F-B).
            body, status = album_cleanup_apply_response(transaction_id)
            return jsonify(body), status
        engine_family = _ENGINE_FAMILIES.get(family)
        if engine_family:
            return _item_file_replacement_response(engine_family[0], transaction_id)
        if tx.get("operation_type") == "Metadata Update":
            job = _start_metadata_apply_transaction(transaction_id)
        else:
            return jsonify({"ok": False, "error": "Apply is not implemented for this transaction type yet."}), 409
    except KeyError:
        return jsonify({"ok": False, "error": "Transaction not found"}), 404
    except ValueError as ex:
        return jsonify({"ok": False, "error": str(ex)}), 409
    if job is None:
        return jsonify({"ok": True, "transaction": transactions.get(transaction_id)})
    return jsonify({"ok": True, "job_id": job.job_id, "transaction": transactions.get(transaction_id)})


def _rollback_dispatch_body(res: Dict[str, Any]) -> Dict[str, Any]:
    """CodeQL #1368: the executors' free-text ``log`` embeds raw exception
    text, so only these structured fields are returned. The log stays in the
    transaction's persisted ``logs`` (GET /api/transactions/<id>)."""
    body = {
        "ok": bool(res.get("ok")),
        "status": res.get("status"),
        "operation_id": res.get("operation_id"),
        "restored": res.get("restored"),
        "error": res.get("error"),
        "code": res.get("code"),
        "mutated": res.get("mutated"),
    }
    # Integer counts from _finish_rollback; free-text rollback_problems stays
    # in the transaction metadata, like the log.
    rollback_ok, rollback_failed = res.get("rollback_ok"), res.get("rollback_failed")
    if isinstance(rollback_ok, int):
        body["rollback_ok"] = int(rollback_ok)
    if isinstance(rollback_failed, int):
        body["rollback_failed"] = int(rollback_failed)
    return {key: value for key, value in body.items() if value is not None}


@app.post("/api/transactions/<transaction_id>/rollback")
def api_transaction_rollback(transaction_id):
    _sync_transactions_from_jobs()
    try:
        tx = transactions.get(transaction_id)
    except KeyError:
        # #228 F5: in production this branch is unreachable.
        # composite_workflows.get_transaction() reads the same store as
        # ``transactions`` (both use BEETS_TRANSACTION_DIR), so a transaction
        # missing above is missing there too and this answers 404. Composite
        # families that ARE in the store (for example import_review_cleanup_v1)
        # take the local path below and are refused there; rollback_eligibility()
        # reports them as not allowed. Only tests that give the engine a separate
        # store reach this dispatch. Kept until the transaction owner decides
        # whether those families get rollback through this route.
        #
        # SEC-002 Wave 17 final review: dispatch to the correct
        # family-specific rollback executor rather than always trying the
        # Import Review one -- that was exactly the "generic rollback
        # route silently routes everything through an unrelated family's
        # executor" anti-pattern flagged in Wave 16 review, just not yet
        # closed for a THIRD mutation family. Fetch the transaction's own
        # record first (a narrow, justified use of the engine
        # get_transaction lookup -- not the general browsing surface
        # removed in Wave 16) to learn its mutation_family, then dispatch;
        # each executor also independently enforces its own family match,
        # so this dispatch is a UX/correctness improvement, not the sole
        # security boundary.
        try:
            detail = composite_workflows.get_transaction(transaction_id)
        except BeetsUnavailableError as exc:
            # Never interpolate the raw exception text: BeetsClient._request()
            # falls back to embedding up to 200 raw response-body characters
            # for any non-JSON error response it doesn't recognize, which
            # could carry stack-trace-shaped text. error_code is a short,
            # fixed identifier string, never free text.
            return jsonify({"ok": False, "error": "Beets engine is unavailable.", "code": exc.error_code or "beets_unavailable"}), 503
        except BeetsError as exc:
            return jsonify({"ok": False, "error": "Transaction not found", "code": exc.error_code or "beets_error"}), 404
        except Exception:
            return jsonify({"ok": False, "error": "Transaction not found"}), 404

        engine_tx = (detail or {}).get("transaction") or {}
        mutation_family = (engine_tx.get("metadata") or {}).get("mutation_family")

        try:
            if mutation_family == "import_review_cleanup_v1":
                res = composite_workflows.rollback_import_review_cleanup(transaction_id)
            elif mutation_family == "album_mb_track_repair_v1":
                res = composite_workflows.rollback_album_mb_track_repair(transaction_id)
            elif mutation_family == "existing_album_reconcile_v1":
                res = composite_workflows.rollback_existing_album_reconcile(transaction_id)
            elif mutation_family == "artist_folder_reconcile_v1":
                res = composite_workflows.rollback_artist_folder_reconcile(transaction_id)
            elif mutation_family == "album_maintenance_v1":
                res = composite_workflows.rollback_album_maintenance(transaction_id)
            elif mutation_family == "album_artwork_v1":
                res = composite_workflows.rollback_album_artwork(transaction_id)
            elif mutation_family == "album_artwork_fetch_v1":
                res = composite_workflows.rollback_album_artwork_fetch(transaction_id)
            elif mutation_family == "item_metadata_repair_v1":
                res = composite_workflows.rollback_item_metadata(transaction_id)
            elif mutation_family == "genre_repair_v1":
                res = composite_workflows.rollback_album_genre_repair(transaction_id)
            elif mutation_family == "import_folder_v1":
                res = composite_workflows.rollback_import_folder(transaction_id)
            elif mutation_family == "folder_cleanup_v1":
                res = composite_workflows.rollback_folder_cleanup(transaction_id)
            elif mutation_family == "playlist_media_cleanup_v1":
                res = composite_workflows.rollback_playlist_media_cleanup(transaction_id)
            elif mutation_family:
                return jsonify({
                    "ok": False,
                    "error": f"Transactions of type {mutation_family!r} do not support rollback through this endpoint.",
                }), 400
            else:
                return jsonify({"ok": False, "error": "Transaction not found"}), 404
            status_code = 200 if res.get("ok") else 400
            return jsonify(_rollback_dispatch_body(res)), status_code
        except BeetsUnavailableError as exc:
            return jsonify({"ok": False, "error": "Beets engine is unavailable.", "code": exc.error_code or "beets_unavailable"}), 503
        except BeetsError as exc:
            return jsonify({"ok": False, "error": "Rollback failed.", "code": exc.error_code or "beets_error"}), 400
        except Exception:
            return jsonify({"ok": False, "error": "Transaction not found"}), 404
    family = (tx.get("metadata") or {}).get("mutation_family")
    if family == RECOVER_IMPORT_FAMILY:
        # Operator-initiated undo of a Recover My Uploads singleton import (F4).
        # It is NEVER automatic: it runs only from this authenticated route.
        # The executor re-proves every guard (path under current MUSIC_ROOT,
        # item->path, content sha256+size) and audits the result.
        verdict = rollback_eligibility(tx)
        if not verdict["allowed"]:
            return jsonify({"ok": False, "code": verdict["code"], "error": verdict["reason"],
                            "status": tx.get("status"), "mutated": False, "rollback_available": False}), 409
        try:
            res = transactions.rollback(transaction_id)
        except (KeyError, ValueError) as exc:
            # Don't echo raw exception text to the client (SEC-007); log the
            # type and return a bounded message.
            _app_logger.warning("recover-import rollback refused: %s", type(exc).__name__)
            return jsonify({"ok": False, "error": "Rollback could not be performed for this transaction.",
                            "mutated": False}), 409
        body = _rollback_dispatch_body(res)
        if res.get("ok"):
            return jsonify(body), 200
        refused_codes = {"recover_rollback_already", "rollback_not_eligible", "recover_rollback_unavailable"}
        return jsonify(body), 409 if res.get("code") in refused_codes else 400
    if family == artist_consolidation.FAMILY:
        verdict = rollback_eligibility(tx)
        if not verdict["allowed"]:
            return jsonify({"ok": False, "code": verdict["code"], "error": verdict["reason"],
                            "status": tx.get("status"), "mutated": False, "rollback_available": False}), 409
        return jsonify(artist_consolidation.start_rollback_job(transaction_id)), 202
    if family == FOLDER_CLEANUP_FAMILY:
        # Its apply/rollback steps run in Beets through the plugin; the
        # engine claims Completed/Failed -> Running (CAS) first (D3). An
        # unapplied one is refused before any claim, so it is never left Running.
        verdict = rollback_eligibility(tx)
        if not verdict["allowed"]:
            return jsonify({"ok": False, "code": verdict["code"], "error": verdict["reason"],
                            "status": tx.get("status"), "mutated": False, "rollback_available": False}), 409
        return _item_file_replacement_response(composite_workflows.rollback_folder_cleanup, transaction_id,
                                               rollback_family=family)
    engine_family = _ENGINE_FAMILIES.get(family)
    rollback_fn = engine_family[1] if engine_family else _ROLLBACK_ONLY_FAMILIES.get(family)
    if rollback_fn:
        return _item_file_replacement_response(rollback_fn, transaction_id, rollback_family=family)
    rollback = tx.get("rollback") or {}
    operations = rollback.get("operations") or []
    if not rollback.get("available") or not operations:
        return jsonify({
            "ok": False,
            "error": rollback.get("reason") or "Rollback unavailable.",
            "rollback_available": False,
        }), 409

    unsupported = [op for op in operations if op.get("type") not in _LOCAL_ROLLBACK_OPS]
    if unsupported:
        return jsonify({
            "ok": False,
            "error": "Rollback unavailable for one or more recorded operation types.",
            "rollback_available": False,
        }), 409

    # Claim Completed -> Running (CAS) before the job starts (#219, ARCH-019).
    # Only an applied transaction may be rolled back: a Preview, Approved or
    # Cancelled one never wrote anything, so "restoring" its captured values
    # would itself be a library write. Failed qualifies only with an engine
    # apply record (metadata.engine_result, the same proof claim_approved
    # uses); these local families record none, so a Failed one is refused.
    status = tx.get("status")
    # Partially Rolled Back retries the rest; each restore is a no-op when the
    # value is already back (#298 N4).
    source = ("Failed" if status == "Failed" and (tx.get("metadata") or {}).get("engine_result")
              else "Partially Rolled Back" if status == "Partially Rolled Back" else "Completed")
    if transactions.transition(transaction_id, source, "Running") is None:
        status = transactions.get(transaction_id).get("status")
        return jsonify({
            "ok": False,
            "error": f"Only a completed transaction can be rolled back (status is {status}).",
            "mutated": False,
            "status": status,
        }), 409

    def _do(log, cancel_event=None):
        ok_count = 0
        failed_count = 0
        try:
            for op in operations:
                if cancel_event is not None and cancel_event.is_set():
                    log.append("  [rollback] Cancel requested.")
                    break
                fields = op.get("fields") or {}
                item_id = int(op.get("item_id") or 0)
                if not item_id:
                    failed_count += 1
                    log.append("  [rollback] Missing item id; skipped operation.")
                    continue
                if op.get("type") == "album_attach_undo":
                    res = composite_workflows.rollback_album_attach(
                        transaction_id, op.get("repair_operation_id"), op.get("relocation_operation_id"))
                    restored = bool(res.get("ok"))
                    log.append(f"  [rollback] Album attach undo: steps rolled back {res.get('done') or []}"
                               + ("" if restored else f"; stopped ({res.get('code')}): {res.get('error')}"))
                elif op.get("type") == "recording_id_restore":
                    restored = _run_item_recording_id_restore(item_id, fields, log, cancel_event=cancel_event)
                else:
                    restored = _run_item_metadata_restore(item_id, fields, log, cancel_event=cancel_event)
                if restored:
                    ok_count += 1
                else:
                    failed_count += 1
            status = "Rolled Back" if failed_count == 0 else "Partially Rolled Back"
            transactions.update(
                transaction_id,
                status=status,
                logs=list(log)[-500:],
                counts={"rollback_ok": ok_count, "rollback_failed": failed_count},
            )
            return {"ok": failed_count == 0, "transaction_id": transaction_id, "rollback_ok": ok_count, "rollback_failed": failed_count}
        except Exception as ex:
            transactions.update(transaction_id, status="Failed", logs=list(log)[-500:])
            transactions.append_log(transaction_id, f"ERROR: rollback failed: {ex}")
            raise

    try:
        job = jobs.start_python(
            _do,
            label=f"Rollback transaction {transaction_id}",
            metadata={"transaction": False, "transaction_id": transaction_id, "type": "transaction-rollback"},
        )
    except Exception as ex:
        # Nothing ran: hand the claim back so the rollback can be retried
        # (SEC-223-2). The global handler returns a fixed 500.
        transactions.transition(transaction_id, "Running", source)
        transactions.append_log(transaction_id, "The rollback job could not be started; nothing was restored.")
        raise RuntimeError("The rollback job could not be started.") from ex
    transactions.update(transaction_id, metadata={"rollback_job_id": job.job_id})
    return jsonify({"ok": True, "job_id": job.job_id, "transaction": transactions.get(transaction_id)})


@app.get("/api/transactions/<transaction_id>/export")
def api_transaction_export(transaction_id):
    fmt = str(request.args.get("format") or "json").strip().lower()
    try:
        payload, mimetype = transactions.export(transaction_id, fmt)
    except KeyError:
        return jsonify({"ok": False, "error": "Transaction not found"}), 404
    ext = "md" if fmt in {"markdown", "md"} else ("csv" if fmt == "csv" else "json")
    response = Response(payload, mimetype=mimetype)
    response.headers["Content-Disposition"] = f"attachment; filename={transaction_id}.{ext}"
    return response


def _transaction_int_arg(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(request.args.get(name) or default)
    except Exception:
        value = default
    return max(minimum, min(maximum, value))
