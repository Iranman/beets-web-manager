"""Train v0.25.0 integration QA B1/NB1: a cancel reaches the artist-folder
consolidation preview at the next artist or album folder, before any Preview
transaction is saved or superseded and before the review list is written; a
Clean All cancelled there leaves Artist Folder Merge to run again; and a Clean
All preview never runs while a consolidation preview/apply job is running.
"""

import os
import threading
import unittest
from unittest import mock

from backend import artist_consolidation as ac
from tests.test_artist_consolidation import CHAINZ, Library_, rg, write_flac


class _Cancel(Library_):
    def setUp(self):
        super().setUp()
        self.cancel = threading.Event()
        self.reads = []
        real = ac._album_identity

        def counted(folder, files, tracked, **kw):
            self.reads.append(folder)
            if len(self.reads) == self.cancel_at:
                self.cancel.set()  # the operator clicks Cancel while this album is read
            return real(folder, files, tracked, **kw)

        self.cancel_at = 2
        p = mock.patch.object(ac, "_album_identity", side_effect=counted)
        p.start()
        self.addCleanup(p.stop)

    def state(self):
        rows, _total = self.store.list(limit=1000)
        review = os.path.join(self.td, "review.json")
        data = open(review, encoding="utf-8").read() if os.path.exists(review) else None
        return sorted((r["id"], r["status"]) for r in rows), data


class PreviewCancelTests(_Cancel):
    def test_preview_stops_within_one_album_folder_and_saves_nothing(self):
        self.cancel_at = 10_000
        self.preview()  # an earlier run's Preview batches and review list
        before = self.state()
        self.assertTrue(before[0] and before[1])
        total = len(self.reads)
        self.assertGreater(total, 3)
        self.reads.clear()
        self.cancel_at = 2
        with self.assertRaisesRegex(RuntimeError, "^cancelled$"):
            self.preview(cancel_event=self.cancel)
        self.assertEqual(len(self.reads), 2)  # was every album folder: no check inside the scan
        self.assertEqual(self.state(), before)  # nothing saved, superseded or rewritten

    def test_cancel_already_set_reads_no_album(self):
        self.cancel.set()
        with self.assertRaisesRegex(RuntimeError, "^cancelled$"):
            self.preview(cancel_event=self.cancel)
        self.assertEqual(self.reads, [])
        self.assertEqual(self.state(), ([], None))


class PlanLoopCancelTests(Library_):
    """Delta QA #1017: the move-planning loop (hashes, AcoustID proofs) and a
    large album's tag reads stop at the next file after a cancel."""

    def _preview(self, cancel, proof):
        return ac.preview(self.music, adapter=self.adapter, store=self.store,
                          lidarr_snapshot=self.fake_lidarr_snapshot,
                          lidarr_root=lambda: ("/data/media/music", "LIDARR_MUSIC_ROOT"),
                          proof=proof, cancel_event=cancel)

    def test_cancel_during_move_planning_stops_hashes_and_proofs(self):
        cancel = threading.Event()
        for n in range(50, 56):  # more albums to plan after the cancel
            d = self.p(f"2 Chainz x Extra ({CHAINZ})", f"Album {n} (2020) {{{rg(n)}}}")
            fs = [os.path.join(d, f"0{t} T.flac") for t in (1, 2, 3)]
            for t, f in enumerate(fs, 1):
                write_flac(f, track=t, rgid=rg(n), samples=40000 + n + t)
            self.add_tracked(fs)
        calls = {"after_cancel": 0, "sha_after": 0, "proof_after": 0}
        real_new, real_col, real_sha = ac._plan_new, ac._plan_collision, ac._sha256

        def wrap(real):
            def f(*a, **k):
                if cancel.is_set():
                    calls["after_cancel"] += 1
                if CHAINZ in a[0]:  # cancel while the first 2 Chainz album move is planned
                    cancel.set()
                return real(*a, **k)
            return f

        def sha(path):
            if cancel.is_set():
                calls["sha_after"] += 1
            return real_sha(path)

        def proof(drop, keep, rid=""):
            if cancel.is_set():
                calls["proof_after"] += 1
            return {"proven": False, "kind": "acoustid", "reason": "test"}

        with mock.patch.object(ac, "_plan_new", side_effect=wrap(real_new)), \
                mock.patch.object(ac, "_plan_collision", side_effect=wrap(real_col)), \
                mock.patch.object(ac, "_sha256", side_effect=sha), \
                self.assertRaisesRegex(RuntimeError, "^cancelled$"):
            self._preview(cancel, proof)
        self.assertEqual(calls["after_cancel"], 0)   # was 9 more album plans
        self.assertEqual(calls["proof_after"], 0)    # was 1 AcoustID proof
        self.assertLessEqual(calls["sha_after"], 1)  # was 24 full-file hashes
        self.assertEqual(self.store.list(limit=100)[1], 0)

    def test_large_album_stops_within_one_file(self):
        cancel = threading.Event()
        d = self.p(f"2 Chainz x Big ({CHAINZ})", f"Big (2021) {{{rg(60)}}}")
        for t in range(1, 21):  # untracked: every file's tags are read
            write_flac(os.path.join(d, f"{t:02d} T.flac"), track=t, rgid=rg(60))
        reads = []
        real = ac._read_tags

        def read(path):
            if os.path.dirname(path) == d:
                reads.append(path)
                cancel.set()
            return real(path)

        with mock.patch.object(ac, "_read_tags", side_effect=read), \
                self.assertRaisesRegex(RuntimeError, "^cancelled$"):
            self._preview(cancel, lambda *a: {"proven": False})
        self.assertEqual(len(reads), 1)


