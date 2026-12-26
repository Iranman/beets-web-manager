"""Job-admission drain for deploys: GET/POST /api/system/admission, refusal of
new job starts and scheduled ticks while draining, running jobs untouched,
TTL expiry, 503 ADMISSION_DRAINING mapping, and SIGTERM shutdown."""
import os
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("BEETS_WEB_AUTH_DISABLED", "1")
import app as app_module  # noqa: E402
import job_engine  # noqa: E402
from backend import app_runtime  # noqa: E402
from backend.app_runtime import jobs as app_jobs  # noqa: E402
from job_engine import AdmissionDrainingError, JobStore  # noqa: E402

_CSRF = {"Origin": "http://localhost", "X-Beets-CSRF": "1"}
_KEYS = {"accepting", "draining_since", "drain_expires_at", "reason", "running", "running_count"}


def _blocking_job(release: threading.Event, seen_cancel: list):
    def fn(log, cancel):
        release.wait(5)
        seen_cancel.append(cancel.is_set())
        return {"ok": True}
    return fn


class StoreAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.store = JobStore()
        self.addCleanup(self.store.close, 5)

    def test_drain_refuses_new_start_and_running_job_keeps_running(self):
        release, seen = threading.Event(), []
        running = self.store.start_python(_blocking_job(release, seen), label="long", metadata={"type": "t"})
        state = self.store.set_admission(False, reason="deploy", ttl_seconds=600)
        self.assertFalse(state["accepting"])
        self.assertEqual(state["running_count"], 1)
        self.assertEqual(state["running"][0]["id"], running.job_id)
        with self.assertRaises(AdmissionDrainingError) as ctx:
            self.store.start_python(lambda log: None, label="new")
        self.assertEqual(ctx.exception.code, "ADMISSION_DRAINING")
        self.assertEqual(len(self.store.all()), 1)  # nothing recorded for the refused start
        release.set()
        running._thread.join(5)
        self.assertEqual(running.status, "success")
        self.assertEqual(seen, [False])  # never cancelled
        self.assertEqual(self.store.admission()["running_count"], 0)

    def test_running_job_may_start_its_child_job_while_draining(self):
        children = []

        def parent(log):
            self.store.set_admission(False, ttl_seconds=600)
            children.append(self.store.start_python(lambda log: None, label="child"))
        job = self.store.start_python(parent, label="parent")
        job._thread.join(5)
        self.assertEqual(job.status, "success")
        self.assertEqual(len(children), 1)

    def test_job_counts_as_running_until_its_done_callbacks_end(self):
        go, in_callback, release = threading.Event(), threading.Event(), threading.Event()
        job = self.store.start_python(lambda log: go.wait(5), label="settles")

        def settle(_job):
            in_callback.set()
            release.wait(5)
        job.add_done_callback(settle)
        go.set()
        self.assertTrue(in_callback.wait(2))
        self.assertEqual(job.status, "success")
        self.assertEqual(self.store.admission()["running_count"], 1)
        release.set()
        job._thread.join(5)
        self.assertEqual(self.store.admission()["running_count"], 0)

    def test_resume_and_ttl_expiry(self):
        self.store.set_admission(False, ttl_seconds=600)
        self.assertFalse(self.store.admission()["accepting"])
        self.store.set_admission(True)
        self.assertTrue(self.store.admission()["accepting"])
        self.store.set_admission(False, ttl_seconds=600)
        self.store._drain["deadline"] = time.monotonic() - 1  # the TTL passed
        state = self.store.admission()
        self.assertTrue(state["accepting"])
        self.assertIsNone(state["draining_since"])
        self.assertIsNone(state["drain_expires_at"])
        self.store.start_python(lambda log: None)._thread.join(5)  # admitted again

    def test_redrain_extends_and_keeps_start(self):
        first = self.store.set_admission(False, reason="a", ttl_seconds=60)
        second = self.store.set_admission(False, reason="b", ttl_seconds=3600)
        self.assertEqual(first["draining_since"], second["draining_since"])
        self.assertGreater(second["drain_expires_at"], first["drain_expires_at"])
        self.assertEqual(second["reason"], "b")

    def test_check_admission_and_activities(self):
        self.store.check_admission()
        aid = self.store.begin_activity("request", "POST /x")
        self.assertEqual(self.store.admission()["running"][0]["type"], "request")
        self.store.set_admission(False, ttl_seconds=60)
        with self.assertRaises(AdmissionDrainingError):
            self.store.check_admission()
        with self.assertRaises(AdmissionDrainingError):
            self.store.begin_activity("schedule", "tick", admit=True)
        self.assertEqual(self.store.admission()["running_count"], 1)  # in-flight work still counted
        self.store.end_activity(aid)
        self.assertEqual(self.store.admission()["running_count"], 0)

    def test_scheduler_ticks_skipped_while_draining(self):
        ticks, ticked = [], threading.Event()

        def tick():
            ticks.append(1)
            ticked.set()
        self.store.set_admission(False, ttl_seconds=600)
        self.store.every("t", 0.02, tick)
        time.sleep(0.2)
        self.assertEqual(ticks, [])
        self.store.set_admission(True)
        self.assertTrue(ticked.wait(2))

    def test_scheduler_tick_in_progress_counts_as_running(self):
        inside, release = threading.Event(), threading.Event()

        def tick():
            inside.set()
            release.wait(5)
        self.store.every("slow", 60, tick)
        self.assertTrue(inside.wait(2))
        state = self.store.set_admission(False, ttl_seconds=60)
        self.assertEqual([(r["type"], r["label"]) for r in state["running"]], [("schedule", "slow")])
        release.set()
        deadline = time.monotonic() + 2
        while self.store.admission()["running_count"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.store.admission()["running_count"], 0)

    def test_shutdown_drains_and_cancels_nothing(self):
        release, seen = threading.Event(), []
        job = self.store.start_python(_blocking_job(release, seen))
        threading.Timer(0.1, release.set).start()
        self.assertTrue(self.store.shutdown(timeout=5))
        self.assertEqual(job.status, "success")
        self.assertEqual(seen, [False])
        self.assertFalse(self.store.admission()["accepting"])
        with self.assertRaises(AdmissionDrainingError):
            self.store.start_python(lambda log: None)


