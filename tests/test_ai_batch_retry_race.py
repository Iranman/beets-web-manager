"""Tests for the AI Batch Import retry-race fix (see PR description for the
full incident writeup and design rationale). Source-text tests below give
limited structural protection for a few source-ordering invariants that
are awkward to assert behaviorally; the classes further down import the
real app.py into an isolated temp environment and execute the actual
functions -- that behavioral coverage is the primary proof this fix works,
not the source-text assertions.
"""
import unittest
from pathlib import Path
try:  # ARCH-001: app.py module family (works under discovery and tests.<module> runs)
    from _app_ast_cache import app_family_source  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import app_family_source  # noqa: E402
try:  # ARCH-001: patch app.py and the modules extracted from it
    from _app_family import patch_app_family  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_family import patch_app_family  # noqa: E402
try:  # ARCH-001: app.py module family
    from _app_ast_cache import source_between  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import source_between  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
APP_SOURCE = app_family_source()
INTAKE_PANEL_SOURCE = (ROOT / "frontend" / "src" / "features" / "intake" / "IntakePanel.tsx").read_text(encoding="utf-8")
API_TYPES_SOURCE = (ROOT / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")


def _function_source(src: str, start_marker: str, end_marker: str) -> str:
    return source_between(src, start_marker, end_marker)


class StartAiBatchJobRaceTests(unittest.TestCase):
    def setUp(self):
        self.reconnect_fn = _function_source(
            APP_SOURCE,
            "def _ai_batch_reconnect_response(batch_job_id: str):",
            "\n\ndef _start_ai_batch_job(",
        )
        self.fn = _function_source(
            APP_SOURCE,
            "def _start_ai_batch_job(scan_path: str, recover_batch_job_id: str = \"\", *, retry_failed: bool = False,",
            "\n\n@app.post(\"/api/ai-batch-skip\")",
        )

    def test_reservation_guards_the_whole_start_sequence(self):
        self.assertIn("if not _ai_batch_reserve_worker(batch_job_id):", self.fn)
        self.assertIn("return _ai_batch_reconnect_response(batch_job_id)", self.fn)
        reserve_pos = self.fn.index("if not _ai_batch_reserve_worker(batch_job_id):")
        outer_try_pos = self.fn.index("\n    worker_spawned = False\n    startup_committed = False\n    try:")
        except_pos = self.fn.index("\n    except Exception:")
        release_pos = self.fn.index("_ai_batch_release_worker(batch_job_id, expected=None)")
        self.assertLess(reserve_pos, outer_try_pos)
        self.assertLess(outer_try_pos, except_pos)
        self.assertLess(except_pos, release_pos)

    def test_worker_spawned_flag_controls_cleanup_ownership(self):
        # The bug this replaces (the "post-spawn startup-abort" case): once
        # jobs.start_python() has returned, a worker thread already exists
        # and is blocked waiting for the handoff decision. A later failure
        # (job-id association raising, promotion returning False or
        # raising) must NOT let this function pop the registry itself --
        # that used to leave the still-blocked worker to time out after 10s
        # and then run anyway, unregistered. worker_spawned distinguishes
        # "no thread exists yet, this function still owns cleanup" from
        # "a thread exists, cleanup must transfer to it via abort+signal."
        self.assertIn("worker_spawned = False", self.fn)
        self.assertIn("worker_spawned = True", self.fn)
        spawn_pos = self.fn.index("job = jobs.start_python(")
        spawned_true_pos = self.fn.index("worker_spawned = True")
        self.assertLess(spawn_pos, spawned_true_pos)
        except_block = self.fn[self.fn.index("\n    except Exception:"):]
        self.assertIn("if not worker_spawned:", except_block)
        self.assertIn("elif not startup_committed:", except_block)
        self.assertIn("startup_aborted.set()", except_block)
        self.assertIn("handoff_ready.set()", except_block)
        self.assertIn("_ai_batch_release_worker(batch_job_id, expected=None)", except_block)
        self.assertIn("raise", except_block)
        # Abort+signal must come first in the not-yet-committed branch, so
        # the blocked worker is unblocked immediately rather than waiting
        # out its full timeout; the not-worker_spawned release must precede
        # the not-committed abort (the "no thread exists" case is checked
        # first).
        not_spawned_pos = except_block.index("if not worker_spawned:")
        not_committed_pos = except_block.index("elif not startup_committed:")
        release_pos = except_block.index("_ai_batch_release_worker(batch_job_id, expected=None)")
        aborted_set_pos = except_block.index("startup_aborted.set()")
        ready_set_pos = except_block.index("handoff_ready.set()")
        self.assertLess(not_spawned_pos, release_pos)
        self.assertLess(release_pos, not_committed_pos)
        self.assertLess(not_committed_pos, aborted_set_pos)
        self.assertLess(aborted_set_pos, ready_set_pos)

    def test_startup_committed_makes_handoff_irrevocable(self):
        # Once the response is fully built and startup_committed is set,
        # the except block must not abort a worker that may already be
        # running -- see test_worker_spawned_flag_controls_cleanup_ownership
        # for the "not yet committed" abort path.
        self.assertIn("startup_committed = True", self.fn)
        response_pos = self.fn.index("response = jsonify(")
        committed_pos = self.fn.index("startup_committed = True")
        set_pos = self.fn.index("handoff_ready.set()")
        self.assertLess(response_pos, committed_pos)
        self.assertLess(committed_pos, set_pos)
        # Response construction (the only failure-prone work before commit)
        # must precede handoff_ready.set() -- nothing failure-prone may run
        # between authorizing the worker and returning to the caller.
        public_state_pos = self.fn.index("_ai_batch_public_state(state)")
        self.assertLess(public_state_pos, set_pos)

    def test_worker_wrapper_validates_handoff_before_running_batch_work(self):
        # Do not use timing or the mere presence of job_id_holder["job_id"]
        # as proof startup succeeded: the worker must run the extracted
        # _ai_batch_validate_worker_handoff check (see
        # HandoffValidationHelperTests for its own behavior) before ever
        # calling _run_ai_batch_import, passing the real wait() return
        # value and the abort flag -- not inferring either from timing.
        do_block = self.fn[self.fn.index("def _do("):self.fn.index("worker_spawned = False")]
        self.assertIn("signaled = handoff_ready.wait(timeout=10)", do_block)
        self.assertIn("owned_job_id = job_id_holder.get(\"job_id\", \"\")", do_block)
        validate_pos = do_block.index("_ai_batch_validate_worker_handoff(")
        run_pos = do_block.index("return _run_ai_batch_import(")
        self.assertLess(validate_pos, run_pos)
        validate_call = do_block[validate_pos:run_pos]
        self.assertIn("signaled=signaled", validate_call)
        self.assertIn("aborted=startup_aborted.is_set()", validate_call)

    def test_worker_wrapper_releases_ownership_safely_in_finally(self):
        do_block = self.fn[self.fn.index("def _do("):self.fn.index("worker_spawned = False")]
        try_pos = do_block.index("try:")
        finally_pos = do_block.index("finally:")
        release_pos = do_block.index("_ai_batch_release_worker_any(batch_job_id, owned_job_id)")
        self.assertLess(try_pos, finally_pos)
        self.assertLess(finally_pos, release_pos)

    def test_reconnect_response_never_calls_start_python(self):
        self.assertNotIn("start_python(", self.reconnect_fn)
        self.assertIn("_ai_batch_active_worker_job_id(batch_job_id)", self.reconnect_fn)
        self.assertIn('"reconnected": True,', self.reconnect_fn)

    def test_reconnect_response_never_claims_success_without_a_real_job_id(self):
        # Must not fall back to the bare batch_job_id while still claiming
        # reconnected=True -- that would be indistinguishable from a real
        # reconnection to a caller, even though no active worker exists.
        self.assertNotIn('"job_id": job_id or (existing or {}).get("job_id") or batch_job_id,', self.reconnect_fn)
        self.assertIn('"startup_unconfirmed": True,', self.reconnect_fn)
        self.assertIn('"startup_in_progress": True,', self.reconnect_fn)
        self.assertIn('"retryable": True,', self.reconnect_fn)

    def test_reconnect_response_never_infers_success_from_jobstore(self):
        # JobStore existence or status alone must never be used to decide
        # reconnected=True -- only a directly-observed, promoted registry
        # entry may. See HandoffValidationHelperTests-adjacent design note
        # in _ai_batch_reconnect_response's docstring.
        self.assertNotIn("jobs.get(", self.reconnect_fn)
        self.assertNotIn('.status == "success"', self.reconnect_fn)

    def test_recover_path_uses_targeted_association_not_full_commit(self):
        # The bug: an unconditional _ai_batch_commit() call after the worker
        # thread was already unblocked, racing that thread's own reconcile
        # + commit cycle. The fix uses a minimal, targeted association write
        # for the recover/retry branch instead of a full commit.
        recover_branch = self.fn[self.fn.index("if recover_batch_job_id:"):self.fn.index("else:")]
        self.assertNotIn("_ai_batch_commit(", recover_branch)
        self.assertIn("_ai_batch_persist_job_association(batch_job_id, job.job_id)", recover_branch)
        self.assertIn("state = _ai_batch_load_state(batch_job_id)", recover_branch)

    def test_fresh_batch_path_still_commits_running_status(self):
        else_branch = self.fn[self.fn.index("else:"):]
        self.assertIn('state["status"] = "running"', else_branch)
        self.assertIn("_ai_batch_commit(state, job.update_state)", else_branch)

    def test_worker_thread_is_unblocked_after_job_association_and_promotion(self):
        # The worker must not be unblocked (and allowed to write batch
        # state) until the job_id association is durably persisted AND the
        # registry has been promoted to the real job_id, or an immediate
        # status poll by job_id -- or a concurrent reconnect -- could miss
        # the batch or observe an unpromoted reservation for too long.
        branch_pos = self.fn.index("if recover_batch_job_id:")
        promote_pos = self.fn.index("if not _ai_batch_promote_worker(batch_job_id, job.job_id):")
        set_pos = self.fn.index("handoff_ready.set()")
        self.assertLess(branch_pos, promote_pos)
        self.assertLess(promote_pos, set_pos)


class RunAiBatchImportReconciliationCommitOrderTests(unittest.TestCase):
    def setUp(self):
        self.fn = _function_source(
            APP_SOURCE,
            "def _run_ai_batch_import(batch_job_id: str, scan_path: str, log: list, cancel_event=None, update_state=None, *, recover: bool = False, retry_failed: bool = False, job_id: str = \"\",",
            "\n\ndef _start_ai_batch_job(",
        )

    def test_no_commit_between_setting_running_and_the_reconciliation_block(self):
        # The bug: an _ai_batch_commit() call (which internally calls
        # _ai_batch_recalculate_batch_state and can finalize state["status"]
        # to a terminal value) used to sit right here, BEFORE the
        # recover/retry reconciliation block that requeues retryable
        # folders -- so the finalize saw stale, unreconciled folder_states
        # and stamped a terminal status onto the shared state dict before
        # reconciliation ever got a chance to prove there was unfinished
        # work. No commit may happen in this gap now.
        running_pos = self.fn.index('state["status"] = "running"')
        reconcile_block_start = self.fn.index("folder_states = state.setdefault(")
        gap = self.fn[running_pos:reconcile_block_start]
        self.assertNotIn("_ai_batch_commit(", gap)

    def test_exactly_one_commit_sits_after_reconciliation_and_before_the_terminal_check(self):
        # The single commit that persists reconciled folder_states must come
        # after the reconciliation log line and before the terminal-status
        # bail-out check, so _ai_batch_recalculate_batch_state sees the
        # correct (non-zero, for a genuine retry) unfinished count.
        reconciled_marker = self.fn.index('log.append(f"Reconciled state:')
        terminal_check_pos = self.fn.index('if state.get("status") in _AI_BATCH_TERMINAL_STATUSES:')
        between = self.fn[reconciled_marker:terminal_check_pos]
        self.assertEqual(between.count("_ai_batch_commit("), 1)

    def test_fresh_batch_branch_still_commits_before_the_slow_disk_walk(self):
        # The fresh-batch path (no existing folder_states) legitimately still
        # needs an early commit so "running" is visible before os.walk runs
        # -- only the recover/retry branch had to lose its premature commit.
        fresh_branch = self.fn[
            self.fn.index("if not recover or not folder_states:"):self.fn.index("else:")
        ]
        self.assertIn("_ai_batch_commit(state, update_state)", fresh_branch)
        walk_pos = fresh_branch.index("_ai_batch_find_audio_dirs(scan_path")
        commit_pos = fresh_branch.index("_ai_batch_commit(state, update_state)")
        self.assertLess(commit_pos, walk_pos)


class RecalculateBatchStateSelfHealTests(unittest.TestCase):
    def setUp(self):
        self.fn = _function_source(
            APP_SOURCE,
            "def _ai_batch_recalculate_batch_state(state: Dict[str, Any], log: Optional[list] = None) -> bool:",
            "\n\ndef _ai_batch_commit(",
        )

    def test_unfinished_with_terminal_previous_status_reopens_to_running(self):
        # The bug: a contradictory persisted state (unfinished folders exist,
        # but status is stuck terminal from an earlier premature finalize)
        # was left in place forever -- recover/retry both trust status and
        # short-circuit to a no-op reconnect. Must self-heal by reopening.
        self.assertIn("if unfinished > 0:", self.fn)
        heal_block = self.fn[self.fn.index("if unfinished > 0:"):self.fn.index("if total <= 0 or processed < total:")]
        self.assertIn("if previous_status in _AI_BATCH_TERMINAL_STATUSES:", heal_block)
        self.assertIn('state["status"] = "running"', heal_block)
        self.assertIn('state["completed_at"] = None', heal_block)
        self.assertIn("return True", heal_block)

    def test_unfinished_with_non_terminal_previous_status_still_returns_false(self):
        # A batch legitimately mid-run (status already "running") with
        # unfinished folders must not be treated as newly "changed" every
        # single recompute -- only the terminal-status contradiction case
        # should trigger the heal-and-return-True path.
        heal_block = self.fn[self.fn.index("if unfinished > 0:"):self.fn.index("if total <= 0 or processed < total:")]
        self.assertIn("return False", heal_block)


class ReconcileStateRegistryPrecedenceTests(unittest.TestCase):
    """_ai_batch_reconcile_state must defer entirely to the active-worker
    registry instead of recalculating/finalizing against a possibly
    pre-reconciliation folder_states snapshot -- see
    _ai_batch_active_workers' module docstring for the bug this closes."""

    def setUp(self):
        self.fn = _function_source(
            APP_SOURCE,
            "def _ai_batch_reconcile_state(state: Dict[str, Any]) -> Dict[str, Any]:",
            "\n\ndef _ai_batch_queue_pending_review(",
        )

    def test_worker_alive_is_true_when_registry_reports_active(self):
        self.assertIn("registry_active = _ai_batch_worker_registered(batch_job_id)", self.fn)
        self.assertIn("worker_alive = bool(job and job.status == \"running\") or registry_active", self.fn)

    def test_registry_active_short_circuits_before_any_recalculation(self):
        registry_pos = self.fn.index("if registry_active:")
        return_pos = self.fn.index("return state", registry_pos)
        recalc_pos = self.fn.index("changed = _ai_batch_recalculate_batch_state(state)")
        self.assertLess(registry_pos, return_pos)
        self.assertLess(return_pos, recalc_pos)


class RecoverRouteConcurrencyGuardTests(unittest.TestCase):
    def setUp(self):
        self.fn = _function_source(
            APP_SOURCE,
            "def ai_batch_import_recover():",
            "\n\ndef ",  # the next top-level definition
        )

    def test_promoted_worker_check_precedes_starting_a_new_worker(self):
        # The bug: nothing stopped a second recover/retry call from
        # spawning a second concurrent worker for the same batch_job_id
        # while the first was still running.
        self.assertIn("active_job_id = _ai_batch_active_worker_job_id(batch_job_id)", self.fn)
        guard_pos = self.fn.index("active_job_id = _ai_batch_active_worker_job_id(batch_job_id)")
        start_pos = self.fn.index("_start_ai_batch_job(")
        self.assertLess(guard_pos, start_pos)

    def test_promoted_worker_guard_reconnects_instead_of_erroring(self):
        guard_block = self.fn[self.fn.index("if active_job_id:"):]
        guard_block = guard_block[:guard_block.index("\n\n") if "\n\n" in guard_block else len(guard_block)]
        self.assertIn('"reconnected": True', guard_block)

    def test_unpromoted_but_registered_defers_to_reconnect_response(self):
        # worker_alive alone (used by the old guard) is true for a
        # startup-reserved-but-unpromoted registry entry too -- that has no
        # real job_id yet, so a plain worker_alive check would report
        # reconnected=True with batch_job_id standing in for a job_id that
        # doesn't exist. Require an actually-promoted job_id, and defer the
        # merely-registered case to _ai_batch_reconnect_response's own
        # truthful, bounded-poll response instead.
        self.assertNotIn('if state.get("worker_alive"):', self.fn)
        promoted_pos = self.fn.index("if active_job_id:")
        registered_pos = self.fn.index("if _ai_batch_worker_registered(batch_job_id):")
        defer_pos = self.fn.index("return _ai_batch_reconnect_response(batch_job_id)")
        self.assertLess(promoted_pos, registered_pos)
        self.assertLess(registered_pos, defer_pos)

    def test_guard_runs_after_reconcile_so_registry_state_is_fresh(self):
        reconcile_pos = self.fn.index("state = _ai_batch_reconcile_state(state)")
        guard_pos = self.fn.index("active_job_id = _ai_batch_active_worker_job_id(batch_job_id)")
        self.assertLess(reconcile_pos, guard_pos)


class BoundedFolderRetryTests(unittest.TestCase):
    def setUp(self):
        self.fn = _function_source(
            APP_SOURCE,
            "def _run_ai_batch_import(",
            "\n\ndef _start_ai_batch_job(",
        )

    def test_max_folder_retries_constant_exists(self):
        self.assertIn("_AI_BATCH_MAX_FOLDER_RETRIES = 3", APP_SOURCE)

    def test_retry_branch_checks_limit_before_requeuing(self):
        retry_branch = self.fn[
            self.fn.index("if retry_failed and status in _AI_BATCH_RETRYABLE_FOLDER_STATUSES:"):
            self.fn.index('if status in _AI_BATCH_UNFINISHED_FOLDER_STATUSES and _pending_review_path_key')
        ]
        self.assertIn("prior_retries = int(folder.get(\"retry_count\") or 0)", retry_branch)
        self.assertIn("if prior_retries >= _AI_BATCH_MAX_FOLDER_RETRIES:", retry_branch)
        limit_pos = retry_branch.index("if prior_retries >= _AI_BATCH_MAX_FOLDER_RETRIES:")
        requeue_pos = retry_branch.index('"status": "ai_queued",')
        self.assertLess(limit_pos, requeue_pos)

    def test_exhausted_folder_marked_distinctly_not_silently_dropped(self):
        # Preferred minimal approach: keep the existing frontend-recognized
        # status (e.g. "failed") rather than introduce a new status value
        # the UI doesn't handle -- distinguish exhaustion via metadata only.
        retry_branch = self.fn[
            self.fn.index("if retry_failed and status in _AI_BATCH_RETRYABLE_FOLDER_STATUSES:"):
            self.fn.index('if status in _AI_BATCH_UNFINISHED_FOLDER_STATUSES and _pending_review_path_key')
        ]
        self.assertIn("retry_exhausted=True", retry_branch)
        self.assertIn("max_retries=_AI_BATCH_MAX_FOLDER_RETRIES", retry_branch)
        self.assertIn("manual_review_required=True", retry_branch)
        self.assertIn("needs manual review", retry_branch)
        self.assertNotIn('status="retry_limit_exceeded"', retry_branch)

    def test_failed_folder_statuses_unchanged_by_exhaustion_metadata(self):
        # No new status value was introduced -- exhaustion is metadata-only.
        self.assertIn(
            '_AI_BATCH_FAILED_FOLDER_STATUSES = {"failed", "import_failed", "ai_failed", "timed_out"}',
            APP_SOURCE,
        )
        self.assertNotIn("retry_limit_exceeded", APP_SOURCE)

    def test_folders_retryable_excludes_exhausted_folders(self):
        fn = _function_source(
            APP_SOURCE,
            "def _ai_batch_recompute_counts(state: Dict[str, Any]) -> None:",
            "\n\ndef _ai_batch_terminal_summary(",
        )
        retryable_block = fn[fn.index('state["folders_retryable"] ='):]
        retryable_block = retryable_block[:retryable_block.index("state[\"folders_attention\"]")]
        self.assertIn("not folder.get(\"retry_exhausted\")", retryable_block)
        # Must no longer be a plain status_counts lookup -- status alone
        # can't distinguish an exhausted folder from a fresh failure since
        # both keep the same status string.
        self.assertNotIn("status_counts.get(status, 0) for status in _AI_BATCH_RETRYABLE_FOLDER_STATUSES", retryable_block)


class RetryExhaustionFrontendVisibilityTests(unittest.TestCase):
    # This repo has no JS test runner configured (package.json has no
    # "test" script; frontend behavior is covered by Python tests reading
    # .tsx source, matching the rest of this test suite's convention) --
    # this is that focused frontend test for retry-exhaustion visibility.
    def test_api_type_declares_exhaustion_fields(self):
        block = API_TYPES_SOURCE[
            API_TYPES_SOURCE.index("export interface AiBatchFolderState {"):
            API_TYPES_SOURCE.index("export interface AiBatchState {")
        ]
        self.assertIn("retry_count?: number;", block)
        self.assertIn("retry_exhausted?: boolean;", block)
        self.assertIn("max_retries?: number;", block)
        self.assertIn("manual_review_required?: boolean;", block)

    def test_attention_list_shows_exhaustion_reason_before_raw_failure_text(self):
        # The existing attention-list rendering showed only
        # failure_reason/ai_suggest_error/current_step -- an exhausted
        # folder's failure_reason is left unchanged by design (the original
        # error is still useful evidence), so without a distinct line an
        # operator can't tell exhaustion apart from an ordinary failure.
        panel = _function_source(
            INTAKE_PANEL_SOURCE,
            "{attentionFolders.length ? (",
            "</div>\n            ) : null}\n          </div>\n        ) : (",
        )
        self.assertIn("folder.retry_exhausted", panel)
        self.assertIn("Retry limit reached", panel)
        self.assertIn("manual review required", panel)
        exhaustion_pos = panel.index("folder.retry_exhausted")
        failure_reason_pos = panel.index("folder.failure_reason")
        self.assertLess(exhaustion_pos, failure_reason_pos)

    def test_manual_review_chip_shown_for_exhausted_folders(self):
        panel = _function_source(
            INTAKE_PANEL_SOURCE,
            "{attentionFolders.length ? (",
            "</div>\n            ) : null}\n          </div>\n        ) : (",
        )
        self.assertIn("folder.retry_exhausted || folder.manual_review_required", panel)
        self.assertIn('label="Manual review"', panel)


# ---------------------------------------------------------------------------
# Behavioral tests: import the real app.py in an isolated environment and
# execute its actual functions, rather than only asserting source shape.
# Source-text tests above give limited structural protection; they cannot
# prove concurrency, persistence, or reconciliation behavior by themselves.
#
# Isolation: app.py is a large module with import-time side effects (opens a
# Beets Library, starts background threads), so it can only safely be
# imported once per process, pointed at a throwaway temp directory via env
# vars set before that one import. The temp directory and env overrides are
# registered with atexit, NOT unittest.addModuleCleanup: addModuleCleanup
# stores callbacks in a single process-wide list (unittest.case._module_cleanups)
# that is drained in full whenever ANY module's tests finish -- not scoped to
# this module. Under `python -m unittest discover`, every test module is
# imported (registering its addModuleCleanup calls) before any test runs; the
# first module whose tests finish then drains and fires every other module's
# still-pending cleanup, deleting THIS module's own tmp root (and reverting
# its env overrides) while ITS OWN tests are still running later in the same
# discovery run. Observed directly: AiBatchStateStore's cached instance (keyed
# by this module's own resolved DB path) survives in the registry, but the
# underlying SQLite file it points at is gone -- the next connection to it
# silently recreates an empty file with no schema, reproducing
# "sqlite3.OperationalError: no such table: ai_batch_state" by a completely
# different mechanism than the thread-safety bug fixed elsewhere in this
# round. atexit.register only fires once, at real process exit -- the same
# fix already applied for the identical failure in
# tests/test_post_retag_artwork_integration.py and
# tests/test_artwork_retry_reconciliation.py.
# ---------------------------------------------------------------------------
import atexit
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest.mock as mock

_BEHAVIORAL_TMP_ROOT = Path(tempfile.mkdtemp(prefix="beets_retry_race_behavioral_"))
atexit.register(shutil.rmtree, str(_BEHAVIORAL_TMP_ROOT), ignore_errors=True)

_BEHAVIORAL_ENV_OVERRIDES = {
    "BEETSDIR": str(_BEHAVIORAL_TMP_ROOT / "config"),
    "LIB_PATH": str(_BEHAVIORAL_TMP_ROOT / "config" / "musiclibrary.blb"),
    "AI_BATCH_STATE_DIR": str(_BEHAVIORAL_TMP_ROOT / "ai_batch_jobs"),
    "METADATA_CACHE_DIR": str(_BEHAVIORAL_TMP_ROOT / "cache"),
    "BEETS_TRANSACTION_DIR": str(_BEHAVIORAL_TMP_ROOT / "transactions"),
    "BEETS_WEB_AUTH_DISABLED": "1",
}
(_BEHAVIORAL_TMP_ROOT / "config").mkdir(parents=True, exist_ok=True)
# A config.yaml in this suite-wide BEETSDIR stops a first-run test from writing
# the starter config here: its $canonical_artist paths would otherwise reach
# Beets' global config in every later test of the same process.
(_BEHAVIORAL_TMP_ROOT / "config" / "config.yaml").write_text(
    "# test suite placeholder (tests/test_ai_batch_retry_race.py)\n", encoding="utf-8")
_behavioral_env_patcher = mock.patch.dict(os.environ, _BEHAVIORAL_ENV_OVERRIDES, clear=False)
_behavioral_env_patcher.start()
atexit.register(_behavioral_env_patcher.stop)


def _import_app_for_behavioral_tests():
    """Import the real app.py once, with the env overrides above already in
    effect, so its module-level side effects (Beets Library, background
    threads) land in the throwaway temp directory instead of any real path.
    Must not touch the real music library or make network calls."""
    sys.path.insert(0, str(ROOT))
    import app as app_module
    return app_module


def setUpModule():
    """mock.patch.dict's .start() above only merges the overrides into
    os.environ once, at collection time (before any test in any module has
    run). Under `python -m unittest discover`, other test modules that run
    before this one (alphabetically) may mutate shared env vars like
    BEETS_WEB_AUTH_DISABLED / BEETS_WEB_AUTH_TOKEN / BEETS_WEB_PASSWORD
    without reverting them, silently overwriting our collection-time value
    by the time this module's tests actually execute -- observed as
    intermittent "Authentication is required" 503s from
    _enforce_security_boundary purely as a function of full-suite run
    order. Re-assert right before this module's tests run (unittest calls
    setUpModule automatically at that point) so the override always wins
    for our own tests, regardless of what ran earlier."""
    os.environ.update(_BEHAVIORAL_ENV_OVERRIDES)


try:
    APP = _import_app_for_behavioral_tests()
    _APP_IMPORT_ERROR = None
except Exception as _exc:  # pragma: no cover - environment-dependent
    APP = None
    _APP_IMPORT_ERROR = _exc


def _behavioral_scan_path() -> str:
    path = _BEHAVIORAL_TMP_ROOT / "scan_source"
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def _make_folder(batch_job_id: str, name: str, *, status: str, retry_count: int = 0, **extra) -> dict:
    folder = APP._ai_batch_folder_state(batch_job_id, f"{_behavioral_scan_path()}/{name}")
    folder.update({"status": status, "retry_count": retry_count})
    folder.update(extra)
    return folder


def _write_batch_state(batch_job_id: str, folders: dict, *, status: str = "completed_with_warnings") -> dict:
    state = APP._ai_batch_initial_state(batch_job_id, _behavioral_scan_path())
    state["status"] = status
    state["folder_states"] = folders
    APP._ai_batch_recompute_counts(state)
    APP._ai_batch_write_state(state)
    return state


def uuid_hex() -> str:
    import uuid as _uuid
    return _uuid.uuid4().hex[:12]


def _wait_until(predicate, timeout=5.0, interval=0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


@unittest.skipIf(APP is None, f"app.py could not be imported for behavioral tests: {_APP_IMPORT_ERROR}")
class BehavioralTestCase(unittest.TestCase):
    """Shared setup: isolate module-level mutable state between tests, and
    make sure nothing a test starts (registry entries, JobStore jobs,
    control dicts, worker threads) survives into the next test."""

    def setUp(self):
        self.batch_job_id = f"behavioral-{uuid_hex()}"
        self._job_ids: list = []
        with APP._ai_batch_worker_lock:
            APP._ai_batch_active_workers.pop(self.batch_job_id, None)
        # _behavioral_scan_path()'s directory must be a trusted import-source
        # root for _start_ai_batch_job's path validation (SEC-002 Wave 8) to
        # accept it -- patch it in explicitly rather than relying on
        # production's trusted-root list happening to already cover an
        # arbitrary test scratch directory.
        self._downloads_roots_patcher = patch_app_family(APP, "_DOWNLOADS_ROOTS", APP._DOWNLOADS_ROOTS + [str(_BEHAVIORAL_TMP_ROOT)]
        )
        self._downloads_roots_patcher.start()
        self.addCleanup(self._downloads_roots_patcher.stop)

    def track_job(self, job_id: str) -> None:
        """Register a real JobStore job this test started, so tearDown can
        wait for its worker thread to actually finish before removing it --
        the closest available proxy to "no test-created worker thread
        remains alive" without JobStore exposing raw Thread handles."""
        if job_id:
            self._job_ids.append(job_id)

    def tearDown(self):
        for job_id in self._job_ids:
            job = APP.jobs.get(job_id)
            if job is not None:
                _wait_until(lambda j=job: j.status != "running", timeout=10)
                self.assertNotEqual(
                    job.status, "running",
                    f"job {job_id} still running at test teardown -- worker thread leaked",
                )
            with APP.jobs._lock:
                APP.jobs._jobs.pop(job_id, None)

        _wait_until(lambda: not APP._ai_batch_worker_registered(self.batch_job_id), timeout=5)
        with APP._ai_batch_worker_lock:
            APP._ai_batch_active_workers.pop(self.batch_job_id, None)
        with APP._ai_batch_control_lock:
            APP._ai_batch_controls.pop(self.batch_job_id, None)

        state_file = APP._ai_batch_state_file(self.batch_job_id)
        if state_file.exists():
            state_file.unlink()


class HandoffValidationHelperTests(BehavioralTestCase):
    """_ai_batch_validate_worker_handoff is a small, directly testable
    startup-handoff validator (not pure -- it reads live process-local
    active-worker registry state to confirm ownership) extracted from
    the worker wrapper specifically so the handoff-timeout and
    startup-abort paths (required test: item 9, "handoff-timeout test
    without real 10s sleep") are directly unit-testable without a real 10s
    threading.Event wait or any thread scheduling."""

    def test_timeout_not_signaled_raises_without_any_sleep(self):
        with self.assertRaises(APP._AiBatchStartupAbortedError) as ctx:
            APP._ai_batch_validate_worker_handoff(
                self.batch_job_id, "some-job-id", signaled=False, aborted=False,
            )
        self.assertIn("timed out", str(ctx.exception))

    def test_explicit_abort_raises_even_when_signaled(self):
        with self.assertRaises(APP._AiBatchStartupAbortedError) as ctx:
            APP._ai_batch_validate_worker_handoff(
                self.batch_job_id, "some-job-id", signaled=True, aborted=True,
            )
        self.assertIn("aborted", str(ctx.exception))

    def test_missing_job_id_raises(self):
        with self.assertRaises(APP._AiBatchStartupAbortedError) as ctx:
            APP._ai_batch_validate_worker_handoff(
                self.batch_job_id, "", signaled=True, aborted=False,
            )
        self.assertIn("job ID", str(ctx.exception))

    def test_unpromoted_registry_raises_even_with_a_job_id_in_hand(self):
        # The registry, not the mere presence of a job_id string, is the
        # proof of a valid handoff -- promotion never happened here.
        with self.assertRaises(APP._AiBatchStartupAbortedError) as ctx:
            APP._ai_batch_validate_worker_handoff(
                self.batch_job_id, "some-job-id", signaled=True, aborted=False,
            )
        self.assertIn("ownership", str(ctx.exception))

    def test_valid_promoted_handoff_does_not_raise(self):
        APP._ai_batch_reserve_worker(self.batch_job_id)
        APP._ai_batch_promote_worker(self.batch_job_id, "some-job-id")
        try:
            APP._ai_batch_validate_worker_handoff(
                self.batch_job_id, "some-job-id", signaled=True, aborted=False,
            )
        finally:
            APP._ai_batch_release_worker(self.batch_job_id, expected="some-job-id")

    def test_mismatched_promoted_job_id_raises(self):
        # A different job_id was promoted for this batch (e.g. a newer
        # worker superseded this one) -- this caller's own job_id is stale.
        APP._ai_batch_reserve_worker(self.batch_job_id)
        APP._ai_batch_promote_worker(self.batch_job_id, "the-other-job-id")
        try:
            with self.assertRaises(APP._AiBatchStartupAbortedError):
                APP._ai_batch_validate_worker_handoff(
                    self.batch_job_id, "some-job-id", signaled=True, aborted=False,
                )
        finally:
            APP._ai_batch_release_worker(self.batch_job_id, expected="the-other-job-id")


class SimultaneousRecoverStartsExactlyOneWorkerTests(BehavioralTestCase):
    """Required behavioral test: simultaneous recover/retry (also covers the
    "startup reservation collision" case -- many concurrent callers racing
    _ai_batch_reserve_worker while the batch has no worker registered yet
    -- since the barrier below releases all 6 requests at the same instant)."""

    def test_concurrent_recover_requests_start_exactly_one_worker(self):
        folders = {
            "f1": _make_folder(self.batch_job_id, "f1", status="failed", failure_reason="boom"),
            "f2": _make_folder(self.batch_job_id, "f2", status="timed_out"),
        }
        _write_batch_state(self.batch_job_id, folders)

        start_calls = []
        real_start_python = APP.jobs.start_python

        def counting_start_python(fn, label="", metadata=None):
            start_calls.append(metadata)
            return real_start_python(fn, label=label, metadata=metadata)

        # _run_ai_batch_import would otherwise reach real AI-suggestion /
        # MusicBrainz work for the newly-requeued folders -- irrelevant to
        # what this test measures (worker start count) and would make real
        # network calls. Replaced with a fast, recording stub.
        run_calls = []
        # The stub stays busy until every request has answered. Otherwise a
        # request delayed past the barrier (a loaded CPU) can arrive after the
        # stub finished and released the batch, and correctly start a second
        # worker: a sequential retry, not the simultaneous race tested here.
        all_answered = threading.Event()

        def fake_run_ai_batch_import(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            run_calls.append(batch_job_id)
            all_answered.wait(timeout=10)
            return {"status": "completed_with_warnings"}

        barrier = threading.Barrier(6)
        results = []
        results_lock = threading.Lock()

        def call_recover():
            barrier.wait(timeout=5)
            with APP.app.test_client() as client:
                resp = client.post(
                    "/api/ai-batch-import/recover",
                    json={"batch_job_id": self.batch_job_id, "retry_failed": True},
                )
            with results_lock:
                results.append(resp.get_json())

        with mock.patch.object(APP.jobs, "start_python", side_effect=counting_start_python), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=fake_run_ai_batch_import):
            threads = [threading.Thread(target=call_recover) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            all_answered.set()

            self.assertEqual(len(results), 6, f"not all concurrent requests completed: {results}")
            # Identify the winner directly by response shape: the one
            # response that is both successful and not a reconnection.
            # Losers may land in one of two shapes: a real reconnection to
            # the winner's job (reconnected=True), or -- if the winner's
            # (here, fast-mocked) worker finishes and releases the registry
            # before a loser's poll ever observes the promoted job_id -- a
            # truthful, retryable "unconfirmed" ambiguity. Neither loser
            # shape may ever claim false success.
            winners = [r for r in results if r.get("ok") and not r.get("reconnected")]
            self.assertEqual(len(winners), 1, f"expected exactly one successful non-reconnected winner response: {results}")
            winner = winners[0]
            winner_job_id = winner.get("job_id")
            self.assertTrue(winner_job_id)
            self.track_job(winner_job_id)

            losers = [r for r in results if r is not winner]
            for r in losers:
                if r.get("reconnected"):
                    self.assertTrue(r.get("ok"), f"a reconnected response must be ok: {r}")
                    self.assertEqual(r.get("job_id"), winner_job_id, f"a reconnected response must reference the winner's job_id: {r}")
                else:
                    self.assertFalse(r.get("ok"), f"a non-reconnected loser response must not claim success: {r}")
                    self.assertTrue(r.get("retryable"), f"a non-reconnected loser response must be retryable: {r}")
                    self.assertTrue(
                        r.get("startup_in_progress") or r.get("startup_unconfirmed"),
                        f"unexpected loser response shape: {r}",
                    )

            # The winner's worker thread call into the mocked
            # _run_ai_batch_import happens asynchronously; wait for it while
            # the patch is still active (see WorkerCompletionCleanupTests).
            winner_job = APP.jobs.get(winner_job_id)
            self.assertIsNotNone(winner_job, f"winner job_id {winner_job_id} not found in JobStore")
            self.assertTrue(
                _wait_until(lambda: winner_job.status != "running", timeout=10),
                "winner worker job never finished",
            )

        self.assertEqual(
            len(start_calls), 1,
            f"jobs.start_python() must be called exactly once for concurrent recover requests, got {len(start_calls)}",
        )
        # Registry entry must not be left stuck after the winner finishes.
        _wait_until(lambda: self.batch_job_id not in APP._ai_batch_active_workers, timeout=5)
        with APP._ai_batch_worker_lock:
            self.assertNotIn(self.batch_job_id, APP._ai_batch_active_workers)


class StartupReservationCollisionDuringUnpromotedWindowTests(BehavioralTestCase):
    """Required test: startup reservation collision. Precisely targets the
    window where the registry entry is reserved (None) but not yet promoted
    to a real job_id -- a second caller arriving in exactly that window must
    reconnect, not start a second worker."""

    def test_second_caller_during_reserved_unpromoted_window_reconnects(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        entered_start_python = threading.Event()
        proceed = threading.Event()
        worker_release = threading.Event()
        start_calls = []
        real_start_python = APP.jobs.start_python

        def blocking_start_python(fn, label="", metadata=None):
            start_calls.append(metadata)
            entered_start_python.set()
            proceed.wait(timeout=10)
            return real_start_python(fn, label=label, metadata=metadata)

        def blocking_run_ai_batch_import(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            # Stays active/registered after promotion, so the second
            # caller's poll deterministically observes the promoted job_id
            # rather than racing a near-instant run-and-release against its
            # own 20ms poll interval.
            worker_release.wait(timeout=10)
            return {"status": "completed_with_warnings"}

        first_holder = {}

        def call_first():
            with APP.app.test_request_context():
                first_holder["response"] = APP._start_ai_batch_job(
                    _behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True,
                )

        with mock.patch.object(APP.jobs, "start_python", side_effect=blocking_start_python), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=blocking_run_ai_batch_import):
            first_thread = threading.Thread(target=call_first)
            first_thread.start()
            self.assertTrue(entered_start_python.wait(timeout=5), "first call never reached jobs.start_python()")

            # The registry must show a startup reservation (None) here --
            # not yet promoted to a job_id, since jobs.start_python() itself
            # hasn't returned.
            with APP._ai_batch_worker_lock:
                self.assertIn(self.batch_job_id, APP._ai_batch_active_workers)
                self.assertIsNone(APP._ai_batch_active_workers[self.batch_job_id])

            # Let the first call's jobs.start_python() proceed shortly after
            # the second call starts its bounded poll (_ai_batch_reconnect_
            # response waits up to 2s), so the second call observes the real
            # promotion landing instead of exhausting its poll.
            threading.Timer(0.3, proceed.set).start()

            with APP.app.test_request_context():
                second_response = APP._start_ai_batch_job(
                    _behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True,
                )
            second_payload = json.loads(second_response.get_data(as_text=True))

            first_thread.join(timeout=10)
            self.assertFalse(first_thread.is_alive(), "first _start_ai_batch_job call did not complete")

            first_payload = json.loads(first_holder["response"].get_data(as_text=True))
            first_job_id = first_payload.get("job_id")
            self.track_job(first_job_id)

            worker_release.set()
            self.assertTrue(
                _wait_until(lambda: APP.jobs.get(first_job_id).status != "running", timeout=5),
                "worker never finished after release",
            )

        self.assertEqual(
            len(start_calls), 1,
            "exactly one caller may reach jobs.start_python() while a startup reservation is held",
        )
        self.assertTrue(second_payload.get("ok"))
        self.assertTrue(second_payload.get("reconnected"), "second caller must reconnect during the reserved-unpromoted window")
        self.assertEqual(second_payload.get("job_id"), first_payload.get("job_id"))


class StartupFailureReleasesReservationTests(BehavioralTestCase):
    """Required behavioral test: startup failure cleanup."""

    def test_start_python_raising_releases_the_reservation(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        def raising_start_python(fn, label="", metadata=None):
            raise RuntimeError("simulated startup failure")

        with mock.patch.object(APP.jobs, "start_python", side_effect=raising_start_python):
            with self.assertRaises(RuntimeError):
                APP._start_ai_batch_job(_behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True)

        with APP._ai_batch_worker_lock:
            self.assertNotIn(
                self.batch_job_id, APP._ai_batch_active_workers,
                "a failed jobs.start_python() call must not leave the batch permanently reserved",
            )

        # A later legitimate call must be able to proceed normally.
        run_calls = []

        def fake_run_ai_batch_import(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            run_calls.append(batch_job_id)
            return {"status": "completed_with_warnings"}

        with patch_app_family(APP, "_run_ai_batch_import", side_effect=fake_run_ai_batch_import):
            with APP.app.test_request_context():
                resp = APP._start_ai_batch_job(_behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True)
            payload = json.loads(resp.get_data(as_text=True))
            job_id = payload.get("job_id")
            self.track_job(job_id)
            # Must wait for the worker to actually reach (and use) the mock
            # while the patch is still active -- see WorkerCompletionCleanupTests.
            self.assertTrue(
                _wait_until(lambda: APP.jobs.get(job_id).status != "running", timeout=5),
                "worker job never finished",
            )
        self.assertTrue(payload.get("ok"))
        self.assertNotIn(
            "reconnected", payload,
            "the recovered call should start a real worker, not report a stale reservation",
        )


class PostStartPreHeartbeatDuplicateWorkerRegressionTests(BehavioralTestCase):
    """Required regression test: a second recover request arriving after the
    first _start_ai_batch_job() call has already returned, but before the
    worker it started has made its first reconciled commit/heartbeat, must
    reconnect to the existing worker instead of starting a second one.

    This fails against commit 67c7592: the startup-only reservation
    (_ai_batch_active_starts) was released as soon as _start_ai_batch_job()
    itself returned -- well before the worker's first commit -- and the
    second request's own worker_alive read was fed by the still
    pre-reconciliation, all-terminal-looking folder_states snapshot, which
    _ai_batch_recalculate_batch_state's finalize branch stamps back to
    worker_alive=False."""

    def test_second_recover_during_post_start_pre_heartbeat_window_reconnects(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed", failure_reason="boom")}
        _write_batch_state(self.batch_job_id, folders)

        start_calls = []
        real_start_python = APP.jobs.start_python

        def counting_start_python(fn, label="", metadata=None):
            start_calls.append(metadata)
            return real_start_python(fn, label=label, metadata=metadata)

        worker_entered = threading.Event()
        release_worker = threading.Event()
        run_calls = []

        def blocking_run_ai_batch_import(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            # Simulates the real worker's window between being unblocked and
            # its own first _ai_batch_commit -- no state is written here, so
            # the persisted folder_states remains the pre-retry snapshot.
            run_calls.append(kwargs.get("job_id"))
            worker_entered.set()
            release_worker.wait(timeout=10)
            return {"status": "completed_with_warnings"}

        first_holder = {}

        def call_first():
            with APP.app.test_client() as client:
                resp = client.post(
                    "/api/ai-batch-import/recover",
                    json={"batch_job_id": self.batch_job_id, "retry_failed": True},
                )
            first_holder["response"] = resp.get_json()

        with mock.patch.object(APP.jobs, "start_python", side_effect=counting_start_python), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=blocking_run_ai_batch_import):
            first_thread = threading.Thread(target=call_first)
            first_thread.start()
            first_thread.join(timeout=10)
            self.assertFalse(first_thread.is_alive(), "first recover request did not complete")

            first_response = first_holder.get("response")
            self.assertIsNotNone(first_response)
            self.assertTrue(first_response.get("ok"))
            self.assertNotIn("reconnected", first_response, "first request should start a real worker, not reconnect")
            first_job_id = first_response.get("job_id")
            self.assertTrue(first_job_id)
            self.track_job(first_job_id)

            # The first _start_ai_batch_job() call has now fully returned.
            # Confirm the worker it started is running but has not yet
            # committed anything (still blocked before its first commit).
            self.assertTrue(worker_entered.wait(timeout=5), "worker never reached _run_ai_batch_import")

            with APP.app.test_client() as client:
                second_resp = client.post(
                    "/api/ai-batch-import/recover",
                    json={"batch_job_id": self.batch_job_id, "retry_failed": True},
                )
            second_response = second_resp.get_json()

            self.assertEqual(
                len(start_calls), 1,
                f"jobs.start_python() must be called exactly once; got {len(start_calls)} (a second "
                "call means a duplicate worker was started in the post-start/pre-heartbeat window)",
            )
            self.assertTrue(second_response.get("ok"))
            self.assertTrue(second_response.get("reconnected"), "second request must reconnect, not start a new worker")
            self.assertEqual(second_response.get("job_id"), first_job_id)

            matching_jobs = [j for j in APP.jobs.all() if (j.metadata or {}).get("batch_job_id") == self.batch_job_id]
            self.assertEqual(len(matching_jobs), 1, "exactly one JobStore job must exist for this batch")

            self.assertEqual(
                APP._ai_batch_active_worker_job_id(self.batch_job_id), first_job_id,
                "the active-worker registry must still identify the first worker",
            )

            release_worker.set()

        self.assertTrue(
            _wait_until(lambda: not APP._ai_batch_worker_registered(self.batch_job_id), timeout=5),
            "registry entry must be released after the worker completes",
        )


class WorkerCompletionCleanupTests(BehavioralTestCase):
    """Required test: worker completion cleanup."""

    def test_registry_released_after_completion_and_later_recovery_can_start(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        def fast_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            return {"status": "completed_with_warnings"}

        with patch_app_family(APP, "_run_ai_batch_import", side_effect=fast_run):
            with APP.app.test_request_context():
                resp = APP._start_ai_batch_job(_behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True)
            payload = json.loads(resp.get_data(as_text=True))
            self.assertTrue(payload.get("ok"))
            self.assertNotIn("reconnected", payload)
            job_id = payload.get("job_id")
            self.track_job(job_id)

            # The worker thread's call into the mocked _run_ai_batch_import
            # happens asynchronously in a background thread; the mock patch
            # must still be active when that call actually happens, so wait
            # for the job to finish while still inside the `with` block --
            # otherwise this races the patch being torn down and the real
            # (slow, network-calling) function could run instead.
            self.assertTrue(
                _wait_until(lambda: APP.jobs.get(job_id).status != "running", timeout=5),
                "worker job never finished",
            )

        self.assertTrue(
            _wait_until(lambda: not APP._ai_batch_worker_registered(self.batch_job_id), timeout=5),
            "registry must be released once the worker completes",
        )

        # A legitimate future recovery must be able to reserve/start again.
        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id))
        APP._ai_batch_release_worker(self.batch_job_id, expected=None)


class WorkerExceptionCleanupTests(BehavioralTestCase):
    """Required test: worker exception cleanup."""

    def test_registry_released_and_job_marked_failed_when_run_raises(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        def raising_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            raise RuntimeError("simulated worker failure")

        with patch_app_family(APP, "_run_ai_batch_import", side_effect=raising_run):
            with APP.app.test_request_context():
                resp = APP._start_ai_batch_job(_behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True)
            payload = json.loads(resp.get_data(as_text=True))
            job_id = payload.get("job_id")
            self.assertTrue(job_id)
            self.track_job(job_id)
            job = APP.jobs.get(job_id)
            self.assertIsNotNone(job)
            # See WorkerCompletionCleanupTests: must wait for the (mocked,
            # raising) worker to actually finish while the patch is still
            # active, or this races the patch teardown and the real function
            # could run instead of raising.
            self.assertTrue(_wait_until(lambda: job.status != "running", timeout=5), "worker job never finished")

        self.assertTrue(
            _wait_until(lambda: not APP._ai_batch_worker_registered(self.batch_job_id), timeout=5),
            "registry must be released even when the worker raises",
        )
        self.assertEqual(job.status, "failed", "the job must record the failure normally, not hang as running")

        # A later valid recover is not permanently blocked.
        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id))
        APP._ai_batch_release_worker(self.batch_job_id, expected=None)


class _PostSpawnStartupFailureBehaviorMixin:
    """Shared assertions for a post-spawn startup failure: jobs.start_python()
    has already succeeded (a worker thread exists and is blocked on the
    handoff), but something after that raises or otherwise fails. This
    exact shape is the confirmed blocker fixed in this update: previously
    the worker ignored job_id_ready.wait()'s return value and, after a real
    10s timeout, ran _run_ai_batch_import() anyway -- unregistered and
    unvalidated. Must fail against b0df112."""

    def _assert_post_spawn_failure_is_handled_safely(self, run_calls):
        with APP.app.test_client() as client:
            resp = client.post(
                "/api/ai-batch-import/recover",
                json={"batch_job_id": self.batch_job_id, "retry_failed": True},
            )
        payload = resp.get_json()
        self.assertFalse(payload.get("ok"), f"request must report startup failure, got: {payload}")

        matching_jobs = [j for j in APP.jobs.all() if (j.metadata or {}).get("batch_job_id") == self.batch_job_id]
        self.assertEqual(len(matching_jobs), 1, "exactly one JobStore job should have been created")
        job = matching_jobs[0]
        self.track_job(job.job_id)

        # Must abort promptly -- not wait out the (dangerous) 10s handoff
        # timeout before the worker notices anything is wrong.
        self.assertTrue(
            _wait_until(lambda: job.status != "running", timeout=2),
            "worker did not abort promptly; it must not silently wait out the handoff timeout",
        )
        self.assertEqual(job.status, "failed", "an aborted startup must settle as a normal job failure, never success")
        self.assertEqual(run_calls, [], "_run_ai_batch_import must never run after a post-spawn startup failure")

        self.assertTrue(
            _wait_until(lambda: not APP._ai_batch_worker_registered(self.batch_job_id), timeout=5),
            "registry must be released once the aborted worker exits",
        )
        # A later legitimate recovery must be possible -- no stuck reservation.
        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id), "a later valid recover must be able to reserve again")
        APP._ai_batch_release_worker(self.batch_job_id, expected=None)


class AssociationPersistenceFailureAbortsWorkerTests(_PostSpawnStartupFailureBehaviorMixin, BehavioralTestCase):
    """Required test (item 7): _ai_batch_persist_job_association raising
    after jobs.start_python() has already spawned the worker thread."""

    def test_association_persistence_failure_aborts_worker_without_running_batch_import(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        run_calls = []

        def fake_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            run_calls.append(batch_job_id)
            return {"status": "completed_with_warnings"}

        def raising_persist(batch_job_id, job_id):
            raise RuntimeError("simulated association-write failure")

        with patch_app_family(APP, "_ai_batch_persist_job_association", side_effect=raising_persist), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=fake_run):
            self._assert_post_spawn_failure_is_handled_safely(run_calls)


class PromotionFailureAbortsWorkerTests(_PostSpawnStartupFailureBehaviorMixin, BehavioralTestCase):
    """Required tests (item 8): _ai_batch_promote_worker returning False, and
    _ai_batch_promote_worker raising -- both after jobs.start_python() has
    already spawned the worker thread."""

    def _run_scenario(self, promote_side_effect):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        run_calls = []

        def fake_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            run_calls.append(batch_job_id)
            return {"status": "completed_with_warnings"}

        with patch_app_family(APP, "_ai_batch_promote_worker", side_effect=promote_side_effect), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=fake_run):
            self._assert_post_spawn_failure_is_handled_safely(run_calls)

    def test_promote_worker_returning_false_aborts_worker(self):
        self._run_scenario(lambda batch_job_id, job_id: False)

    def test_promote_worker_raising_aborts_worker(self):
        def raising_promote(batch_job_id, job_id):
            raise RuntimeError("simulated promotion failure")
        self._run_scenario(raising_promote)


class PostPromotionResponseConstructionFailureTests(_PostSpawnStartupFailureBehaviorMixin, BehavioralTestCase):
    """Required test: _ai_batch_public_state (response construction)
    raising after promotion has already succeeded, but before
    handoff_ready.set(). Must fail against 619d6df: the worker was already
    authorized (registry promoted) and unblocked before this call in the
    old ordering, so a failure here reported a startup failure to the
    caller while the worker kept running to completion."""

    def test_response_construction_failure_aborts_worker_before_handoff(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        run_calls = []

        def fake_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            run_calls.append(batch_job_id)
            return {"status": "completed_with_warnings"}

        def raising_public_state(state):
            raise RuntimeError("simulated response-construction failure")

        with patch_app_family(APP, "_ai_batch_public_state", side_effect=raising_public_state), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=fake_run):
            self._assert_post_spawn_failure_is_handled_safely(run_calls)


class ResponseBuiltBeforeHandoffTests(BehavioralTestCase):
    """Required companion test: on the successful path, the response must
    be fully constructed (including _ai_batch_public_state) before the
    worker is authorized to run, and the worker then runs normally."""

    def test_response_construction_completes_before_worker_is_unblocked(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        order = []
        real_public_state = APP._ai_batch_public_state

        def recording_public_state(state):
            order.append("response_built")
            return real_public_state(state)

        def recording_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            order.append("worker_ran")
            return {"status": "completed_with_warnings"}

        with patch_app_family(APP, "_ai_batch_public_state", side_effect=recording_public_state), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=recording_run):
            with APP.app.test_request_context():
                resp = APP._start_ai_batch_job(_behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True)
            payload = json.loads(resp.get_data(as_text=True))
            self.assertTrue(payload.get("ok"))
            job_id = payload.get("job_id")
            self.track_job(job_id)
            self.assertTrue(
                _wait_until(lambda: APP.jobs.get(job_id).status != "running", timeout=5),
                "worker never finished",
            )

        self.assertEqual(
            order, ["response_built", "worker_ran"],
            "the response must be fully built before the worker is authorized to run",
        )


class PauseOwnershipTests(BehavioralTestCase):
    """Required test (item 10): pause must not release active-worker
    registry ownership, and a concurrent recover/retry request must
    reconnect to the same active job rather than starting a second worker."""

    def test_pause_does_not_release_ownership_and_recover_reconnects(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        worker_entered = threading.Event()
        release_worker = threading.Event()
        start_calls = []
        real_start_python = APP.jobs.start_python

        def counting_start_python(fn, label="", metadata=None):
            start_calls.append(metadata)
            return real_start_python(fn, label=label, metadata=metadata)

        def blocked_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            worker_entered.set()
            release_worker.wait(timeout=10)
            return {"status": "completed_with_warnings"}

        with mock.patch.object(APP.jobs, "start_python", side_effect=counting_start_python), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=blocked_run):
            with APP.app.test_request_context():
                resp = APP._start_ai_batch_job(_behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True)
            payload = json.loads(resp.get_data(as_text=True))
            job_id = payload.get("job_id")
            self.assertTrue(job_id)
            self.track_job(job_id)
            self.assertTrue(worker_entered.wait(timeout=5), "worker never started")

            with APP.app.test_client() as client:
                pause_resp = client.post("/api/ai-batch-pause", json={"batch_job_id": self.batch_job_id})
            self.assertTrue(pause_resp.get_json().get("ok"))

            # Ownership must remain with the active worker after pause.
            self.assertEqual(
                APP._ai_batch_active_worker_job_id(self.batch_job_id), job_id,
                "pause must not release active-worker registry ownership",
            )

            with APP.app.test_client() as client:
                recover_resp = client.post(
                    "/api/ai-batch-import/recover",
                    json={"batch_job_id": self.batch_job_id, "retry_failed": True},
                )
            recover_payload = recover_resp.get_json()

            self.assertEqual(len(start_calls), 1, "pause + recover must not start a second worker")
            self.assertTrue(recover_payload.get("ok"))
            self.assertTrue(recover_payload.get("reconnected"), "recover must reconnect to the paused-but-active worker")
            self.assertEqual(recover_payload.get("job_id"), job_id)

            release_worker.set()
            self.assertTrue(
                _wait_until(lambda: APP.jobs.get(job_id).status != "running", timeout=5),
                "worker never finished after release",
            )

        self.assertTrue(
            _wait_until(lambda: not APP._ai_batch_worker_registered(self.batch_job_id), timeout=5),
            "registry must clear once the worker actually completes",
        )


class StopOwnershipTests(BehavioralTestCase):
    """Required test (item 11): stop must trigger JobStore cancellation, but
    the active-worker registry must keep ownership until the worker thread
    actually exits -- JobStore's kill() is only a cooperative cancellation
    request, not proof the thread has stopped running. The registry tracks
    real thread lifetime, not just JobStore status."""

    def test_stop_triggers_kill_but_ownership_persists_until_worker_exits(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        worker_entered = threading.Event()
        release_worker = threading.Event()
        start_calls = []
        real_start_python = APP.jobs.start_python

        def counting_start_python(fn, label="", metadata=None):
            start_calls.append(metadata)
            return real_start_python(fn, label=label, metadata=metadata)

        def blocked_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            worker_entered.set()
            # Deliberately ignores cancel_event, the same way a real
            # long-running step would until its own next cooperative
            # checkpoint -- simulates "the underlying worker thread has not
            # exited yet" after stop requests cancellation.
            release_worker.wait(timeout=10)
            return {"status": "canceled"}

        with mock.patch.object(APP.jobs, "start_python", side_effect=counting_start_python), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=blocked_run):
            with APP.app.test_request_context():
                resp = APP._start_ai_batch_job(_behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True)
            payload = json.loads(resp.get_data(as_text=True))
            job_id = payload.get("job_id")
            self.assertTrue(job_id)
            self.track_job(job_id)
            self.assertTrue(worker_entered.wait(timeout=5), "worker never started")
            job = APP.jobs.get(job_id)

            with APP.app.test_client() as client:
                stop_resp = client.post("/api/ai-batch-stop", json={"batch_job_id": self.batch_job_id})
            self.assertTrue(stop_resp.get_json().get("ok"))

            # JobStore cancellation was requested...
            self.assertTrue(job._cancel.is_set(), "stop must request JobStore cancellation")
            # ...but the worker thread is still alive: our mock ignores the
            # cooperative cancel event, just like real long-running work
            # would until its own next checkpoint.
            self.assertEqual(job.status, "running")
            # Ownership must remain assigned until the wrapper's own finally
            # actually runs -- not merely because kill() was requested.
            self.assertEqual(
                APP._ai_batch_active_worker_job_id(self.batch_job_id), job_id,
                "registry ownership must persist until the worker thread actually exits",
            )

            # A second start/recover attempt must not create a duplicate
            # worker while the first thread is still alive.
            with APP.app.test_client() as client:
                recover_resp = client.post(
                    "/api/ai-batch-import/recover",
                    json={"batch_job_id": self.batch_job_id, "retry_failed": True},
                )
            recover_payload = recover_resp.get_json()
            self.assertEqual(len(start_calls), 1, "a stopped-but-not-yet-exited worker must not allow a second start")
            self.assertTrue(recover_payload.get("reconnected"), "recover must reconnect to the still-alive stopped worker")

            release_worker.set()
            self.assertTrue(
                _wait_until(lambda: job.status != "running", timeout=5),
                "worker never finished after release",
            )

        self.assertTrue(
            _wait_until(lambda: not APP._ai_batch_worker_registered(self.batch_job_id), timeout=5),
            "registry must clear once the stopped worker actually exits",
        )
        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id), "a later legitimate recovery must be possible")
        APP._ai_batch_release_worker(self.batch_job_id, expected=None)