class _CleanAll(_Cancel):
    def setUp(self):
        super().setUp()
        with mock.patch.dict(os.environ, {"WEB_MANAGER_DATA_DIR": self.td}):
            import routes_maintenance as rm
        self.rm = rm
        self.saved = {}
        real = ac.preview
        fixture = dict(adapter=self.adapter, store=self.store, lidarr_snapshot=self.fake_lidarr_snapshot,
                       lidarr_root=lambda: ("/data/media/music", "LIDARR_MUSIC_ROOT"),
                       proof=lambda drop, keep, rid: {"proven": False, "kind": "acoustid", "reason": "test"})
        for p in (mock.patch.object(rm, "_maintenance_save_last_report",
                                    side_effect=lambda patch, _log=None: self.saved.update(patch)),
                  mock.patch.object(rm, "MUSIC_ROOT", self.music),
                  mock.patch.object(ac, "preview", side_effect=lambda root, **kw: real(root, **{**fixture, **kw}))):
            p.start()
            self.addCleanup(p.stop)

    def run_context(self, snapshot, resume):
        return self.rm._clean_all_run_context([], self.cancel, None, snapshot, resume)


class CleanAllCancelTests(_CleanAll):
    def test_cancel_during_artist_folder_merge_leaves_it_to_run_again(self):
        done = ("library_health", "missing_files", "root_folder_repair", "artist_alias")
        tasks = self.rm._maintenance_initial_task_state()
        for t in tasks:
            if t["id"] in done:
                t["status"] = "complete"
        self.saved.update({t: {"ok": True} for t in done})  # their saved results
        run = self.run_context({"tasks": tasks}, False)
        try:
            self.rm._clean_all_artist_folder_merge(run, "")
            self.fail("the cancel did not reach the consolidation preview")
        except RuntimeError as exc:
            result = self.rm._clean_all_handle_failure(run, exc)  # earlier tasks finished: partial
        self.assertEqual((result["ok"], result["status"]), (False, "cancelled"))
        self.assertEqual(len(self.reads), 2)
        self.assertEqual(self.state(), ([], None))  # no Preview transaction, no review list
        last = self.saved["last_run"]
        self.assertEqual(last["status"], "cancelled")
        merge = next(t for t in last["tasks"] if t["id"] == "artist_folder_merge")
        self.assertNotIn(merge["status"], {"complete", "skipped"})
        self.assertEqual(last["next_task"], "artist_folder_merge")
        self.assertNotIn("artist_folder_merge", self.saved)  # no preview report was recorded

        snapshot = self.rm._maintenance_resume_from_report(self.saved)
        self.assertEqual((snapshot.get("resumable"), snapshot.get("previous_status")), (True, "cancelled"), snapshot)
        self.assertFalse(self.run_context(snapshot, True).skip_completed_task("artist_folder_merge"))

        import app as app_module
        from job_engine import JobStore
        jobs = JobStore()
        self.addCleanup(jobs.close)
        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}), \
                mock.patch.object(self.rm, "jobs", jobs), \
                mock.patch.object(self.rm, "_maintenance_running_job", return_value=None), \
                mock.patch.object(self.rm, "_maintenance_load_last_report", return_value=dict(self.saved)):
            resp = app_module.app.test_client().post("/api/jobs/maintenance-runner", json={})
        self.assertEqual((resp.status_code, resp.get_json()["code"]), (409, "cancelled_checkpoint"))
        self.assertEqual(resp.get_json()["resume"]["next_task"], "artist_folder_merge")
        self.assertEqual(jobs.all(), [])


class CleanAllGuardTests(_CleanAll):
    def test_clean_all_preview_waits_for_a_running_consolidation_job(self):
        for job_type in ("artist-consolidation-preview", "artist-consolidation-apply"):
            with self.subTest(job_type=job_type):
                run = self.run_context({}, False)
                with mock.patch.object(self.rm, "_running_job_of_type",
                                       side_effect=lambda types, t=job_type: object() if t in types else None), \
                        mock.patch.object(self.rm, "_maintenance_artist_folder_merge_step") as step:
                    self.rm._clean_all_artist_folder_merge(run, "")
                step.assert_not_called()
                task = run.tasks[run.task_index["artist_folder_merge"]]
                self.assertEqual((task["status"], task["detail"]), ("skipped", "Artist folder merge already running"))


class LibraryPreviewJobTypeTests(unittest.TestCase):
    def test_library_preview_job_is_typed_for_the_guards(self):
        import inspect
        import routes_library
        src = inspect.getsource(routes_library._start_artist_consolidation_preview)
        self.assertIn('"type": "artist-consolidation-preview"', src)


if __name__ == "__main__":
    unittest.main()