class SigtermTests(unittest.TestCase):
    def test_handler_shuts_the_store_down_then_exits(self):
        with mock.patch.object(app_jobs, "shutdown", return_value=True) as shutdown:
            with self.assertRaises(SystemExit) as ctx:
                app_runtime.handle_sigterm(15, None)
        shutdown.assert_called_once()
        self.assertEqual(ctx.exception.code, 0)


class AdmissionRouteTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(app_jobs.set_admission, True)
        self.client = app_module.app.test_client()

    def post(self, body):
        return self.client.post("/api/system/admission", json=body, headers=_CSRF)

    def test_get_shape(self):
        res = self.client.get("/api/system/admission")
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(set(body), _KEYS)
        self.assertTrue(body["accepting"])
        self.assertEqual(body["running_count"], len(body["running"]))

    def test_drain_then_job_start_route_answers_503_then_resume(self):
        res = self.post({"accepting": False, "reason": "deploy v1", "ttl_seconds": 120})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(set(body), _KEYS)
        self.assertFalse(body["accepting"])
        self.assertEqual(body["reason"], "deploy v1")
        self.assertTrue(body["draining_since"] and body["drain_expires_at"])
        before = len(app_jobs.all())
        started = self.client.post("/api/albums/1/mbsubmit", headers=_CSRF)
        self.assertEqual(started.status_code, 503)
        self.assertEqual(started.get_json(), {"ok": False, "code": "ADMISSION_DRAINING",
                                              "error": "Web Manager is updating; try again in a minute"})
        self.assertEqual(len(app_jobs.all()), before)
        self.assertTrue(self.post({"accepting": True}).get_json()["accepting"])

    def test_wrapped_refusal_still_maps_to_503(self):
        try:
            try:
                raise AdmissionDrainingError()
            except AdmissionDrainingError as inner:
                raise RuntimeError("The rollback job could not be started.") from inner
        except RuntimeError as outer:
            with app_module.app.test_request_context():
                res, status = app_module._handle_unexpected_error(outer)
        self.assertEqual(status, 503)
        self.assertEqual(res.get_json()["code"], "ADMISSION_DRAINING")

    def test_suppressed_context_is_not_followed(self):
        try:
            try:
                raise AdmissionDrainingError()
            except AdmissionDrainingError:
                raise RuntimeError("unrelated failure") from None
        except RuntimeError as outer:
            with app_module.app.test_request_context():
                res, status = app_module._handle_unexpected_error(outer)
        self.assertEqual(status, 500)

    def test_wrapped_refusal_logs_the_original_error_at_debug(self):
        try:
            try:
                raise AdmissionDrainingError()
            except AdmissionDrainingError:
                raise RuntimeError("The apply job could not be started.")  # implicit context
        except RuntimeError as outer:
            with app_module.app.test_request_context(), self.assertLogs("app", level="DEBUG") as logs:
                _res, status = app_module._handle_unexpected_error(outer)
        self.assertEqual(status, 503)
        self.assertTrue(any("could not be started" in line and "DEBUG" in line for line in logs.output))

    def test_public_endpoints_are_not_tracked_as_running(self):
        with mock.patch.object(app_jobs, "begin_activity", wraps=app_jobs.begin_activity) as begin:
            self.client.post("/api/login", json={"username": "x", "password": "y"}, headers=_CSRF)
            self.client.post("/api/logout", headers=_CSRF)
            self.assertEqual(begin.call_count, 0)
            app_jobs.set_admission(False, ttl_seconds=60)
            self.client.post("/api/albums/1/mbsubmit", headers=_CSRF)  # an authenticated write is tracked
        self.assertEqual([c.args for c in begin.call_args_list], [("request", "POST /api/albums/1/mbsubmit")])
        self.assertEqual(app_jobs.admission()["running_count"], 0)  # and untracked when it ends

    def test_bad_bodies_are_400_and_change_nothing(self):
        for body in (None, [], {}, {"accepting": "false"}, {"accepting": 0},
                     {"accepting": False}, {"accepting": False, "ttl_seconds": 59},
                     {"accepting": False, "ttl_seconds": 3601}, {"accepting": False, "ttl_seconds": "60"},
                     {"accepting": False, "ttl_seconds": True}, {"accepting": False, "ttl_seconds": 60.5},
                     {"accepting": False, "ttl_seconds": 60, "reason": 5}):
            with self.subTest(body=body):
                res = self.post(body)
                self.assertEqual(res.status_code, 400)
                self.assertEqual(res.get_json()["code"], "invalid_admission_request")
        self.assertTrue(app_jobs.admission()["accepting"])

    def test_reason_is_trimmed_and_bounded(self):
        body = self.post({"accepting": False, "ttl_seconds": 60, "reason": "  a\n" + "x" * 500}).get_json()
        self.assertEqual(len(body["reason"]), 200)
        self.assertTrue(body["reason"].startswith("a x"))

    def test_post_requires_auth(self):
        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "0"}), \
                mock.patch.object(app_module, "_first_run_setup_required", return_value=False), \
                mock.patch.object(app_module, "_security_auth_configured", return_value=True), \
                mock.patch.object(app_module, "_request_authorized", return_value=False):
            res = self.post({"accepting": False, "ttl_seconds": 60})
            get = self.client.get("/api/system/admission")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(get.status_code, 401)
        self.assertTrue(app_jobs.admission()["accepting"])