class RecoverRouteUnpromotedReservationTests(BehavioralTestCase):
    """Required test: a second caller hitting /api/ai-batch-import/recover
    while the first caller's reservation is still startup-reserved
    (unpromoted) must receive a truthful HTTP 409, never a fake
    reconnected=True with the bare batch_job_id standing in for a job_id
    that doesn't exist yet. Must fail against 619d6df."""

    def test_second_caller_gets_truthful_409_not_fake_reconnect(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        entered_start_python = threading.Event()
        proceed = threading.Event()
        worker_entered = threading.Event()
        release_worker = threading.Event()
        start_calls = []
        real_start_python = APP.jobs.start_python

        def blocking_start_python(fn, label="", metadata=None):
            start_calls.append(metadata)
            entered_start_python.set()
            proceed.wait(timeout=10)
            return real_start_python(fn, label=label, metadata=metadata)

        def blocking_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            # Stays active after promotion, so a later call genuinely
            # reconnects to a live job rather than the batch having already
            # fully finished (which would legitimately start a new attempt
            # instead, since this fake never reconciles the folder).
            worker_entered.set()
            release_worker.wait(timeout=10)
            return {"status": "completed_with_warnings"}

        first_holder = {}

        def call_first():
            with APP.app.test_request_context():
                first_holder["response"] = APP._start_ai_batch_job(
                    _behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True,
                )

        with mock.patch.object(APP.jobs, "start_python", side_effect=blocking_start_python), \
             patch_app_family(APP, "_run_ai_batch_import", side_effect=blocking_run):
            first_thread = threading.Thread(target=call_first)
            first_thread.start()
            self.assertTrue(entered_start_python.wait(timeout=5), "first call never reached jobs.start_python()")

            # Caller A is now blocked inside jobs.start_python() itself --
            # the registry, if anything, can only show a startup reservation
            # (None), never a promoted job_id.
            with APP.app.test_client() as client:
                second_resp = client.post(
                    "/api/ai-batch-import/recover",
                    json={"batch_job_id": self.batch_job_id, "retry_failed": True},
                )
            second_payload = second_resp.get_json()

            proceed.set()
            first_thread.join(timeout=10)
            self.assertFalse(first_thread.is_alive())
            self.assertTrue(worker_entered.wait(timeout=5), "worker never became active after promotion")

            first_payload = json.loads(first_holder["response"].get_data(as_text=True))
            first_job_id = first_payload.get("job_id")
            self.track_job(first_job_id)

            # After promotion, a later call reconnects to the real, still
            # active job ID -- not another fresh start.
            with APP.app.test_client() as client:
                third_resp = client.post(
                    "/api/ai-batch-import/recover",
                    json={"batch_job_id": self.batch_job_id, "retry_failed": True},
                )
            third_payload = third_resp.get_json()

            release_worker.set()
            self.assertTrue(
                _wait_until(lambda: APP.jobs.get(first_job_id).status != "running", timeout=5),
                "worker never finished after release",
            )

        self.assertEqual(second_resp.status_code, 409)
        self.assertFalse(second_payload.get("ok"))
        self.assertFalse(second_payload.get("reconnected"))
        self.assertTrue(second_payload.get("retryable"))
        self.assertTrue(second_payload.get("startup_in_progress"))
        self.assertNotEqual(
            second_payload.get("job_id"), self.batch_job_id,
            "must never report the bare batch_job_id as though it were a real JobStore job_id",
        )
        self.assertEqual(len(start_calls), 1, "jobs.start_python() must still be called exactly once")

        self.assertTrue(third_payload.get("ok"))
        self.assertTrue(third_payload.get("reconnected"))
        self.assertEqual(third_payload.get("job_id"), first_job_id)


def _start_old_job(batch_job_id: str, label: str):
    """Start and run to completion a real, fast, successful JobStore job
    tagged with batch_job_id -- used to simulate a persisted job_id
    association pointing at an older (or wrong-batch) completed run."""
    job = APP.jobs.start_python(
        lambda log, cancel=None: {"status": "completed_with_warnings"},
        label=label,
        metadata={"type": "ai-batch-import", "batch_job_id": batch_job_id},
    )
    assert _wait_until(lambda: job.status != "running", timeout=5), "old job never finished"
    assert job.status == "success"
    return job


class StaleSameBatchSuccessfulJobNotAcceptedTests(BehavioralTestCase):
    """Required test 1: an older, genuinely successful JobStore job for the
    SAME batch_job_id must never be accepted as proof of the CURRENT
    startup attempt just because it's referenced by persisted state and
    JobStore confirms it succeeded. Must fail against 58a65a0."""

    def test_stale_same_batch_success_is_not_accepted(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        state = _write_batch_state(self.batch_job_id, folders)
        old_job = _start_old_job(self.batch_job_id, "old same-batch run")
        self.track_job(old_job.job_id)
        state["job_id"] = old_job.job_id
        APP._ai_batch_write_state(state)

        # A new startup reservation is created, then disappears before
        # ever promoting -- e.g. a startup abort.
        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id))
        APP._ai_batch_release_worker(self.batch_job_id, expected=None)

        with APP.app.test_request_context():
            resp, status_code = APP._ai_batch_reconnect_response(self.batch_job_id)
        payload = json.loads(resp.get_data(as_text=True))

        self.assertEqual(status_code, 409)
        self.assertFalse(payload.get("ok"))
        self.assertFalse(payload.get("reconnected"))
        self.assertTrue(payload.get("retryable"))
        self.assertTrue(payload.get("startup_unconfirmed"))
        self.assertNotEqual(payload.get("job_id"), old_job.job_id, "the stale successful job must not be accepted as this attempt")


