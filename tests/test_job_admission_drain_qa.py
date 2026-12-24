"""QA (PR #925): independent checks of the job-admission drain.

- stress: concurrent starts racing a drain; every start is either refused or
  listed in admission()["running"] (none slips through unlisted);
- the child-job exemption never leaks to a non-job thread;
- refused starts leave no orphaned state (playlist download pipeline);
- a new store (restart) is accepting; the TTL expires."""
import os
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("BEETS_WEB_AUTH_DISABLED", "1")
import app as app_module  # noqa: E402,F401
import job_engine  # noqa: E402
from backend import playlist_service  # noqa: E402
from backend.app_runtime import jobs as app_jobs  # noqa: E402
from job_engine import AdmissionDrainingError, JobStore  # noqa: E402


class DrainStressTests(unittest.TestCase):
    def _stress(self, store, starters=16, per_thread=40):
        release = threading.Event()
        admitted, refused, other = [], [], []
        lock = threading.Lock()
        go = threading.Barrier(starters + 1)

        def starter():
            go.wait()
            for _ in range(per_thread):
                try:
                    job = store.start_python(lambda log: release.wait(10), label="s")
                    with lock:
                        admitted.append(job.job_id)
                except AdmissionDrainingError:
                    with lock:
                        refused.append(1)
                except Exception as exc:  # pragma: no cover - reported below
                    with lock:
                        other.append(repr(exc))

        threads = [threading.Thread(target=starter) for _ in range(starters)]
        for t in threads:
            t.start()
        go.wait()
        time.sleep(0.002)
        snapshot = store.set_admission(False, reason="deploy", ttl_seconds=600)
        for t in threads:
            t.join(30)
        after = store.admission()
        release.set()
        self.assertEqual(other, [])
        self.assertEqual(len(admitted) + len(refused), starters * per_thread)
        listed_at_drain = {r["id"] for r in snapshot["running"]}
        listed_after = {r["id"] for r in after["running"]}
        # Nothing admitted after the drain: everything admitted is in the
        # snapshot the drain call returned, and nothing new appeared later.
        self.assertEqual(set(admitted), listed_at_drain)
        self.assertEqual(listed_after, listed_at_drain)
        return admitted, refused

    def test_concurrent_starts_vs_drain_plain_store(self):
        for _ in range(5):
            store2 = JobStore()
            self.addCleanup(store2.close, 10)
            self._stress(store2)

    def test_scheduled_ticks_vs_drain(self):
        store = JobStore()
        self.addCleanup(store.close, 10)
        release = threading.Event()
        started = []

        def tick():
            job = store.start_python(lambda log: release.wait(10), label="tick")
            started.append(job.job_id)
            return None  # never blocks later ticks
        store.every("hot", 0.0, tick)
        time.sleep(0.05)
        snap = store.set_admission(False, ttl_seconds=600)
        time.sleep(0.1)
        # A tick admitted just before the drain may append to ``started``
        # after it, so compare the store's own registry, not the list.
        registered = {j.job_id for j in store.all()}
        listed = {r["id"] for r in snap["running"] if r["type"] != "schedule"}
        self.assertEqual(registered, listed, "a tick started a job after the drain")
        self.assertEqual(set(started), listed)
        release.set()


class ChildExemptionTests(unittest.TestCase):
    def test_thread_local_cleared_after_job_and_not_inherited(self):
        store = JobStore()
        self.addCleanup(store.close, 5)
        seen = {}

        def parent(log):
            # a helper thread spawned by a job is NOT "inside a job"
            def helper():
                seen["helper"] = getattr(job_engine._job_thread, "job", None)
            t = threading.Thread(target=helper)
            t.start()
            t.join()
            seen["self"] = getattr(job_engine._job_thread, "job", None) is not None
        job = store.start_python(parent)
        job._thread.join(5)
        self.assertTrue(seen["self"])
        self.assertIsNone(seen["helper"])
        self.assertIsNone(getattr(job_engine._job_thread, "job", None))  # this (test) thread
        store.set_admission(False, ttl_seconds=60)
        with self.assertRaises(AdmissionDrainingError):
            store.start_python(lambda log: None)
        # a done callback that runs at once on the caller's thread is not a job thread
        errs = []

        def cb(_j):
            try:
                store.start_python(lambda log: None)
            except AdmissionDrainingError as exc:
                errs.append(exc)
        job.add_done_callback(cb)
        self.assertEqual(len(errs), 1)


class RestartAndTtlTests(unittest.TestCase):
    def test_new_store_accepts_and_ttl_expires_by_clock(self):
        store = JobStore()
        self.addCleanup(store.close, 5)
        store.set_admission(False, ttl_seconds=60)
        self.assertTrue(JobStore().admission()["accepting"])  # restart: in memory only
        real = time.monotonic
        with mock.patch.object(job_engine.time, "monotonic", lambda: real() + 61):
            self.assertTrue(store.admission()["accepting"])
            store.start_python(lambda log: None)._thread.join(5)


class OrphanStateTests(unittest.TestCase):
    def tearDown(self):
        app_jobs.set_admission(True)

    def test_refused_playlist_download_leaves_no_running_state(self):
        self._refused_playlist_download()

    def test_drain_racing_past_the_precheck_still_leaves_no_running_state(self):
        with mock.patch.object(app_jobs, "check_admission"):  # drain lands after the pre-check
            self._refused_playlist_download()

    def _refused_playlist_download(self):
        payload = {"name": "QA Drain Playlist", "tracks": [{"artist": "A", "title": "T"}],
                   "download_only": True}
        app_jobs.set_admission(False, ttl_seconds=60)
        before = dict(playlist_service._pl_dl_jobs)
        with mock.patch.object(playlist_service, "_playlist_save_job_state"), \
                mock.patch.object(playlist_service, "_playlist_resolve_stable_id", return_value="qa-drain-pl"), \
                mock.patch.object(playlist_service, "_playlist_valid_internal_id", return_value=True), \
                mock.patch.object(playlist_service, "_playlist_key", return_value="qa-drain-pl"), \
                mock.patch.object(playlist_service, "_playlist_running_pipeline_job_id", return_value=""), \
                mock.patch.object(playlist_service, "_playlist_load_job_state", return_value=None, create=True):
            try:
                playlist_service.start_playlist_download(payload)
            except AdmissionDrainingError:
                pass
        leaked = {k: v for k, v in playlist_service._pl_dl_jobs.items()
                  if k not in before and str(v.get("status")) == "running"}
        for k in leaked:
            playlist_service._pl_dl_jobs.pop(k, None)
        self.assertEqual(leaked, {}, "a refused start left a phantom running playlist download")


if __name__ == "__main__":
    unittest.main()