if __name__ == "__main__":
    unittest.main()


class DrainRaceTransactionTests(unittest.TestCase):
    """A drain that begins after check_admission() but before start_python:
    the transaction goes back to its pre-start state instead of Failed."""

    def setUp(self):
        import tempfile
        import backend.transaction_service as ts
        from backend.transaction_engine import TransactionStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ts = ts
        self.jobs = JobStore()
        self.addCleanup(self.jobs.close, 5)
        self.tx = TransactionStore(os.path.join(tmp.name, "tx"))
        for p in (mock.patch.object(ts, "jobs", self.jobs), mock.patch.object(ts, "transactions", self.tx)):
            p.start()
            self.addCleanup(p.stop)
        ts._install_transaction_job_hooks()

    def test_hooked_start_refused_after_check_cancels_its_transaction(self):
        self.jobs.set_admission(False, ttl_seconds=60)
        with mock.patch.object(self.jobs, "check_admission"):  # the drain lands after the check
            with self.assertRaises(AdmissionDrainingError):
                self.jobs.start_python(lambda log: None, label="cleanup",
                                       metadata={"transaction": {"operation_type": "Library Cleanup"}})
        rows, total = self.tx.list()
        self.assertEqual(total, 1)
        tx = self.tx.get(rows[0]["id"])
        self.assertEqual(tx["status"], "Cancelled")
        self.assertIn("Web Manager is updating", " ".join(tx.get("logs") or []))
        self.assertEqual(self.jobs.all(), [])

    def test_metadata_apply_refused_after_claim_returns_to_approved(self):
        tx = self.tx.create(operation_type="Metadata Update", status="Approved",
                            metadata={"item_id": 7, "changed_fields": ["title"]})
        with mock.patch.object(self.ts, "_metadata_transaction_pending_fields", return_value={"title": "New"}), \
                mock.patch.object(self.jobs, "start_python", side_effect=AdmissionDrainingError()):
            with self.assertRaises(AdmissionDrainingError):
                self.ts._start_metadata_apply_transaction(tx["id"])
        after = self.tx.get(tx["id"])
        self.assertEqual(after["status"], "Approved")
        self.assertIn("Web Manager is updating", " ".join(after.get("logs") or []))

    def test_metadata_apply_round_trip_applies_exactly_once(self):
        """Approved -> Running -> Approved on a drain cannot be used to apply
        twice: the next apply claims once, and a replay is refused."""
        tx = self.tx.create(operation_type="Metadata Update", status="Approved",
                            metadata={"item_id": 7, "changed_fields": ["title"]})
        fake_job = mock.Mock(job_id="job-1")
        with mock.patch.object(self.ts, "_metadata_transaction_pending_fields", return_value={"title": "New"}):
            with mock.patch.object(self.jobs, "start_python", side_effect=AdmissionDrainingError()):
                with self.assertRaises(AdmissionDrainingError):
                    self.ts._start_metadata_apply_transaction(tx["id"])
            with mock.patch.object(self.jobs, "start_python", return_value=fake_job) as start:
                self.assertIs(self.ts._start_metadata_apply_transaction(tx["id"]), fake_job)
                self.assertEqual(self.tx.get(tx["id"])["status"], "Running")
                with self.assertRaises(ValueError):
                    self.ts._start_metadata_apply_transaction(tx["id"])  # replay while Running
                self.assertEqual(start.call_count, 1)

    def test_hooked_cancelled_transaction_is_not_rollback_eligible(self):
        from backend.transaction_engine import ROLLBACK_UNAPPLIED_STATUSES
        self.jobs.set_admission(False, ttl_seconds=60)
        with mock.patch.object(self.jobs, "check_admission"):
            with self.assertRaises(AdmissionDrainingError):
                self.jobs.start_python(lambda log: None, label="cleanup",
                                       metadata={"transaction": {"operation_type": "Library Cleanup"}})
        rows, _total = self.tx.list()
        self.assertIn(self.tx.get(rows[0]["id"])["status"], ROLLBACK_UNAPPLIED_STATUSES)