class WrongBatchSuccessfulJobNotAcceptedTests(BehavioralTestCase):
    """Required test 2: a successful JobStore job that actually belongs to
    a *different* batch_job_id must never be accepted, even if this
    batch's persisted state happens to reference it (a stale/crossed
    association). Must fail against 58a65a0."""

    def test_wrong_batch_success_is_not_accepted(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        state = _write_batch_state(self.batch_job_id, folders)
        other_batch_id = f"other-batch-{uuid_hex()}"
        other_job = _start_old_job(other_batch_id, "unrelated batch run")
        self.track_job(other_job.job_id)
        # Simulate a stale/crossed association: this batch's persisted
        # state points at a job that belongs to a different batch.
        state["job_id"] = other_job.job_id
        APP._ai_batch_write_state(state)

        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id))
        APP._ai_batch_release_worker(self.batch_job_id, expected=None)

        with APP.app.test_request_context():
            resp, status_code = APP._ai_batch_reconnect_response(self.batch_job_id)
        payload = json.loads(resp.get_data(as_text=True))

        self.assertEqual(status_code, 409)
        self.assertFalse(payload.get("ok"))
        self.assertFalse(payload.get("reconnected"))
        self.assertTrue(payload.get("retryable"))
        self.assertTrue(payload.get("startup_unconfirmed"))
        self.assertNotEqual(payload.get("job_id"), other_job.job_id)


class StartupUnconfirmedResponseContractTests(BehavioralTestCase):
    def test_startup_unconfirmed_response_has_operator_error_message_and_no_worker(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id))
        APP._ai_batch_release_worker(self.batch_job_id, expected=None)

        with mock.patch.object(APP.jobs, "start_python", wraps=APP.jobs.start_python) as start_python:
            with APP.app.test_request_context():
                resp, status_code = APP._ai_batch_reconnect_response(self.batch_job_id)
        payload = json.loads(resp.get_data(as_text=True))

        self.assertEqual(status_code, 409)
        self.assertTrue(payload.get("startup_unconfirmed"))
        self.assertTrue(payload.get("retryable"))
        self.assertFalse(payload.get("reconnected"))
        self.assertEqual(payload.get("error"), payload.get("message"))
        self.assertIn("Refresh batch status", payload.get("error", ""))
        self.assertIn("retry if needed", payload.get("error", ""))
        self.assertNotIn("job_id", payload)
        start_python.assert_not_called()


class HistoricalSuccessfulJobWithNoReservationTests(BehavioralTestCase):
    """Required test 3: no active registry entry at all, only a persisted
    old successful job -- must not return successful reconnection."""

    def test_no_reservation_and_old_success_cannot_reconnect(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        state = _write_batch_state(self.batch_job_id, folders)
        old_job = _start_old_job(self.batch_job_id, "old run, no reservation")
        self.track_job(old_job.job_id)
        state["job_id"] = old_job.job_id
        APP._ai_batch_write_state(state)

        self.assertFalse(APP._ai_batch_worker_registered(self.batch_job_id))

        with APP.app.test_request_context():
            resp, status_code = APP._ai_batch_reconnect_response(self.batch_job_id)
        payload = json.loads(resp.get_data(as_text=True))

        self.assertEqual(status_code, 409)
        self.assertFalse(payload.get("ok"))
        self.assertFalse(payload.get("reconnected"))


class LegitimateFastCompletionReportsUnconfirmedTests(BehavioralTestCase):
    """Required test 4: a real current worker that reserves, promotes,
    runs, completes, and releases before the losing caller ever observes
    its promoted registry entry must still get the conservative
    startup_unconfirmed 409 -- never a false reconnected=True -- since the
    losing caller never directly observed the live promotion. This is
    intentionally conservative; the normal status endpoint remains the
    source of truth for what actually happened."""

    def test_fast_completion_without_observed_promotion_is_unconfirmed(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        def fast_run(batch_job_id, scan_path, log, cancel_event=None, update_state=None, **kwargs):
            return {"status": "completed_with_warnings"}

        with patch_app_family(APP, "_run_ai_batch_import", side_effect=fast_run):
            with APP.app.test_request_context():
                resp = APP._start_ai_batch_job(_behavioral_scan_path(), recover_batch_job_id=self.batch_job_id, retry_failed=True)
            payload = json.loads(resp.get_data(as_text=True))
            job_id = payload.get("job_id")
            self.assertTrue(job_id)
            self.track_job(job_id)
            # Wait for the real worker to fully complete and release its
            # registry entry while the mock is still active.
            self.assertTrue(
                _wait_until(lambda: not APP._ai_batch_worker_registered(self.batch_job_id), timeout=5),
                "worker never completed and released",
            )
            self.assertTrue(_wait_until(lambda: APP.jobs.get(job_id).status != "running", timeout=5))

        # The losing caller polls only after the registry has already
        # emptied -- it never directly observed the live promotion.
        with APP.app.test_request_context():
            resp2, status_code = APP._ai_batch_reconnect_response(self.batch_job_id)
        payload2 = json.loads(resp2.get_data(as_text=True))
        self.assertEqual(status_code, 409)
        self.assertFalse(payload2.get("ok"))
        self.assertFalse(payload2.get("reconnected"))
        self.assertTrue(payload2.get("startup_unconfirmed"))

        # The normal batch-status endpoint remains the source of truth and
        # accurately reflects the completed batch.
        with APP.app.test_client() as client:
            status_resp = client.get("/api/ai-batch-import/status", query_string={"batch_job_id": self.batch_job_id})
        status_payload = status_resp.get_json()
        self.assertTrue(status_payload.get("ok"))
        self.assertEqual(status_payload["state"].get("job_id"), job_id)


class _LosingCallerPostSpawnFailureBehaviorMixin:
    """Shared assertions for a losing caller (lost the reservation race)
    polling while the winner's post-spawn startup fails. The losing
    caller's *actual HTTP response* -- not just the winner's own direct
    result -- must be a truthful, retryable failure, never reconnected=True."""

    def _assert_losing_caller_sees_truthful_failure(self, winner_patches, run_calls):
        entered_patch = threading.Event()
        proceed = threading.Event()

        def wrap_with_delay(fn):
            def wrapped(*args, **kwargs):
                entered_patch.set()
                proceed.wait(timeout=10)
                return fn(*args, **kwargs)
            return wrapped

        first_holder = {}

        def call_first():
            with APP.app.test_client() as client:
                first_holder["response"] = client.post(
                    "/api/ai-batch-import/recover",
                    json={"batch_job_id": self.batch_job_id, "retry_failed": True},
                )

        with patch_app_family(APP, "_run_ai_batch_import", side_effect=lambda *a, **k: (run_calls.append(1), {"status": "completed_with_warnings"})[1]), \
             winner_patches(wrap_with_delay):
            first_thread = threading.Thread(target=call_first)
            first_thread.start()
            self.assertTrue(entered_patch.wait(timeout=5), "winner never reached the delayed call")

            # Release shortly after caller B starts polling, so caller B's
            # bounded wait observes the registry entry actually disappear
            # (the winner's abort+release), not just "still starting."
            threading.Timer(0.3, proceed.set).start()

            with APP.app.test_client() as client:
                second_resp = client.post(
                    "/api/ai-batch-import/recover",
                    json={"batch_job_id": self.batch_job_id, "retry_failed": True},
                )
            second_payload = second_resp.get_json()

            first_thread.join(timeout=10)
            self.assertFalse(first_thread.is_alive())

        first_payload = first_holder["response"].get_json()
        self.assertFalse(first_payload.get("ok"), f"winner call should report startup failure, got: {first_payload}")

        self.assertFalse(second_payload.get("ok"), f"losing caller must not report success, got: {second_payload}")
        self.assertFalse(second_payload.get("reconnected"), "losing caller must never receive reconnected=True for a failed winner")
        self.assertTrue(second_payload.get("retryable"))
        self.assertEqual(run_calls, [], "_run_ai_batch_import must never run after a post-spawn startup failure")

        self.assertTrue(
            _wait_until(lambda: not APP._ai_batch_worker_registered(self.batch_job_id), timeout=5),
            "registry must clear after the aborted worker exits",
        )
        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id), "a later valid recover must be able to reserve again")
        APP._ai_batch_release_worker(self.batch_job_id, expected=None)


class LosingCallerAssociationFailureTests(_LosingCallerPostSpawnFailureBehaviorMixin, BehavioralTestCase):
    """Required test: a losing caller polling while the winner's
    _ai_batch_persist_job_association fails must see a truthful failure,
    never reconnected=True."""

    def test_losing_caller_sees_truthful_failure_not_reconnected(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)
        run_calls = []

        def winner_patches(wrap):
            def raising_persist(batch_job_id, job_id):
                raise RuntimeError("simulated association-write failure")
            return patch_app_family(APP, "_ai_batch_persist_job_association", side_effect=wrap(raising_persist))

        self._assert_losing_caller_sees_truthful_failure(winner_patches, run_calls)


class LosingCallerPromotionFailureTests(_LosingCallerPostSpawnFailureBehaviorMixin, BehavioralTestCase):
    """Required tests: a losing caller polling while the winner's
    _ai_batch_promote_worker fails (returns False, or raises) must see a
    truthful failure, never reconnected=True."""

    def test_losing_caller_sees_truthful_failure_when_promotion_returns_false(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)
        run_calls = []

        def winner_patches(wrap):
            return patch_app_family(APP, "_ai_batch_promote_worker", side_effect=wrap(lambda batch_job_id, job_id: False))

        self._assert_losing_caller_sees_truthful_failure(winner_patches, run_calls)

    def test_losing_caller_sees_truthful_failure_when_promotion_raises(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)
        run_calls = []

        def winner_patches(wrap):
            def raising_promote(batch_job_id, job_id):
                raise RuntimeError("simulated promotion failure")
            return patch_app_family(APP, "_ai_batch_promote_worker", side_effect=wrap(raising_promote))

        self._assert_losing_caller_sees_truthful_failure(winner_patches, run_calls)


class OwnershipSafeReleaseTests(BehavioralTestCase):
    """Required test: ownership-safe release. A stale worker's cleanup call
    (an old/superseded ownership token) must never remove a different
    worker's current registration."""

    def test_stale_token_release_does_not_remove_a_newer_registration(self):
        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id))
        self.assertTrue(APP._ai_batch_promote_worker(self.batch_job_id, "old-job-id"))

        # Simulate the slot having since been reassigned to a different
        # job_id (e.g. by test setup mimicking a superseding legitimate
        # worker), then an old worker's delayed cleanup arriving late.
        with APP._ai_batch_worker_lock:
            APP._ai_batch_active_workers[self.batch_job_id] = "new-job-id"
        APP._ai_batch_release_worker(self.batch_job_id, expected="old-job-id")

        self.assertEqual(
            APP._ai_batch_active_worker_job_id(self.batch_job_id), "new-job-id",
            "a stale release must not remove a newer worker's registration",
        )
        # The real, current owner's release must still work normally.
        APP._ai_batch_release_worker(self.batch_job_id, expected="new-job-id")
        self.assertFalse(APP._ai_batch_worker_registered(self.batch_job_id))

    def test_none_expected_release_does_not_remove_an_already_promoted_entry(self):
        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id))
        self.assertTrue(APP._ai_batch_promote_worker(self.batch_job_id, "real-job-id"))

        # A startup-failure-path release (expected=None) must not clobber an
        # entry a legitimate worker has already been promoted into.
        APP._ai_batch_release_worker(self.batch_job_id, expected=None)

        self.assertEqual(APP._ai_batch_active_worker_job_id(self.batch_job_id), "real-job-id")
        APP._ai_batch_release_worker(self.batch_job_id, expected="real-job-id")
        self.assertFalse(APP._ai_batch_worker_registered(self.batch_job_id))


class ReconcileStateRegistryBehavioralTests(BehavioralTestCase):
    """Behavioral counterpart to ReconcileStateRegistryPrecedenceTests: a
    registered worker's activity must survive reconciliation even when the
    persisted folder_states snapshot looks fully terminal (the exact stale
    pre-reconciliation shape that triggered the original bug)."""

    def test_worker_alive_stays_true_despite_all_terminal_folder_snapshot(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        state = _write_batch_state(self.batch_job_id, folders, status="running")
        state["job_id"] = "registered-job-id"
        APP._ai_batch_write_state(state)

        self.assertTrue(APP._ai_batch_reserve_worker(self.batch_job_id))
        self.assertTrue(APP._ai_batch_promote_worker(self.batch_job_id, "registered-job-id"))
        try:
            reconciled = APP._ai_batch_reconcile_state(dict(state))
            self.assertTrue(reconciled.get("worker_alive"), "registry-confirmed activity must outrank a stale terminal snapshot")
            self.assertEqual(reconciled.get("status"), "running", "reconciliation must not finalize/rewrite status while the worker is registered")

            persisted = APP._ai_batch_load_state(self.batch_job_id)
            self.assertEqual(persisted["folder_states"]["f1"]["status"], "failed", "reconciliation must not rewrite folder outcomes while a worker is registered")
        finally:
            APP._ai_batch_release_worker(self.batch_job_id, expected="registered-job-id")


class RetryReconciliationRegressionTests(BehavioralTestCase):
    """Required behavioral tests: premature finalization + stale-writer
    prevention, exercised together as an end-to-end regression test for the
    original live bug (retry logged "N requeued" immediately followed by
    "batch is terminal", with folders reverted rather than reprocessed)."""

    def setUp(self):
        super().setUp()
        self._suggestions_patcher = patch_app_family(APP, "_ai_batch_run_folders", return_value="done",
        )
        self._decisions_patcher = patch_app_family(APP, "_ai_batch_process_decisions", return_value={},
        )
        self._suggestions_patcher.start()
        self._decisions_patcher.start()
        self.addCleanup(self._suggestions_patcher.stop)
        self.addCleanup(self._decisions_patcher.stop)

    def test_retry_failed_reconciliation_requeues_and_does_not_report_terminal(self):
        folders = {
            "f1": _make_folder(self.batch_job_id, "f1", status="failed", retry_count=0, failure_reason="boom"),
            "f2": _make_folder(self.batch_job_id, "f2", status="timed_out", retry_count=1),
            "f3": _make_folder(self.batch_job_id, "f3", status="review_created"),  # already terminal, not retryable
        }
        _write_batch_state(self.batch_job_id, folders)

        result = APP._run_ai_batch_import(
            self.batch_job_id, _behavioral_scan_path(), log=[],
            recover=True, retry_failed=True, job_id="test-job",
        )

        self.assertNotEqual(
            result.get("status"), "completed_with_warnings",
            "batch must not immediately report itself terminal when retryable folders exist",
        )
        self.assertNotIn(result.get("status"), APP._AI_BATCH_TERMINAL_STATUSES)
        self.assertGreater(result.get("folders_unfinished", 0), 0)

        persisted = APP._ai_batch_load_state(self.batch_job_id)
        pf1 = persisted["folder_states"]["f1"]
        pf2 = persisted["folder_states"]["f2"]
        self.assertEqual(pf1["status"], "ai_queued")
        self.assertEqual(pf1["retry_count"], 1)
        self.assertEqual(pf2["status"], "ai_queued")
        self.assertEqual(pf2["retry_count"], 2)
        # The already-terminal, non-retryable folder must be untouched.
        self.assertEqual(persisted["folder_states"]["f3"]["status"], "review_created")

    def test_suggestion_processing_is_reached_after_reconciliation(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="failed")}
        _write_batch_state(self.batch_job_id, folders)

        APP._run_ai_batch_import(
            self.batch_job_id, _behavioral_scan_path(), log=[],
            recover=True, retry_failed=True, job_id="test-job",
        )

        self.assertTrue(APP._ai_batch_run_folders.called)
        self.assertTrue(APP._ai_batch_process_decisions.called)


class FreshBatchSourceScanRevisionTests(BehavioralTestCase):
    """Regression for the live source-scan-of-/downloads failure: 'ERROR:
    expected_revision is required to update existing batch <id> ...'.

    _start_ai_batch_job creates (and bumps the revision of) the batch's
    store row before it unblocks the worker. On a fresh (non-recover) run
    the worker's _run_ai_batch_import previously built a brand-new
    _ai_batch_initial_state, which carries no `revision`; its first
    _ai_batch_commit therefore attempted an un-revisioned update of the
    already-existing row, which the ARCH-010 CAS contract correctly rejects
    with the exact error the user saw. The worker must instead load the
    persisted row and thread its current revision through every commit."""

    def setUp(self):
        super().setUp()
        self._suggestions_patcher = patch_app_family(APP, "_ai_batch_run_folders", return_value="done")
        self._decisions_patcher = patch_app_family(APP, "_ai_batch_process_decisions", return_value={})
        self._suggestions_patcher.start()
        self._decisions_patcher.start()
        self.addCleanup(self._suggestions_patcher.stop)
        self.addCleanup(self._decisions_patcher.stop)

    def _simulate_startup_created_row(self) -> int:
        # Mirror _start_ai_batch_job's non-recover startup: an initial
        # commit (INSERT -> revision 1) followed by the status/job_id commit
        # (UPDATE -> revision 2) -- both land before the worker is unblocked.
        startup_state = APP._ai_batch_initial_state(self.batch_job_id, _behavioral_scan_path())
        APP._ai_batch_commit(startup_state, None)
        startup_state["status"] = "running"
        startup_state["job_id"] = "test-job"
        APP._ai_batch_commit(startup_state, None)
        persisted = APP._ai_batch_load_state(self.batch_job_id)
        self.assertIsNotNone(persisted, "startup must have created a durable batch row")
        self.assertGreaterEqual(persisted["revision"], 2)
        return persisted["revision"]

    def test_fresh_worker_commit_threads_startup_revision(self):
        start_rev = self._simulate_startup_created_row()

        # On unfixed code this raises ValueError("expected_revision is
        # required to update existing batch ..."); after the fix the
        # worker loads the row, threads its revision, and the update
        # succeeds with the CAS contract intact.
        result = APP._run_ai_batch_import(
            self.batch_job_id, _behavioral_scan_path(), log=[],
            recover=False, job_id="test-job",
        )

        self.assertIsInstance(result, dict)
        persisted = APP._ai_batch_load_state(self.batch_job_id)
        self.assertIsNotNone(persisted)
        # The worker's commits bumped the revision forward from the
        # startup-created row -- no silent overwrite, no reset to 1.
        self.assertGreater(persisted["revision"], start_rev)


class ContradictoryTerminalStateHealingTests(BehavioralTestCase):
    def test_terminal_status_with_unfinished_folder_reopens(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="ai_queued")}
        state = _write_batch_state(self.batch_job_id, folders, status="completed_with_warnings")

        changed = APP._ai_batch_recalculate_batch_state(state)

        self.assertTrue(changed)
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state["completed_at"])

    def test_canceled_status_does_not_reopen(self):
        folders = {"f1": _make_folder(self.batch_job_id, "f1", status="ai_queued")}
        state = _write_batch_state(self.batch_job_id, folders, status="canceled")

        changed = APP._ai_batch_recalculate_batch_state(state)

        self.assertFalse(changed)
        self.assertEqual(state["status"], "canceled")

    def test_genuinely_completed_batch_does_not_reopen_and_no_folder_is_requeued(self):
        folders = {
            "f1": _make_folder(self.batch_job_id, "f1", status="review_created"),
            "f2": _make_folder(self.batch_job_id, "f2", status="imported"),
        }
        state = _write_batch_state(self.batch_job_id, folders, status="running")

        changed = APP._ai_batch_recalculate_batch_state(state)

        self.assertTrue(changed)
        self.assertIn(state["status"], APP._AI_BATCH_TERMINAL_STATUSES)
        self.assertEqual(state["folder_states"]["f1"]["status"], "review_created")
        self.assertEqual(state["folder_states"]["f2"]["status"], "imported")


class RetryExhaustionStateTransitionTests(BehavioralTestCase):
    def setUp(self):
        super().setUp()
        self._suggestions_patcher = patch_app_family(APP, "_ai_batch_run_folders", return_value="done")
        self._decisions_patcher = patch_app_family(APP, "_ai_batch_process_decisions", return_value={})
        self._suggestions_patcher.start()
        self._decisions_patcher.start()
        self.addCleanup(self._suggestions_patcher.stop)
        self.addCleanup(self._decisions_patcher.stop)

    def _retry_once(self):
        return APP._run_ai_batch_import(
            self.batch_job_id, _behavioral_scan_path(), log=[],
            recover=True, retry_failed=True, job_id="test-job",
        )

    def test_retry_counts_zero_one_two_can_retry_three_cannot(self):
        # The original attempt that produced the first failure is not
        # counted as a retry; retry_count tracks *retry* attempts only, so
        # retry_count values 0/1/2 (three prior retries at most) may retry
        # again, and retry_count 3 (== _AI_BATCH_MAX_FOLDER_RETRIES) may not.
        folders = {
            "f0": _make_folder(self.batch_job_id, "f0", status="failed", retry_count=0),
            "f1": _make_folder(self.batch_job_id, "f1", status="failed", retry_count=1),
            "f2": _make_folder(self.batch_job_id, "f2", status="failed", retry_count=2),
            "f3": _make_folder(self.batch_job_id, "f3", status="failed", retry_count=3),
        }
        _write_batch_state(self.batch_job_id, folders)

        self._retry_once()

        persisted = APP._ai_batch_load_state(self.batch_job_id)
        pf = persisted["folder_states"]
        self.assertEqual(pf["f0"]["status"], "ai_queued")
        self.assertEqual(pf["f0"]["retry_count"], 1)
        self.assertEqual(pf["f1"]["status"], "ai_queued")
        self.assertEqual(pf["f1"]["retry_count"], 2)
        self.assertEqual(pf["f2"]["status"], "ai_queued")
        self.assertEqual(pf["f2"]["retry_count"], 3)
        # f3 was already at the cap: must not be requeued.
        self.assertEqual(pf["f3"]["status"], "failed")
        self.assertEqual(pf["f3"]["retry_count"], 3)
        self.assertTrue(pf["f3"].get("retry_exhausted"))
        self.assertTrue(pf["f3"].get("manual_review_required"))
        self.assertEqual(pf["f3"].get("max_retries"), APP._AI_BATCH_MAX_FOLDER_RETRIES)

    def test_exhausted_folder_remains_visible_in_attention_and_correct_counts(self):
        folders = {
            "f_ok": _make_folder(self.batch_job_id, "f_ok", status="failed", retry_count=0),
            "f_exhausted": _make_folder(self.batch_job_id, "f_exhausted", status="failed", retry_count=3),
        }
        _write_batch_state(self.batch_job_id, folders)

        self._retry_once()

        persisted = APP._ai_batch_load_state(self.batch_job_id)
        # Public counts must reflect exactly one still-retryable folder --
        # the exhausted one must not inflate folders_retryable.
        self.assertEqual(persisted["folders_retryable"], 0)  # f_ok just got requeued to ai_queued
        self.assertEqual(persisted["folders_failed"], 1)  # f_exhausted keeps its "failed" status
        self.assertGreater(persisted["folders_attention"], 0)

    def test_a_later_retry_does_not_silently_requeue_an_exhausted_folder(self):
        folders = {"f3": _make_folder(self.batch_job_id, "f3", status="failed", retry_count=3)}
        _write_batch_state(self.batch_job_id, folders)

        self._retry_once()
        first = APP._ai_batch_load_state(self.batch_job_id)["folder_states"]["f3"]
        self._retry_once()
        second = APP._ai_batch_load_state(self.batch_job_id)["folder_states"]["f3"]

        self.assertEqual(first["status"], "failed")
        self.assertEqual(second["status"], "failed")
        self.assertEqual(second["retry_count"], 3, "retry_count must not keep climbing past the cap")


@unittest.skipIf(APP is None, f"app.py could not be imported for behavioral tests: {_APP_IMPORT_ERROR}")
class AiBatchStateConflictHttpMappingTests(BehavioralTestCase):
    """Wave 26 independent review (section 25 of the review brief): the PR
    claimed AiBatchStateConflictError maps to HTTP 409. It was imported but
    never caught anywhere in app.py -- it fell through to the generic
    @app.errorhandler(Exception), which returns 500. Proves the real,
    now-fixed behavior through an actual HTTP request/response cycle, not
    by inspecting source text."""

    def test_stale_revision_route_commit_returns_http_409_not_500(self):
        state = APP._ai_batch_initial_state(self.batch_job_id, _behavioral_scan_path())
        created = APP._get_ai_batch_store().create_batch_state(state)
        self.assertEqual(created["revision"], 1)

        # Simulate a genuine concurrent writer: something else commits a
        # newer revision for this exact batch AFTER the route below has
        # already loaded its own (now-stale) copy but BEFORE the route's
        # own commit reaches the store. _ai_batch_commit() calls
        # _ai_batch_recalculate_batch_state() before it ever writes --
        # patching it to also perform the "other writer's" commit
        # reproduces the real race window deterministically, without
        # relying on thread timing.
        real_recalculate = APP._ai_batch_recalculate_batch_state

        def _recalculate_then_race(state_arg):
            real_recalculate(state_arg)
            concurrent_state = dict(APP._get_ai_batch_store().get_batch_state(self.batch_job_id))
            concurrent_state["status"] = "running"
            APP._get_ai_batch_store().save_batch_state(concurrent_state, expected_revision=1)

        with patch_app_family(APP, "_ai_batch_recalculate_batch_state", side_effect=_recalculate_then_race):
            with APP.app.test_client() as client:
                resp = client.post("/api/ai-batch-pause", json={"batch_job_id": self.batch_job_id})

        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("code"), "ai_batch_state_conflict")

        # And the DB must reflect the real concurrent writer's commit
        # (revision 2), not a silently-clobbered stale overwrite.
        final = APP._get_ai_batch_store().get_batch_state(self.batch_job_id)
        self.assertEqual(final["revision"], 2)
        self.assertEqual(final["status"], "running")


if __name__ == "__main__":
    unittest.main()
