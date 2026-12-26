"""WB-01 T1.1: one authoritative, structured state per Find Music batch.

Regression for the Workbench symptom where "Batch running", a previous
batch's "3/24 downloaded, 21 need attention", an unrelated import's step
counter and a list refresh were all shown as if they described one job.
Library, Lidarr, MusicBrainz and slskd are faked; nothing touches Beets.
"""
import contextlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import tests.test_acquisition_queue_cache as base
from tests.test_acquisition_queue_cache import _CacheCase, _wanted

batch_model = None


def setUpModule():
    global batch_model
    base.setUpModule()
    import backend.acquisition_batch as batch_model


def _acq():
    return base.acq


def _routes():
    return base.routes


# ── fixtures: two albums by 112, each with the tracklist of its selected edition ──

def _tracklist(titles):
    return [{"disc": 1, "track": n, "title": t, "mb_trackid": f"rec-{n:02d}"} for n, t in enumerate(titles, 1)]


FOREVER = _tracklist(["Intro", "Forever", "Dance With Me", "Hot & Wet", "Peaches & Cream",
                      "Missing You", "Only You", "Love Me", "It's Over Now"])  # 9 tracks
PART_III = _tracklist([f"Part III Track {n}" for n in range(1, 25)])  # 24 tracks


def _completeness(tracklist, have):
    """What _album_mb_completeness reports when ``have`` tracks are in the library."""
    missing = [t for t in tracklist if t["track"] not in have]
    return {"ok": True, "expected_count": len(tracklist), "in_library": len(tracklist) - len(missing),
            "missing_count": len(missing), "missing": missing}


def _entry(key, album, local_tracks, expected, album_id=0):
    return {"key": key, "artist": "112", "album": album, "year": "1998", "mbid": f"mbid-{key}",
            "local_track_count": local_tracks, "expected_track_count": expected,
            "payload": {"artist": "112", "album": album, "mb_albumid": f"mbid-{key}",
                        "existing_album_id": album_id, "method": "slskd", "auto_import": True}}


def _patch_job_stores(case, store):
    """Every module that holds the job store reference sees the test store."""
    import backend.job_service as job_service
    import routes_jobs
    for target in (_routes(), _acq(), job_service, routes_jobs):
        patcher = mock.patch.object(target, "jobs", store)
        patcher.start()
        case.addCleanup(patcher.stop)


class ModelTests(unittest.TestCase):
    def test_outcomes_always_reconcile_with_the_total(self):
        batch = batch_model.new_batch([_entry(str(i), "A", 0, 10) for i in range(5)], method="slskd")
        items = batch["items"]
        batch_model.finish(items[0], "imported")
        batch_model.finish(items[1], "failed")
        batch_model.set_stage(items[2], "transferring")
        albums = batch_model.summarize(batch)["albums"]
        self.assertEqual((albums["imported"], albums["failed"], albums["running"], albums["pending"],
                          albums["total"]), (1, 1, 1, 2, 5))
        self.assertTrue(batch_model.reconciles(batch))

    def test_out_of_order_child_updates_are_ignored(self):
        item = batch_model.new_item(1, _entry("k", "A", 0, 16))
        newer = {"acquisition": {"stage": "transferring", "seq": 3, "at": 100.0,
                                 "transfer": {"files_total": 16, "files_done": 8}}}
        older = {"acquisition": {"stage": "queued_at_peer", "seq": 2, "at": 90.0,
                                 "transfer": {"files_total": 16, "files_done": 0}}}
        self.assertTrue(batch_model.apply_child_state(item, newer))
        self.assertFalse(batch_model.apply_child_state(item, older))
        self.assertEqual((item["stage"], item["transfer"]["files_done"]), ("transferring", 8))
        # Nothing moves a finished row back.
        batch_model.finish(item, "imported", stage="verified_in_library")
        self.assertFalse(batch_model.apply_child_state(item, {"acquisition": {"stage": "searching", "seq": 9}}))
        self.assertEqual(item["stage"], "verified_in_library")

    def test_bytes_speed_and_eta_only_when_the_provider_vouches_for_them(self):
        item = batch_model.new_item(1, _entry("k", "A", 0, 16))
        batch_model.apply_child_state(item, {"acquisition": {"stage": "transferring", "seq": 1, "transfer": {
            "files_total": 16, "files_done": 8, "bytes_done": 10, "speed_bps": 5, "eta_seconds": 3}}})
        self.assertEqual((item["transfer"]["bytes_done"], item["transfer"]["speed_bps"],
                          item["transfer"]["eta_seconds"], item["transfer"]["reliable"]), (None, None, None, False))
        batch_model.apply_child_state(item, {"acquisition": {"stage": "transferring", "seq": 2, "transfer": {
            "files_total": 16, "files_done": 9, "bytes_done": 10, "speed_bps": 5, "eta_seconds": 3,
            "reliable": True}}})
        self.assertEqual((item["transfer"]["bytes_done"], item["transfer"]["eta_seconds"]), (10, 3))

    def test_empty_or_missing_child_state_changes_nothing(self):
        item = batch_model.new_item(1, _entry("k", "A", 0, 16))
        for state in (None, {}, {"acquisition": None}, {"acquisition": "x"}, {"scanned_count": 8}):
            self.assertFalse(batch_model.apply_child_state(item, state), state)
        self.assertEqual(item["stage"], "pending")

    def test_a_stopped_job_never_shows_rows_as_running(self):
        batch = batch_model.new_batch([_entry("a", "A", 0, 9), _entry("b", "B", 0, 9)], method="slskd")
        batch_model.set_stage(batch["items"][0], "transferring")
        view = batch_model.present(batch, job_id="j1", job_status="recovery_required")
        self.assertEqual(view["status"], "interrupted")
        self.assertEqual([i["outcome"] for i in view["items"]], ["interrupted", "interrupted"])
        self.assertEqual(view["summary"]["albums"]["interrupted"], 2)
        self.assertNotIn("payload", view["items"][0])


class _RunnerCase(_CacheCase):
    def _run(self, entries, waits, completeness=None, cancel=None, mode="start", album_rows=None, review=None):
        """Run the batch body with child jobs faked: ``waits`` yields each
        child's result (or exception); ``completeness`` maps album_id to the
        library read-back."""
        states = []
        waits = iter(waits)
        children = iter(f"{n:032x}" for n in range(1, 100))

        def wait(child_id, log, cancel_event, prefix="", progress=None, **kw):
            out = next(waits)
            if callable(out):  # the library changes while this child runs
                out = out()
            if isinstance(out, Exception):
                raise out
            return out

        def complete(album_id, mbid="", log=None):
            value = (completeness or {})[album_id]
            if isinstance(value, Exception):
                raise value
            return value
        with mock.patch.object(_acq(), "_acq_start_download_job", side_effect=lambda payload: next(children)), \
                mock.patch.object(_acq(), "_wait_for_child_job", side_effect=wait), \
                mock.patch.object(_acq(), "_album_mb_completeness", side_effect=complete), \
                mock.patch.object(_acq().beets_adapter, "get_album_strict",
                                  side_effect=lambda aid: (album_rows or {}).get(aid)), \
                mock.patch.object(_acq(), "_acq_pending_review_for", return_value=review), \
                mock.patch.object(_acq(), "_invalidate_lib_cache"), \
                mock.patch.object(_acq(), "_save_acq_download_all_last"), \
                mock.patch.object(_acq().job_contract, "enter"):
            try:
                result = _acq().run_download_batch(
                    entries, method="slskd", skipped=0, label="t", job_metadata={}, job_ref={"job_id": "b" * 32},
                    log=[], cancel_event=cancel or threading.Event(), update_state=lambda **kw: states.append(kw),
                    mode=mode, retry_of="" if mode == "start" else "f" * 32)
            except RuntimeError as exc:
                result = exc
        return result, states


class ImportedMeansVerifiedTests(_RunnerCase):
    def test_112_forever_and_part_iii_are_counted_by_what_the_library_holds(self):
        # Forever: 7/9 local, the import adds the last two -> imported.
        # Part III: 2/24 local, the import adds 8 -> partial, 14 still missing.
        entries = [_entry("forever", "Forever", 7, 9, album_id=11), _entry("part3", "Part III", 2, 24, album_id=12)]
        ok = lambda aid: {"imported": True, "import_result": {"album_ids": [aid], "mb_albumid": ""}}
        result, _ = self._run(entries, [ok(11), ok(12)], completeness={
            11: _completeness(FOREVER, set(range(1, 10))),
            12: _completeness(PART_III, set(range(1, 11)))})
        batch = result["batch"]
        forever, part3 = batch["items"]
        self.assertEqual((forever["outcome"], forever["stage"]), ("imported", "verified_in_library"))
        self.assertEqual((forever["tracks"]["local_before"], forever["tracks"]["local_after"],
                          forever["tracks"]["missing"]), (7, 9, []))
        self.assertEqual(part3["outcome"], "partial")
        self.assertEqual((part3["tracks"]["expected"], part3["tracks"]["local_after"]), (24, 10))
        # Missing tracks are named from the selected edition's tracklist, never guessed.
        self.assertEqual([t["title"] for t in part3["tracks"]["missing"]],
                         [t["title"] for t in PART_III[10:]])
        tracks = batch["summary"]["tracks"]
        self.assertEqual((tracks["expected"], tracks["local_before"], tracks["local_after"], tracks["added"],
                          tracks["missing"]), (33, 9, 19, 10, 14))
        self.assertTrue(batch_model.reconciles(batch))

    def test_an_import_whose_tracks_cannot_be_read_back_is_not_imported(self):
        """#889 review round 5: the album row exists but its tracklist read
        failed. It may be partial, so it is not imported and stays retryable."""
        result, _ = self._run([_entry("x", "X", 0, 9)], [{"imported": True, "import_result": {"album_ids": [11]}}],
                              completeness={11: RuntimeError("MusicBrainz down")}, album_rows={11: {"id": 11}})
        row = result["batch"]["items"][0]
        self.assertEqual((row["outcome"], row["reason_code"]), ("partial", "tracks_unverified"))
        self.assertNotEqual(row["stage"], "verified_in_library")
        self.assertEqual(result["batch"]["summary"]["albums"]["imported"], 0)
        self.assertTrue(batch_model.retry_eligible(row["outcome"], row["reason_code"], "retry_failed"))

    def test_a_successful_child_job_is_not_an_import(self):
        entries = [_entry(k, k, 0, 9) for k in ("staged", "complete", "repair", "gone", "nolib")]
        results = [
            {"imported": False, "staged_for_slot_gate": True},          # files staged, not imported
            {"imported": True, "already_complete": True},               # nothing was missing
            {"imported": True, "import_result": None},                  # no album named
            {"imported": True, "import_result": {"album_ids": [5]}},    # album not in the library
            {"imported": True, "import_result": {"album_ids": [6]}},    # library unreadable
        ]
        result, _ = self._run(entries, results, completeness={5: RuntimeError("Album 5 not found"),
                                                               6: RuntimeError("MusicBrainz down")})
        outcomes = [i["outcome"] for i in result["batch"]["items"]]
        self.assertEqual(outcomes, ["transferred", "already_present", "failed", "failed", "failed"])
        self.assertEqual(result["batch"]["summary"]["albums"]["imported"], 0)
        # The legacy counter still counts child jobs, and says nothing about imports.
        self.assertEqual(result["success"], 5)

    def test_review_is_read_from_the_review_queue(self):
        entries = [_entry("r", "R", 0, 9)]
        with mock.patch.object(_acq(), "_acq_pending_review_for", return_value={"id": "rv1"}):
            states = []
            with mock.patch.object(_acq(), "_acq_start_download_job", return_value="c" * 32), \
                    mock.patch.object(_acq(), "_wait_for_child_job", side_effect=RuntimeError("import refused")), \
                    mock.patch.object(_acq(), "_invalidate_lib_cache"), \
                    mock.patch.object(_acq(), "_save_acq_download_all_last"), \
                    mock.patch.object(_acq().job_contract, "enter"):
                result = _acq().run_download_batch(entries, method="slskd", skipped=0, label="t", job_metadata={},
                                                   job_ref={}, log=[], update_state=lambda **kw: states.append(kw))
        item = result["batch"]["items"][0]
        self.assertEqual((item["outcome"], item["stage"], item["review"]["id"]), ("review", "awaiting_review", "rv1"))

    def test_vanished_child_is_failed_with_unknown_outcome(self):
        exc = _acq().ChildJobFailed("child job not found", _acq().CHILD_OUTCOME_UNKNOWN)
        result, _ = self._run([_entry("v", "V", 0, 9)], [exc])
        item = result["batch"]["items"][0]
        self.assertEqual((item["outcome"], item["reason_code"]), ("failed", "child_outcome_unknown"))

    def test_a_child_error_is_redacted_before_it_reaches_batch_state(self):
        exc = RuntimeError("SLSKD rejected 1/1: 01.flac: Rejected: api_key=hunter2")
        result, states = self._run([_entry("s", "S", 0, 9)], [exc])
        self.assertEqual(result["batch"]["items"][0]["outcome"], "failed")
        self.assertNotIn("hunter2", json.dumps(result, default=str))
        self.assertNotIn("hunter2", json.dumps(states, default=str))

    def test_review_lookup_matches_this_album_only(self):
        item = batch_model.new_item(1, _entry("r", "Room 112", 0, 14, album_id=40))
        rows = [
            "garbage", {"suggestion": "x"}, {"added_at": "bad", "suggestion": {"rejected_mb_albumid": "mbid-r"}},
            {"id": "old", "added_at": 10, "suggestion": {"rejected_mb_albumid": "mbid-r"}},  # before the row
            {"id": "other", "added_at": 200, "suggestion": {"rejected_mb_albumid": "mbid-x",
                                                            "existing_album_ids": ["7", None]}},
            {"id": "mine", "added_at": 200, "suggestion": {"recovery_existing_album_id": "40"}},
        ]
        with mock.patch.object(_acq(), "_load_pending_reviews", return_value=rows):
            self.assertEqual(_acq()._acq_pending_review_for(item, 100)["id"], "mine")
        with mock.patch.object(_acq(), "_load_pending_reviews", side_effect=RuntimeError("queue unreadable")):
            self.assertIsNone(_acq()._acq_pending_review_for(item, 100))

    def test_cancel_reports_the_effect_on_every_row(self):
        cancel = threading.Event()
        entries = [_entry(k, k, 0, 9) for k in ("a", "b", "c")]

        def first_then_cancel():
            yield {"imported": True, "already_complete": True}
            cancel.set()
            yield _acq().ChildJobFailed("cancelled", "")
        result, states = self._run(entries, first_then_cancel(), cancel=cancel)
        self.assertIsInstance(result, RuntimeError)
        final = states[-1]["batch"]
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual([(i["outcome"], i["reason_code"], i["library_effect"]) for i in final["items"]],
                         [("already_present", "already_complete", ""),
                          ("cancelled", "cancelled", "unknown"),  # its child job is gone: unknown
                          ("cancelled", "batch_cancelled_before_start", "none")])
        self.assertTrue(batch_model.reconciles(final))

    def test_every_published_state_reconciles_and_seq_increases(self):
        entries = [_entry("forever", "Forever", 7, 9, album_id=11)]
        result, states = self._run(entries, [{"imported": True, "import_result": {"album_ids": [11]}}],
                                   completeness={11: _completeness(FOREVER, set(range(1, 10)))})
        seqs = [s["batch"]["seq"] for s in states]
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertTrue(all(batch_model.reconciles(s["batch"]) for s in states))


class CurrentBatchIsNeverLabelledByHistoryTests(_CacheCase):
    """Reference scenario: a finished 3/24 batch, then a different one-album
    batch at 8/16 files, while Lidarr is down (the list refresh fails) and an
    unrelated import job is running with its own 1/1 counter."""

    def setUp(self):
        super().setUp()
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        self.rows = _acq().acquisition_queue_snapshot()[0]["items"]
        _patch_job_stores(self, self.store)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.last_file = Path(tmp.name) / "acquisition_download_all_last.json"
        patcher = mock.patch.object(_acq(), "_ACQ_DOWNLOAD_ALL_LAST_FILE", self.last_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _previous_batch_record(self):
        old = batch_model.new_batch([_entry(f"old{i}", f"Old {i}", 0, 10) for i in range(24)], method="slskd")
        for i, item in enumerate(old["items"]):
            batch_model.finish(item, "imported" if i < 3 else "failed")
        old["status"] = "success"
        record = {"job_id": "a" * 32, "label": "Acquire Download All: 24 item(s)", "status": "success",
                  "result": {"total": 24, "success": 3, "failed": 21, "skipped": 0, "batch": old}}
        self.last_file.write_text(json.dumps(record), encoding="utf-8")

    def test_running_batch_is_reported_from_its_own_job_only(self):
        self._previous_batch_record()
        release = threading.Event()
        self.addCleanup(release.set)

        # Another import job runs at the same time, with its own step counter.
        other = self.store.start_python(lambda log, c, u: (u(total_count=1, scanned_count=1), release.wait(20)),
                                        label="Tag+Import disk: something else",
                                        metadata={"type": "reimport-disk"})

        def child(log, cancel, update_state):
            update_state(acquisition={"stage": "transferring", "seq": 1, "at": time.time(),
                                      "transfer": {"files_total": 16, "files_done": 8}})
            release.wait(20)
            return {"imported": False, "staged_for_slot_gate": True}

        def start_child(payload):
            self.child_payload = payload
            return self.store.start_python(child, label="Soulseek Import: 112 – Part III",
                                           metadata={"type": "download-import", "mb_albumid": payload["mb_albumid"]}
                                           ).job_id
        with mock.patch.object(_acq(), "_acq_start_download_job", side_effect=start_child), \
                mock.patch.object(_acq(), "_invalidate_lib_cache"), \
                mock.patch.object(_acq().job_contract, "enter"):
            res = self.client.post("/api/acquisition/download-all", json={"keys": [self.rows[0]["key"]]})
            self.assertEqual(res.status_code, 200, res.get_json())
            batch_id = res.get_json()["job_id"]
            # Lidarr goes down: a list refresh runs and degrades, beside the batch.
            self.wanted_error = "Lidarr did not respond in time (wanted list)"
            self._build(force=True)
            body = None
            deadline = time.time() + 15
            while time.time() < deadline:
                body = self.client.get("/api/acquisition/download-all/active").get_json()
                item = ((body.get("batch") or {}).get("items") or [{}])[0]
                if item.get("transfer", {}).get("files_done") == 8:
                    break
                time.sleep(0.2)
            self.assertTrue(body["active"])
            batch = body["batch"]
            self.assertEqual((batch["batch_id"], body["job"]["job_id"]), (batch_id, batch_id))
            self.assertEqual(batch["summary"]["albums"]["total"], 1)
            self.assertEqual(batch["summary"]["albums"]["running"], 1)
            item = batch["items"][0]
            self.assertNotEqual(item["child_job_id"], other.job_id)
            self.assertEqual((item["stage"], item["transfer"]["files_total"], item["transfer"]["files_done"]),
                             ("transferring", 16, 8))
            self.assertEqual(self.child_payload["parent_job_id"], batch_id)
            # History is separate and named; it never fills the current batch.
            self.assertIsNone(body["last_job"])
            self.assertEqual(body["previous_batch"]["batch_id"], "a" * 32)
            self.assertEqual(body["previous_batch"]["summary"]["albums"]["total"], 24)
            self.assertNotIn(24, (batch["summary"]["albums"]["total"],))
            # The child resolves by id (Jobs ?job= deep link) and names its parent.
            child = self.client.get(f"/api/jobs/{item['child_job_id']}").get_json()
            self.assertEqual(child["metadata"]["type"], "download-import")
            release.set()
            self.store.get(batch_id)._thread.join(15)
        done = self.client.get("/api/acquisition/download-all/active").get_json()
        self.assertFalse(done["active"])
        self.assertEqual(done["batch"]["items"][0]["outcome"], "transferred")
        self.assertEqual(done["last_job"]["job_id"], batch_id)  # the same batch, now persisted

    def test_no_batch_at_all(self):
        body = self.client.get("/api/acquisition/download-all/active").get_json()
        self.assertEqual((body["active"], body["batch"], body["previous_batch"]), (False, None, None))

    def test_after_a_restart_the_persisted_batch_is_the_previous_batch(self):
        """No batch job in memory (a restart): the persisted record is still
        returned as ``previous_batch``, never as the current ``batch``."""
        self._previous_batch_record()
        body = self.client.get("/api/acquisition/download-all/active").get_json()
        self.assertEqual((body["active"], body["job"], body["batch"]), (False, None, None))
        self.assertEqual(body["previous_batch"]["batch_id"], "a" * 32)
        self.assertEqual(body["previous_batch"]["summary"]["albums"]["total"], 24)

    def test_a_stale_last_record_never_labels_a_different_latest_batch(self):
        self._previous_batch_record()
        # The latest batch died before it persisted its record (no structured state either).
        self.store.start_python(lambda log: None, label="Acquire Download All: 1 item(s)",
                                metadata={"type": "acquisition-download-all"})._thread.join(5)
        body = self.client.get("/api/acquisition/download-all/active").get_json()
        self.assertIsNone(body["batch"])
        self.assertIsNone(body["last_job"])
        self.assertEqual(body["previous_batch"]["batch_id"], "a" * 32)


class InterruptedBatchAndRetryTests(_CacheCase):
    RG = {'done': '11111111-1111-4111-8111-111111111111', 'mid': '22222222-2222-4222-8222-222222222222', 'todo': '33333333-3333-4333-8333-333333333333', 'busy': '44444444-4444-4444-8444-444444444444'}

    def _library_now(self, albums_by_rg=None, verify=None):
        """The library as the retry reads it now: release group -> album ids,
        album id -> read-back (``_acq_verify_in_library``'s shape)."""
        albums_by_rg = albums_by_rg or {}
        verify = verify or {}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(
            _acq().beets_adapter, "find_albums_by_releasegroupid_strict",
            side_effect=lambda rg: [{"id": i} for i in albums_by_rg.get(rg, [])]))
        stack.enter_context(mock.patch.object(
            _acq(), "_acq_verify_in_library",
            side_effect=lambda album_id, mbid: verify.get(album_id, {"check": "missing", "error": ""})))
        return stack

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        entries = [_entry("done", "Forever", 7, 9, album_id=11), _entry("mid", "Part III", 2, 24, album_id=12),
                   _entry("todo", "Room 112", 0, 14), _entry("busy", "Hot & Wet", 0, 4)]
        for entry in entries:
            entry["release_group_id"] = self.RG[entry["key"]]
        batch = batch_model.new_batch(entries, method="slskd")
        batch_model.finish(batch["items"][0], "imported", stage="verified_in_library")
        batch["items"][0]["library"]["album_id"] = 11
        batch_model.set_stage(batch["items"][1], "transferring")
        self.batch_id = "d" * 32
        record = {"version": 1, "job_id": self.batch_id, "label": "Acquire Download All: 4 item(s)",
                  "status": "running", "created_at": time.time(), "started_at": time.time(),
                  "metadata": {"type": "acquisition-download-all"}, "state": {"batch": batch}, "log_tail": []}
        (self.dir / f"{self.batch_id}.json").write_text(json.dumps(record), encoding="utf-8")
        self.store = base.job_engine.JobStore(self.dir)  # the restart
        self.addCleanup(self.store.close)
        _patch_job_stores(self, self.store)

    def test_interrupted_batch_is_reported_and_resumed_without_duplicates(self):
        body = self.client.get("/api/acquisition/download-all/active").get_json()
        self.assertFalse(body["active"])
        self.assertEqual(body["batch"]["status"], "interrupted")
        self.assertEqual([i["outcome"] for i in body["batch"]["items"]],
                         ["imported", "interrupted", "interrupted", "interrupted"])
        # "busy" is being downloaded by another job right now.
        release = threading.Event()
        self.addCleanup(release.set)
        busy = self.store.start_python(lambda log, c: release.wait(20), label="busy",
                                       metadata={"type": "download-import", "mb_albumid": "mbid-busy"})
        run = mock.Mock(return_value={})
        self._library_now({self.RG["mid"]: [12]},
                          {12: {"check": "verified", "expected": 24, "in_library": 2, "missing": [{}] * 22}})
        with mock.patch.object(_routes(), "run_download_batch", run):
            res = self.client.post(f"/api/acquisition/download-all/{self.batch_id}/retry", json={"mode": "resume"})
            body = res.get_json()
            self.assertEqual(res.status_code, 200, body)
            self.store.get(body["job_id"])._thread.join(10)
        actions = {i["key"]: (i["action"], i.get("reason", "")) for i in body["items"]}
        # Imported rows were never candidates for a resume: not a skip (#889 review).
        self.assertEqual(actions["done"], ("not_applicable", "outcome_not_retried"))
        self.assertEqual(actions["mid"][0], "queued")
        self.assertEqual(actions["todo"][0], "queued")
        self.assertEqual(actions["busy"], ("skipped", "already_downloading"))
        self.assertEqual(body["retry_of"], self.batch_id)
        entries = run.call_args.args[0]
        # The real skip travels into the new batch as a row settled before start (#889 review round 3).
        self.assertEqual([(e["key"], (e.get("pre_skip") or {}).get("reason")) for e in entries],
                         [("mid", None), ("todo", None), ("busy", "already_downloading")])
        self.assertEqual(run.call_args.kwargs["skipped"], 1)
        self.assertEqual(entries[0]["payload"]["existing_album_id"], 12)
        self.assertEqual(run.call_args.kwargs["retry_of"], self.batch_id)
        release.set()
        busy._thread.join(5)

    def _retry(self, **body):
        run = mock.Mock(return_value={})
        with mock.patch.object(_routes(), "run_download_batch", run):
            res = self.client.post(f"/api/acquisition/download-all/{self.batch_id}/retry", json=body)
            out = res.get_json()
            if res.status_code == 200:
                self.store.get(out["job_id"])._thread.join(10)
        return res.status_code, out, run

    def test_an_album_imported_since_the_row_ended_is_not_downloaded_again(self):
        """#889 review: the row was interrupted, then the album was imported
        (another job, or by hand). The retry reads the library now and skips it."""
        self._library_now({self.RG["todo"]: [13]},
                          {13: {"check": "verified", "expected": 14, "in_library": 14, "missing": []}})
        status, body, run = self._retry(mode="resume", keys=["todo"])
        self.assertEqual((status, body["code"]), (400, "nothing_to_retry"))
        self.assertEqual([(i["action"], i["reason"], i["existing_album_id"]) for i in body["items"]],
                         [("skipped", "already_present", 13)])
        run.assert_not_called()

    def test_an_album_now_partly_in_the_library_is_retried_against_it(self):
        self._library_now({self.RG["todo"]: [13]},
                          {13: {"check": "verified", "expected": 14, "in_library": 9, "missing": [{}] * 5}})
        status, body, run = self._retry(mode="resume", keys=["todo"])
        self.assertEqual(status, 200, body)
        self.assertEqual(run.call_args.args[0][0]["payload"]["existing_album_id"], 13)

    def test_the_retry_entry_carries_the_fresh_track_counts(self):
        """#889 review: an out-of-band import made it 9/14 since the row ended."""
        self._library_now({self.RG["mid"]: [12]},
                          {12: {"check": "verified", "expected": 14, "in_library": 9, "missing": [{}] * 5}})
        status, body, run = self._retry(mode="resume", keys=["mid"])
        self.assertEqual(status, 200, body)
        entry = run.call_args.args[0][0]
        self.assertEqual((entry["local_track_count"], entry["expected_track_count"]), (9, 14))

    def test_rows_that_are_not_candidates_for_the_mode_are_not_skips(self):
        self._library_now()
        status, body, run = self._retry(mode="retry_failed", keys=["done"])
        self.assertEqual(status, 400)
        self.assertEqual([(i["action"], i["reason"]) for i in body["items"]],
                         [("not_applicable", "outcome_not_retried")])

    def _jobs(self):
        return {j.job_id for j in self.store.all()}

    def test_an_all_skipped_retry_starts_no_batch_and_reports_every_row(self):
        """#889 review round 4: when nothing would download, no batch is
        created; the answer says so and carries each row's reason. The rows
        stay in this batch, so a transient skip can be retried from it."""
        cases = (("already_present", dict(side_effect=lambda rg: [{"id": 13}] if rg == self.RG["todo"] else []),
                  {13: {"check": "verified", "expected": 14, "in_library": 14, "missing": []}}),
                 ("library_unavailable", dict(side_effect=RuntimeError("beets down")), {}))
        for reason, find_kw, verify in cases:
            with self.subTest(reason=reason), \
                    mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict", **find_kw), \
                    mock.patch.object(_acq(), "_acq_verify_in_library",
                                      side_effect=lambda album_id, mbid, v=verify: v[album_id]):
                before = self._jobs()
                status, body, run = self._retry(mode="retry_failed", keys=["todo"])
                self.assertEqual((status, body["code"], body["count"], body["skipped"], body["retry_of"]),
                                 (400, "nothing_to_retry", 0, 1, self.batch_id))
                self.assertEqual([(i["key"], i["action"], i["reason"]) for i in body["items"]],
                                 [("todo", "skipped", reason)])
                run.assert_not_called()
                self.assertEqual(self._jobs(), before)

    def _store_batch(self, rows):
        """A finished batch whose rows end as given: (key, outcome, reason)."""
        entries = []
        for n, (key, _o, _r) in enumerate(rows):
            entry = _entry(key, key, 0, 9)
            entry["release_group_id"] = f"{n + 1:08d}-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            entries.append(entry)
        batch = batch_model.new_batch(entries, method="slskd", mode="retry_failed", retry_of=self.batch_id)
        for item, (_k, outcome, reason) in zip(batch["items"], rows):
            batch_model.finish(item, outcome, reason_code=reason)
        batch["status"] = "success"
        batch_id = "c" * 32
        record = {"version": 1, "job_id": batch_id, "label": "Acquire Download All: retry", "status": "success",
                  "created_at": time.time(), "started_at": time.time(), "finished_at": time.time(),
                  "metadata": {"type": "acquisition-download-all"}, "state": {"batch": batch}, "log_tail": []}
        (self.dir / f"{batch_id}.json").write_text(json.dumps(record), encoding="utf-8")
        self.store = base.job_engine.JobStore(self.dir)
        self.addCleanup(self.store.close)
        _patch_job_stores(self, self.store)
        return batch_id

    def test_a_transient_skip_is_retried_once_its_cause_has_cleared(self):
        """#889 review round 4: already_downloading / library_unavailable rows
        of a retry batch are retry_failed candidates; final skips are not."""
        self.batch_id = self._store_batch([("busy", "skipped", "already_downloading"),
                                           ("down", "skipped", "library_unavailable"),
                                           ("noid", "skipped", "identity_missing"),
                                           ("amb", "skipped", "library_ambiguous"),
                                           ("have", "already_present", "already_present")])
        self._library_now()  # the other job finished, the library answers: nothing there yet
        status, body, run = self._retry(mode="retry_failed")
        self.assertEqual(status, 200, body)
        self.assertEqual([(i["key"], i["action"]) for i in body["items"]],
                         [("busy", "queued"), ("down", "queued"), ("noid", "not_applicable"),
                          ("amb", "not_applicable"), ("have", "not_applicable")])
        self.assertEqual([e["key"] for e in run.call_args.args[0]], ["busy", "down"])
        status, body, run = self._retry(mode="resume")
        self.assertEqual((status, body["code"]), (400, "nothing_to_retry"))  # resume never takes skips

    def test_an_unreadable_tracklist_skip_is_retried_from_the_new_batch(self):
        """#889 review round 6: a tracks_unverified partial whose tracklist is
        still unreadable during a mixed retry is skipped as a transient
        verification failure, so the new batch can retry it once the
        tracklist reads again."""
        self.batch_id = self._store_batch([("part", "partial", "tracks_unverified"),
                                           ("todo", "failed", "download_failed")])
        part_rg = "00000001-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        with self._library_now({part_rg: [21]}, {21: {"check": "album_only", "error": "no tracklist"}}):
            status, body, run = self._retry(mode="retry_failed")
        self.assertEqual(status, 200, body)
        self.assertEqual([(i["key"], i["action"], i.get("reason", "")) for i in body["items"]],
                         [("part", "skipped", "tracks_unreadable"), ("todo", "queued", "")])
        # Record the new batch as the runner would: the pre-start skip is
        # finished by the real code path, the queued row fails again.
        entries = run.call_args.args[0]
        batch = batch_model.new_batch(entries, method="slskd", mode="retry_failed", retry_of=self.batch_id)
        for item, entry in zip(batch["items"], entries):
            if isinstance(entry.get("pre_skip"), dict):
                _acq()._acq_finish_pre_start_skip(item, entry["pre_skip"], [])
            else:
                batch_model.finish(item, "failed", reason_code="download_failed")
        batch["status"] = "success"
        self.assertEqual(batch["items"][0]["reason_code"], "tracks_unreadable")
        new_id = body["job_id"]
        record = json.loads((self.dir / f"{new_id}.json").read_text(encoding="utf-8"))
        record.update(status="success", finished_at=time.time())
        record["state"] = {"batch": batch}
        (self.dir / f"{new_id}.json").write_text(json.dumps(record), encoding="utf-8")
        self.store = base.job_engine.JobStore(self.dir)
        self.addCleanup(self.store.close)
        _patch_job_stores(self, self.store)
        self.batch_id = new_id
        # The tracklist reads again: 9 of 14 tracks, so the album still needs its rest.
        with self._library_now({part_rg: [21]},
                               {21: {"check": "verified", "expected": 14, "in_library": 9, "missing": [{}] * 5}}):
            status, body, run = self._retry(mode="retry_failed", keys=["part"])
        self.assertEqual(status, 200, body)
        self.assertEqual([(i["key"], i["action"]) for i in body["items"]], [("part", "queued")])
        self.assertEqual(run.call_args.args[0][0]["payload"]["existing_album_id"], 21)

    def _fake_download_run(self, groups):
        """Patch the album download run: release resolution yields the group
        in ``groups`` (by requested reference), and the download itself
        blocks until released. Returns (release event, refs that downloaded)."""
        release, runs = threading.Event(), []
        self.addCleanup(release.set)

        def resolve(run):
            ref = run.req.mb_albumid
            run.resolved_release_group_id = groups.get(ref, "")

        def download(run):  # the first step after the release is resolved
            runs.append(run.req.mb_albumid)
            release.wait(20)
            return {"ok": True, "already_complete": True}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._library_now()  # the run's own re-check finds nothing yet, unless a test says otherwise
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for target, attr, value in ((_acq(), "validated_downloads_root", mock.Mock(return_value=Path(tmp.name))),
                                    (_acq(), "slskd_configured", mock.Mock(return_value=True)),
                                    (_acq()._AlbumDownloadRun, "_resolve_release", resolve),
                                    (_acq()._AlbumDownloadRun, "_reconcile_existing_album", download)):
            stack.enter_context(mock.patch.object(target, attr, value))
        return release, runs

    def _start_single(self, mb_albumid, album="Room 112", **extra):
        body, status = _acq().start_album_download(dict({"artist": "112", "album": album, "method": "slskd",
                                                         "mb_albumid": mb_albumid, "auto_import": False}, **extra))
        self.assertEqual((status, body["ok"]), (200, True), body)
        return self.store.get(body["job_id"])

    def test_a_release_download_blocks_a_retry_of_its_release_group(self):
        """#889 review round 7: a single download started with a concrete
        release id and a retry naming the same album by its release group are
        one album. The retry skips the row (already_downloading) and starts no
        child; a second start by group URL is refused by the download guard."""
        release_id = "99999999-9999-4999-8999-999999999999"
        group = self.RG["todo"]
        group_url = f"https://musicbrainz.org/release-group/{group}"
        release, runs = self._fake_download_run({release_id: group, group_url: group})
        first = self._start_single(release_id)
        deadline = time.time() + 5
        while time.time() < deadline and not runs:
            time.sleep(0.01)
        self.assertEqual(runs, [release_id])
        self.assertEqual(first.state.get("release_group_id"), group)
        self._library_now()
        status, out, run = self._retry(mode="resume", keys=["todo"])
        self.assertEqual((status, out["code"]), (400, "nothing_to_retry"), out)
        self.assertEqual([(i["key"], i["action"], i["reason"], i["job_id"]) for i in out["items"]],
                         [("todo", "skipped", "already_downloading", first.job_id)])
        run.assert_not_called()
        # The guard itself: the same album by its group URL never downloads alongside.
        second = self._start_single(group_url, album="Room 112 (Deluxe)")
        second._thread.join(10)
        self.assertEqual(second.status, "failed")
        self.assertEqual(runs, [release_id])
        release.set()
        first._thread.join(10)
        self.assertEqual(first.status, "success")

    def test_a_release_whose_group_cannot_be_resolved_downloads_nothing(self):
        release, runs = self._fake_download_run({})  # MusicBrainz gave no release group
        job = self._start_single("99999999-9999-4999-8999-999999999999")
        job._thread.join(10)
        self.assertEqual(job.status, "failed")
        self.assertEqual(runs, [])

    RELEASE = "99999999-9999-4999-8999-999999999999"

    def _failed_without_download(self, job, runs, message):
        job._thread.join(10)
        self.assertEqual(job.status, "failed")
        self.assertEqual(runs, [])
        self.assertIn(message, " ".join(str(line) for line in job.log))

    def test_an_explicit_group_never_stands_in_for_an_unresolved_release(self):
        """#889 review round 8 (invariant I): a release id plus a supplied
        mb_releasegroupid, and the release's real group cannot be resolved.
        The supplied group may be wrong, so nothing downloads."""
        release, runs = self._fake_download_run({})
        job = self._start_single(self.RELEASE, mb_releasegroupid=self.RG["todo"])
        self._failed_without_download(job, runs, "could not be resolved")

    def test_a_supplied_group_that_is_not_the_releases_group_downloads_nothing(self):
        release, runs = self._fake_download_run({self.RELEASE: self.RG["busy"]})
        job = self._start_single(self.RELEASE, mb_releasegroupid=self.RG["todo"])
        self._failed_without_download(job, runs, f"places this release in {self.RG['busy']}")

    def test_a_single_download_of_an_album_already_complete_downloads_nothing(self):
        """Invariant I on the single path: the run re-reads the library under
        the group lock; a complete album is reported, not downloaded."""
        release, runs = self._fake_download_run({self.RELEASE: self.RG["todo"]})
        self._library_now({self.RG["todo"]: [13]},
                          {13: {"check": "verified", "expected": 14, "in_library": 14, "missing": []}})
        job = self._start_single(self.RELEASE)
        job._thread.join(10)
        self.assertEqual((job.status, runs), ("success", []))
        self.assertTrue(job.result["already_complete"])

    def test_an_album_imported_between_the_retry_check_and_the_lock_is_not_downloaded(self):
        """#889 review round 8 (invariant I, batch path): the retry route and
        the batch both read the library (album not there) and start the child.
        Another download imports the album before the child holds the release
        group's lock. The child re-reads the library under the lock, finds it
        complete, and starts no transfer; the row ends already_present."""
        group = self.RG["todo"]
        library = {"albums": []}
        reached, other_done = threading.Event(), threading.Event()
        self.addCleanup(other_done.set)
        runs = []

        def resolve(run):  # after the route and batch checks, before the lock
            run.resolved_release_group_id = group
            reached.set()
            other_done.wait(10)

        def download(run):
            runs.append(run.req.mb_albumid)
            return {"ok": True, "already_complete": True}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        verify = {13: {"check": "verified", "expected": 14, "in_library": 14, "missing": []}}
        with mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict",
                               side_effect=lambda rg: [{"id": i} for i in library["albums"]] if rg == group else []), \
                mock.patch.object(_acq(), "_acq_verify_in_library", side_effect=lambda aid, mbid: verify[aid]), \
                mock.patch.object(_acq(), "validated_downloads_root", return_value=Path(tmp.name)), \
                mock.patch.object(_acq(), "slskd_configured", return_value=True), \
                mock.patch.object(_acq(), "_slskd_search_and_queue") as transfer, \
                mock.patch.object(_acq()._AlbumDownloadRun, "_resolve_release", resolve), \
                mock.patch.object(_acq()._AlbumDownloadRun, "_reconcile_existing_album", download), \
                mock.patch.object(_acq(), "_invalidate_lib_cache"), \
                mock.patch.object(_acq(), "_save_acq_download_all_last"):
            res = self.client.post(f"/api/acquisition/download-all/{self.batch_id}/retry",
                                   json={"mode": "resume", "keys": ["todo"]})
            body = res.get_json()
            self.assertEqual(res.status_code, 200, body)
            self.assertTrue(reached.wait(10))
            library["albums"] = [13]  # the other download imported the complete album
            other_done.set()
            self.store.get(body["job_id"])._thread.join(60)
        self.assertEqual(runs, [])
        transfer.assert_not_called()
        batch = self.store.get(body["job_id"]).state["batch"]
        self.assertEqual([(i["key"], i["outcome"]) for i in batch["items"]], [("todo", "already_present")])

    def _existing_album_download(self, *, recovery, album="as recorded", album_error=None, group_albums=(13,),
                                 tracks=None, tracks_error=None, folder="", release_tracks=None, items=None,
                                 review=None, **extra):
        """Run a recovery (missing tracks) or a format replacement of album 13
        to the point of its first provider call, with the library as given.
        Returns (job, provider calls)."""
        group = self.RG["todo"]
        provider = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        def resolve(run):
            run.resolved_mbid, run.resolved_release_group_id = self.RELEASE, group
            run.release_tracks = list(release_tracks if release_tracks is not None else
                                      [{"disc": 1, "track": n, "mb_trackid": f"rec-{n:02d}"} for n in range(1, 15)])

        def item(item_id):
            value = (items or {}).get(item_id)
            if isinstance(value, Exception):
                raise value
            return value

        def bind(req, data):  # a recovery without the durable carrier store
            req.is_recovery = bool(req.existing_album_id and req.wanted_tracks and not req.replace_existing)

        def first_provider_call(run, *_a, **_k):
            provider.append(run.req.existing_album_id)
            return {}
        row = {"id": 13, "mb_releasegroupid": group} if album == "as recorded" else album  # None: gone
        with mock.patch.object(_acq(), "validated_downloads_root", return_value=Path(tmp.name)), \
                mock.patch.object(_acq(), "slskd_configured", return_value=False), \
                mock.patch.object(_acq(), "_acq_bind_recovery_identity", side_effect=bind), \
                mock.patch.object(_acq()._AlbumDownloadRun, "_resolve_release", resolve), \
                mock.patch.object(_acq()._AlbumDownloadRun, "_recovery_create_carrier"), \
                mock.patch.object(_acq()._AlbumDownloadRun, "_try_direct_sources_after_slskd",
                                  first_provider_call), \
                mock.patch.object(_acq(), "_album_folder_for_album_id", return_value=folder), \
                mock.patch.object(_acq()._AlbumDownloadRun, "_queue_requested_tracks_for_review",
                                  review or mock.Mock()), \
                (mock.patch.object(_acq().beets_adapter, "get_item_strict", side_effect=item) if items != "real"
                 else contextlib.nullcontext()), \
                mock.patch.object(_acq().beets_adapter, "get_album_strict",
                                  side_effect=album_error, return_value=None if album_error else row), \
                mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict",
                                  return_value=[{"id": i} for i in group_albums]), \
                mock.patch("backend.import_service._album_mb_completeness",
                           side_effect=tracks_error, return_value=tracks):
            wanted = [{"disc": 1, "track": 3, "title": "Track 3", "mb_trackid": "rec-03"}]
            payload = {"artist": "112", "album": "Room 112", "method": "slskd", "auto_import": False,
                       "try_source_fallback": True, "existing_album_id": 13, "mb_albumid": self.RELEASE,
                       "missing_tracks": wanted}
            if not recovery:
                payload["replace_existing"] = True
            payload.update(extra)
            job = self._start_single(**{"mb_albumid": self.RELEASE, **{k: v for k, v in payload.items()
                                                                        if k != "mb_albumid"}})
            job._thread.join(10)
        return job, provider

    MISSING_3 = {"ok": True, "expected_count": 14, "in_library": 13, "extra_count": 0,
                 "missing": [{"disc": 1, "track": 3, "title": "Track 3", "mb_trackid": "rec-03"}]}
    COMPLETE = {"ok": True, "expected_count": 14, "in_library": 14, "extra_count": 0, "missing": []}

    def _log(self, job):
        return " ".join(str(line) for line in job.log)

    def test_a_recovery_whose_tracks_are_all_present_downloads_nothing(self):
        """#889 review round 9 (invariant I): read under the lock, the wanted
        track is present now; the recovery reports it and calls no provider."""
        job, provider = self._existing_album_download(recovery=True, tracks=self.COMPLETE)
        self.assertEqual((job.status, provider), ("success", []))
        self.assertTrue(job.result["already_complete"])

    def test_a_recovery_with_unreadable_tracks_downloads_nothing(self):
        job, provider = self._existing_album_download(recovery=True, tracks_error=RuntimeError("beets down"))
        self.assertEqual((job.status, provider), ("failed", []))
        self.assertIn("could not be read right before the download", self._log(job))

    def test_a_recovery_or_replacement_on_an_unreadable_library_downloads_nothing(self):
        for recovery in (True, False):
            with self.subTest(recovery=recovery):
                job, provider = self._existing_album_download(recovery=recovery,
                                                              album_error=RuntimeError("beets down"))
                self.assertEqual((job.status, provider), ("failed", []))
                self.assertIn("library could not be read", self._log(job))

    def test_a_recovery_or_replacement_with_another_album_of_the_group_downloads_nothing(self):
        """Newly partial in an unexpected way: a second album of the group appeared."""
        for recovery in (True, False):
            with self.subTest(recovery=recovery):
                job, provider = self._existing_album_download(recovery=recovery, group_albums=(13, 14),
                                                              tracks=self.MISSING_3)
                self.assertEqual((job.status, provider), ("failed", []))
                self.assertIn("Another album of this release group", self._log(job))

    def test_a_recovery_or_replacement_of_an_album_gone_or_regrouped_downloads_nothing(self):
        for recovery in (True, False):
            for album, text in ((None, "no longer in the library"),
                                ({"id": 13, "mb_releasegroupid": self.RG["busy"]}, "now belongs to release group")):
                with self.subTest(recovery=recovery, text=text):
                    job, provider = self._existing_album_download(
                        recovery=recovery, album=album, tracks=self.MISSING_3)
                    self.assertEqual((job.status, provider), ("failed", []))
                    self.assertIn(text, self._log(job))

    def test_an_album_with_an_unproven_group_downloads_nothing(self):
        """#889 review round 10: a blank or malformed album group id, and a
        group lookup that does not return the album, is no proof the album
        belongs to the locked group: fail closed, no provider call."""
        for recovery in (True, False):
            for value in ("", "not-a-uuid"):
                with self.subTest(recovery=recovery, value=value):
                    job, provider = self._existing_album_download(
                        recovery=recovery, album={"id": 13, "mb_releasegroupid": value}, group_albums=(),
                        tracks=self.MISSING_3)
                    self.assertEqual((job.status, provider), ("failed", []))
                    self.assertIn("cannot be confirmed as part of release group", self._log(job))

    def test_an_album_proven_by_its_own_group_or_by_the_lookup_still_downloads(self):
        """Controls: either proof is enough."""
        for album, group_albums in (({"id": 13, "mb_releasegroupid": self.RG["todo"]}, ()),
                                    ({"id": 13, "mb_releasegroupid": ""}, (13,))):
            with self.subTest(album=album, group_albums=group_albums):
                job, provider = self._existing_album_download(recovery=True, album=album,
                                                              group_albums=group_albums, tracks=self.MISSING_3)
                self.assertEqual(provider, [13], self._log(job))

    def test_a_refused_download_records_a_code_and_a_plain_summary(self):
        """#889 review round 11: a failed download job carries error_code and
        a plain error_summary; the detail (album id) stays in the log."""
        job, provider = self._existing_album_download(recovery=True, album=None, tracks=self.MISSING_3)
        self.assertEqual((job.status, provider), ("failed", []))
        self.assertEqual(job.state["error_code"], "album_gone")
        self.assertEqual(job.state["error_summary"],
                         "The album is no longer in the library, so nothing was downloaded.")
        self.assertIn("Album 13 is no longer in the library", self._log(job))

    def test_a_replacement_whose_items_left_the_album_downloads_nothing(self):
        """QA F4: the items a replacement names are read under the lock."""
        cases = (({7: {"id": 7, "album_id": 99}}, "items_gone"),
                 ({7: None}, "items_gone"),
                 ({7: RuntimeError("beets down")}, "tracks_unreadable"))
        for items, code in cases:
            with self.subTest(code=code, items=items):
                job, provider = self._existing_album_download(recovery=False, tracks=self.COMPLETE, items=items,
                                                              replace_existing_item_ids=[7])
                self.assertEqual((job.status, provider, job.state.get("error_code")), ("failed", [], code))

    def test_a_release_group_lidarr_is_getting_is_not_downloaded(self):
        """#889 round 12 N8: while Search Lidarr's claim on the group is in
        force, a Web Manager download of it is refused (read under the lock)."""
        from backend.resource_locks import ResourceLocks, set_locks
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        registry = ResourceLocks(Path(tmp.name) / "locks")
        set_locks(registry)
        self.addCleanup(set_locks, None)
        acq = _acq()
        registry.claim(acq.release_group_claim_key(self.RG["todo"]), acq.LIDARR_SEARCH_CLAIM_OWNER, ttl=60,
                       reason="lidarr_search_pending")
        job, provider = self._existing_album_download(recovery=True, tracks=self.MISSING_3)
        self.assertEqual((job.status, provider, job.state.get("error_code")), ("failed", [], "already_downloading"))
        registry.release_claim(acq.release_group_claim_key(self.RG["todo"]), acq.LIDARR_SEARCH_CLAIM_OWNER)
        job, provider = self._existing_album_download(recovery=True, tracks=self.MISSING_3)
        self.assertEqual(provider, [13], self._log(job))

    def test_a_malformed_item_answer_is_unreadable_not_gone(self):
        """#889 round 12 N5: Beets answers GET /item/7 with a non-object.
        That is an unreadable library, not an item that left the album."""
        with mock.patch.object(_acq().beets_adapter, "_request", return_value=["not", "an", "object"]):
            job, provider = self._existing_album_download(recovery=False, tracks=self.COMPLETE, items="real",
                                                          replace_existing_item_ids=[7])
        self.assertEqual((job.status, provider, job.state.get("error_code")), ("failed", [], "tracks_unreadable"),
                         self._log(job))

    def test_the_strict_item_read(self):
        from backend.beets_adapter import BeetsAdapterNotFoundError
        adapter = _acq().beets_adapter
        with mock.patch.object(adapter, "_request", side_effect=BeetsAdapterNotFoundError("no item")):
            self.assertIsNone(adapter.get_item_strict(7))
        with mock.patch.object(adapter, "_request", return_value={"id": 7, "album_id": 13}):
            self.assertEqual(adapter.get_item_strict(7)["album_id"], 13)
        for bad in (None, [], "x", 7):
            with self.subTest(bad=bad), mock.patch.object(adapter, "_request", return_value=bad), \
                    self.assertRaises(Exception):
                adapter.get_item_strict(7)

    def test_a_replacement_without_named_items_reads_the_tracks(self):
        job, provider = self._existing_album_download(recovery=False, tracks_error=RuntimeError("beets down"))
        self.assertEqual((job.status, provider, job.state.get("error_code")),
                         ("failed", [], "tracks_unreadable"))

    def test_a_replacement_whose_items_are_still_there_downloads(self):
        job, provider = self._existing_album_download(recovery=False, tracks=self.COMPLETE,
                                                      items={7: {"id": 7, "album_id": 13}},
                                                      replace_existing_item_ids=[7])
        self.assertEqual(provider, [13], self._log(job))

    def test_a_complete_recovery_queues_no_review(self):
        """QA F6: the requested track is on the release and present now:
        already complete, and nothing goes to Review."""
        review = mock.Mock()
        job, provider = self._existing_album_download(recovery=True, tracks=self.COMPLETE, folder="/music/112",
                                                      review=review)
        self.assertEqual((job.status, provider), ("success", []))
        self.assertTrue(job.result["already_complete"])
        review.assert_not_called()

    def test_a_request_for_another_editions_track_still_goes_to_review(self):
        """Control: a requested track that is not on the resolved release is
        not proven present; Review checks the edition, as before."""
        review = mock.Mock()
        job, provider = self._existing_album_download(recovery=True, tracks=self.COMPLETE, folder="/music/112",
                                                      review=review, release_tracks=[{"disc": 1, "track": 1,
                                                                                      "mb_trackid": "rec-01"}])
        self.assertEqual((job.status, provider), ("success", []))
        review.assert_called_once()
        # A decision is pending: not "already in your library" (round 12 N4).
        self.assertTrue(job.result["queued_for_review"])
        self.assertFalse(job.result["already_complete"])
        self.assertEqual(job.result["reason_code"], "queued_for_review")

    def test_another_editions_track_that_cannot_reach_review_is_refused(self):
        """Round 12 N4: no album folder (or the enqueue failed): not present
        and not in Review, so the job fails closed instead of claiming done."""
        for folder, review in (("", mock.Mock()), ("/music/112", mock.Mock(return_value=False))):
            with self.subTest(folder=folder):
                job, provider = self._existing_album_download(
                    recovery=True, tracks=self.COMPLETE, folder=folder, review=review,
                    release_tracks=[{"disc": 1, "track": 1, "mb_trackid": "rec-01"}])
                self.assertEqual((job.status, provider, job.state.get("error_code")),
                                 ("failed", [], "review_unavailable"))

    def test_a_plain_download_into_an_unproven_album_downloads_nothing(self):
        """#889 round 12 B1: Find Music / Download All names album 13 with no
        wanted list. Its group tag is blank and the strict lookup does not
        return it, so its identity is unproven: nothing downloads."""
        job, provider = self._existing_album_download(recovery=True, missing_tracks=[], tracks=self.MISSING_3,
                                                      album={"id": 13, "mb_releasegroupid": ""}, group_albums=())
        self.assertEqual((job.status, provider, job.state.get("error_code")), ("failed", [], "identity_unproven"),
                         self._log(job))
        job, provider = self._existing_album_download(recovery=True, missing_tracks=[], tracks=self.MISSING_3,
                                                      album=None)
        self.assertEqual((provider, job.state.get("error_code")), ([], "album_gone"))
        job, provider = self._existing_album_download(recovery=True, missing_tracks=[], tracks=self.MISSING_3,
                                                      group_albums=(13, 14))
        self.assertEqual((provider, job.state.get("error_code")), ([], "group_conflict"))

    def test_a_plain_download_into_a_proven_album_proceeds(self):
        """Control for B1: the strict lookup returns album 13 (blank tag), so
        the plain download of its missing tracks goes ahead."""
        verified = {"check": "verified", "missing": self.MISSING_3["missing"], "in_library": 13, "expected": 14}
        with mock.patch.object(_acq(), "_acq_verify_in_library", return_value=verified):
            job, provider = self._existing_album_download(recovery=True, missing_tracks=[], tracks=self.MISSING_3,
                                                          album={"id": 13, "mb_releasegroupid": ""})
        self.assertEqual(provider, [13], self._log(job))

    def test_a_readable_recovery_and_a_replacement_of_a_complete_album_still_download(self):
        """Controls: a recovery whose track is still missing downloads; a
        format replacement re-downloads present tracks by design, so a
        complete album does not stop it."""
        job, provider = self._existing_album_download(recovery=True, tracks=self.MISSING_3)
        self.assertEqual(provider, [13], self._log(job))
        job, provider = self._existing_album_download(recovery=False, tracks=self.COMPLETE)
        self.assertEqual(provider, [13], self._log(job))

    def test_a_malformed_album_read_after_a_valid_lookup_never_re_downloads(self):
        """#889 review round 5: the lookup finds album 13, its tracklist cannot
        be read, and Beets answers GET /album/13 with a non-object. That is
        not "missing", so nothing is downloaded."""
        with mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict",
                               side_effect=lambda rg: [{"id": 13}] if rg == self.RG["todo"] else []), \
                mock.patch.object(_acq(), "_album_mb_completeness", side_effect=RuntimeError("no tracklist")), \
                mock.patch.object(_acq().beets_adapter, "_request", return_value=["not", "an", "object"]):
            status, body, run = self._retry(mode="resume", keys=["todo"])
        self.assertEqual((status, body["code"]), (400, "nothing_to_retry"))
        self.assertEqual([(i["action"], i["reason"]) for i in body["items"]], [("skipped", "library_unavailable")])
        run.assert_not_called()

    def test_only_an_explicit_not_found_reads_as_missing(self):
        from backend.beets_adapter import BeetsAdapterNotFoundError
        adapter = _acq().beets_adapter
        with mock.patch.object(adapter, "_request", side_effect=BeetsAdapterNotFoundError("no album")):
            self.assertIsNone(adapter.get_album_strict(13))
        with mock.patch.object(adapter, "_request", return_value={"id": 13, "album": "A"}):
            self.assertEqual(adapter.get_album_strict(13)["id"], 13)
        for bad in (None, [], "x", 13):
            with self.subTest(bad=bad), mock.patch.object(adapter, "_request", return_value=bad), \
                    self.assertRaises(Exception):
                adapter.get_album_strict(13)

    def test_two_simultaneous_batch_starts_get_exactly_one_batch(self):
        """#889 review round 5: both routes (start and retry) reserve the slot
        in _start_download_batch before they answer. Two requests that passed
        every check reach it together: exactly one starts a job; the other
        gets "" (the routes answer 409)."""
        barrier = threading.Barrier(2)
        release = threading.Event()
        self.addCleanup(release.set)
        results = []

        def start(key):
            barrier.wait(5)
            results.append(_routes()._start_download_batch([_entry(key, key, 0, 9)], method="slskd", skipped=0,
                                                           try_source_fallback=False))
        with mock.patch.object(_routes(), "run_download_batch", side_effect=lambda *a, **k: release.wait(10)):
            threads = [threading.Thread(target=start, args=(k,)) for k in ("a", "b")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(sorted(bool(r) for r in results), [False, True], results)
            release.set()
            self.store.get(next(r for r in results if r))._thread.join(10)
        self.assertFalse(_routes()._acq_download_all_lock.locked())  # the job gave the slot back

    def _start(self, key):
        return _routes()._start_download_batch([_entry(key, key, 0, 9)], method="slskd", skipped=0,
                                               try_source_fallback=False)

    def _age_reservation(self, seconds):
        with _routes()._acq_batch_guard:
            _routes()._acq_batch_holder["reserved_at"] -= seconds

    def test_a_slot_whose_job_body_never_runs_is_taken_over_after_the_grace(self):
        """#889 review: the job's thread died before running its body (e.g.
        its first state write raised), so nothing would ever give the slot
        back. Within the grace it still counts as held; after it, the next
        start takes the slot over."""
        import job_engine
        with mock.patch.object(job_engine.PythonJob, "_run", lambda self: None):  # the body never runs
            ghost = self._start("a")
        self.assertTrue(ghost)
        self.assertEqual(self.store.get(ghost).status, "running")
        self.assertEqual(self._start("b"), "")  # within the grace: 409
        self._age_reservation(_routes()._ACQ_BATCH_START_GRACE + 1)
        with mock.patch.object(_routes(), "run_download_batch", return_value={}) as run, \
                self.assertLogs(level="WARNING") as logs:
            fresh = self._start("c")
            self.store.get(fresh)._thread.join(10)
        self.assertTrue(fresh)
        self.assertNotEqual(fresh, ghost)
        run.assert_called_once()
        self.assertIn(f"taken over from job {ghost}", " ".join(logs.output))
        self.assertFalse(_routes()._acq_download_all_lock.locked())  # the new holder gave it back

    def test_a_terminal_holder_whose_body_never_ran_is_taken_over_at_once(self):
        import job_engine
        with mock.patch.object(job_engine.PythonJob, "_run", lambda self: None):
            ghost = self._start("a")
        self.store.get(ghost)._terminal = "failed"  # finished without running the body
        with mock.patch.object(_routes(), "run_download_batch", return_value={}):
            fresh = self._start("b")  # no grace wait needed
            self.assertTrue(fresh)
            self.store.get(fresh)._thread.join(10)
        self.assertFalse(_routes()._acq_download_all_lock.locked())

    def test_a_live_running_holder_still_blocks_after_the_grace(self):
        release = threading.Event()
        self.addCleanup(release.set)
        with mock.patch.object(_routes(), "run_download_batch", side_effect=lambda *a, **k: release.wait(10)):
            live = self._start("a")
            deadline = time.time() + 5
            while time.time() < deadline and not _routes()._acq_batch_holder["body_started"]:
                time.sleep(0.01)
            self._age_reservation(_routes()._ACQ_BATCH_START_GRACE + 1)
            self.assertEqual(self._start("b"), "")
            self.assertTrue(_routes()._acq_batch_slot_busy())
            release.set()
            self.store.get(live)._thread.join(10)
        self.assertFalse(_routes()._acq_download_all_lock.locked())

    def test_a_held_slot_starts_no_job(self):
        """Both start routes go through _start_download_batch: with the slot
        held it starts nothing and says so ("" -> 409 in the routes)."""
        token = _routes()._acq_reserve_batch_slot()  # a fresh holder, inside the grace
        self.assertTrue(token)
        try:
            before = self._jobs()
            with mock.patch.object(_routes(), "run_download_batch") as run:
                self.assertEqual(_routes()._start_download_batch([_entry("a", "A", 0, 9)], method="slskd",
                                                                 skipped=0, try_source_fallback=False), "")
            self.assertEqual(self._jobs(), before)
            run.assert_not_called()
        finally:
            _routes()._acq_release_batch_slot(token)

    def test_an_unreadable_or_ambiguous_library_never_re_downloads(self):
        cases = ((dict(side_effect=RuntimeError("beets down")), "library_unavailable"),
                 (dict(side_effect=lambda rg: [{"id": 13}, {"id": 14}]), "library_ambiguous"))
        for patch_kw, reason in cases:
            with self.subTest(reason=reason), \
                    mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict", **patch_kw):
                status, body, run = self._retry(mode="resume", keys=["todo"])
                self.assertEqual(status, 400)
                self.assertEqual(body["items"][0]["reason"], reason)
                run.assert_not_called()

    def test_retry_refusals(self):
        self.assertEqual(self.client.post(f"/api/acquisition/download-all/{'e' * 32}/retry",
                                          json={}).status_code, 404)
        self.assertEqual(self.client.post(f"/api/acquisition/download-all/{self.batch_id}/retry",
                                          json={"mode": "bogus"}).status_code, 400)
        self.assertEqual(self.client.post("/api/acquisition/download-all/not.a.job/retry",
                                          json={}).status_code, 404)
        res = self.client.post(f"/api/acquisition/download-all/{self.batch_id}/retry",
                               json={"mode": "retry_failed", "keys": ["done"]})
        self.assertEqual((res.status_code, res.get_json()["code"]), (400, "nothing_to_retry"))


class RetryReadsTheLibraryBeforeEachRowTests(_RunnerCase):
    """#889 review round 2: a retried row reads the library again immediately
    before its child job starts, and starts from the fresh track counts."""

    RG1, RG2 = "55555555-5555-4555-8555-555555555555", "66666666-6666-4666-8666-666666666666"

    def _albums(self, albums):
        patcher = mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict",
                                    side_effect=lambda rg: [{"id": i} for i in albums.get(rg, [])])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _rows(self, *rgs):
        rows = []
        for n, rg in enumerate(rgs, 1):
            row = _entry(f"r{n}", f"Album {n}", 0, 9)
            row["release_group_id"] = rg
            rows.append(row)
        return rows

    def test_an_album_imported_while_an_earlier_row_runs_is_not_downloaded(self):
        albums = {}
        self._albums(albums)
        completeness = {21: _completeness(FOREVER, set(range(1, 10))),
                        22: _completeness(FOREVER, set(range(1, 10)))}

        def first_child():
            albums[self.RG2] = [22]  # another job imports row 2's album meanwhile
            return {"imported": True, "import_result": {"album_ids": [21], "mb_albumid": ""}}
        result, _ = self._run(self._rows(self.RG1, self.RG2), [first_child], completeness=completeness,
                              mode="retry_failed")
        self.assertTrue(result["batch"]["items"][0]["child_job_id"])
        second = result["batch"]["items"][1]
        self.assertEqual((second["outcome"], second["reason_code"], second["child_job_id"]),
                         ("already_present", "already_present", ""))
        self.assertEqual((second["library"]["album_id"], second["tracks"]["local_before"]), (22, 9))

    def test_a_first_download_does_not_re_read_the_library(self):
        albums = {self.RG1: [21]}
        self._albums(albums)
        result, _ = self._run(self._rows(self.RG1),
                              [{"imported": True, "import_result": {"album_ids": [21]}}],
                              completeness={21: _completeness(FOREVER, set(range(1, 10)))})
        self.assertEqual(result["batch"]["items"][0]["tracks"]["local_before"], 0)

    def test_an_id_less_album_row_never_starts_a_download(self):
        """#889 review round 4: the batch's own pre-start read fails closed too."""
        with mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict", return_value=[{}]):
            result, _ = self._run(self._rows(self.RG1), [], mode="retry_failed")  # no child result to hand out
        row = result["batch"]["items"][0]
        self.assertEqual((row["outcome"], row["reason_code"], row["child_job_id"]),
                         ("skipped", "library_unavailable", ""))

    def test_a_row_without_a_release_group_is_skipped_not_downloaded(self):
        result, _ = self._run(self._rows(""), [], mode="retry_failed")  # no child result to hand out
        row = result["batch"]["items"][0]
        self.assertEqual((row["outcome"], row["reason_code"]), ("skipped", "identity_missing"))

    def _partial_retry(self, added):
        """9 of 14 tracks are in the library (imported out of band) when the
        retried row starts; the child adds ``added`` more."""
        tracklist = _tracklist([f"T{n}" for n in range(1, 15)])
        self._albums({self.RG1: [13]})
        completeness = {13: _completeness(tracklist, set(range(1, 10)))}

        def child():
            completeness[13] = _completeness(tracklist, set(range(1, 10 + added)))
            return {"imported": True, "import_result": {"album_ids": [13]}}
        row = self._rows(self.RG1)[0]
        row.update(local_track_count=2, expected_track_count=24)  # stale, from the old batch
        result, _ = self._run([row], [child], completeness=completeness, mode="retry_failed")
        return result["batch"]

    def test_the_row_starts_from_the_fresh_count_not_the_old_batch(self):
        batch = self._partial_retry(0)
        row = batch["items"][0]
        self.assertEqual((row["tracks"]["local_before"], row["tracks"]["expected"]), (9, 14))
        self.assertEqual((row["outcome"], row["reason_code"]), ("failed", "no_tracks_added"))

    def test_five_added_to_a_nine_of_fourteen_album_counts_five(self):
        batch = self._partial_retry(5)
        row = batch["items"][0]
        self.assertEqual((row["outcome"], row["tracks"]["local_before"], row["tracks"]["local_after"]),
                         ("imported", 9, 14))
        self.assertEqual(batch["summary"]["tracks"]["added"], 5)


class RetryLibraryStateIdentityTests(unittest.TestCase):
    """#889 review round 2: identity is proven before a retry trusts the library."""

    RG = "77777777-7777-4777-8777-777777777777"
    OTHER_RG = "88888888-8888-4888-8888-888888888888"
    MBID = "99999999-9999-4999-8999-999999999999"

    def _state(self, found, recorded=0, albums=None, verify=None):
        albums = albums or {}
        with mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict",
                               side_effect=lambda rg: [{"id": i} for i in found]) as find, \
                mock.patch.object(_acq().beets_adapter, "get_album_strict", side_effect=albums.get), \
                mock.patch.object(_acq(), "_acq_verify_in_library",
                                  side_effect=lambda aid, mbid: (verify or {}).get(aid, {"check": "missing"})):
            return _acq().acq_retry_library_state(self.MBID, self.RG, recorded), find

    def test_missing_or_invalid_identifiers_fail_closed(self):
        for mbid, rgid in (("", ""), (self.MBID, ""), (self.MBID, "not-a-uuid"), ("", "x" * 36)):
            with self.subTest(mbid=mbid, rgid=rgid), \
                    mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict") as find, \
                    mock.patch.object(_acq().composite_workflows, "find_all_albums_by_mb_albumid") as by_mbid:
                now = _acq().acq_retry_library_state(mbid, rgid, 0)
                self.assertEqual((now["action"], now["reason"]), ("skip", "identity_missing"))
                find.assert_not_called()
                by_mbid.assert_not_called()

    def test_an_album_row_without_a_valid_id_makes_the_library_unavailable(self):
        """#889 review round 4: ``{"albums": [{}]}`` passes the strict shape
        check; dropping the id-less row read the library as empty."""
        for rows in ([{}], [{"id": 0}], [{"id": "x"}], [{"id": None}], [{"id": 13}, {"id": -1}], ["13"]):
            with self.subTest(rows=rows), \
                    mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict",
                                      return_value=rows), \
                    mock.patch.object(_acq(), "_acq_verify_in_library") as verify:
                now = _acq().acq_retry_library_state(self.MBID, self.RG, 0)
                self.assertEqual((now["action"], now["reason"]), ("skip", "library_unavailable"))
                verify.assert_not_called()

    def test_a_stale_recorded_id_now_naming_another_album_is_ignored(self):
        now, _ = self._state([], recorded=50, albums={50: {"id": 50, "mb_releasegroupid": self.OTHER_RG}},
                             verify={50: {"check": "verified", "expected": 9, "in_library": 9, "missing": []}})
        self.assertEqual((now["action"], now["album_id"]), ("queue", 0))

    def test_a_deleted_recorded_id_is_ignored_not_ambiguous(self):
        now, _ = self._state([13], recorded=50, albums={},
                             verify={13: {"check": "verified", "expected": 14, "in_library": 9,
                                          "missing": [{}] * 5}})
        self.assertEqual((now["action"], now["album_id"], now["reason"]), ("queue", 13, ""))
        self.assertEqual((now["local"], now["expected"]), (9, 14))

    def test_a_recorded_id_still_in_the_release_group_is_checked(self):
        now, _ = self._state([13], recorded=50, albums={50: {"id": 50, "mb_releasegroupid": self.RG.upper()}})
        self.assertEqual((now["action"], now["reason"]), ("skip", "library_ambiguous"))


class DownloadErrorContractTests(_RunnerCase):
    """#889 review round 11: every failed row has a stable reason_code and a
    plain error; the raw detail is only in the job log."""

    def _failed_row(self, exc, child_state):
        own = mock.Mock()
        child = mock.Mock(state=child_state)
        with mock.patch.object(_acq().jobs, "get", side_effect=lambda job_id: own if job_id == "b" * 32 else child):
            result, _ = self._run([_entry("a", "A", 0, 9)], [exc])
        return result, own

    def test_a_failed_row_carries_the_childs_code_and_a_plain_sentence(self):
        from backend.job_service import ChildJobFailed
        exc = ChildJobFailed("download 1/1 job failed: ERROR: Album 13 is no longer in the library at "
                             "/music/112/Room; nothing was downloaded.")
        result, _ = self._failed_row(exc, {"error_code": "album_gone"})
        row = result["batch"]["items"][0]
        self.assertEqual((row["outcome"], row["reason_code"]), ("failed", "album_gone"))
        self.assertEqual(row["error"], batch_model.failure_reason("album_gone"))
        self.assertEqual(result["failures"][0]["error"], row["error"])
        for raw in ("job failed", "ERROR:", "/music"):
            self.assertNotIn(raw, row["error"])

    def test_a_row_without_a_child_code_is_classified(self):
        from backend.job_service import ChildJobFailed
        exc = ChildJobFailed("download 1/1 job failed: ERROR: SLSKD could not find a usable candidate after 3 "
                             "attempts: peer refused")
        result, _ = self._failed_row(exc, {})
        row = result["batch"]["items"][0]
        self.assertEqual((row["reason_code"], row["error"]), ("no_results", batch_model.failure_reason("no_results")))

    def test_the_first_publish_is_saved_at_once(self):
        """QA F7: the rows reach disk before the first child starts."""
        order = []
        with mock.patch.object(_acq().jobs, "save_now", side_effect=lambda job_id: order.append(("save", job_id))), \
                mock.patch.object(_acq(), "_acq_start_download_job",
                                  side_effect=lambda payload: order.append("child") or "1" * 32), \
                mock.patch.object(_acq(), "_wait_for_child_job", return_value=None), \
                mock.patch.object(_acq(), "_invalidate_lib_cache"), \
                mock.patch.object(_acq(), "_save_acq_download_all_last"), \
                mock.patch.object(_acq().job_contract, "enter"):
            _acq().run_download_batch([_entry("a", "A", 0, 9)], method="slskd", skipped=0, label="t",
                                      job_metadata={}, job_ref={"job_id": "b" * 32}, log=[],
                                      update_state=lambda **kw: None)
        self.assertEqual(order[:2], [("save", "b" * 32), "child"])

    def test_save_now_forces_the_jobs_record(self):
        from job_engine import JobStore
        store = JobStore(None)
        job = mock.Mock()
        store._jobs["j1"] = job
        store.save_now("j1")
        store.save_now("missing")
        job.save.assert_called_once_with(force=True)

    def test_failure_codes(self):
        acq = _acq()
        cases = [
            (acq.DownloadRefused("partly_present", "album 13 /music/x"), False, "partly_present"),
            (acq.job_contract.WorkflowBusyError("download-import-rg-x is already running (lock workflow:x)"),
             False, "already_downloading"),
            (RuntimeError("cancelled"), False, "cancelled"),
            (RuntimeError("anything"), True, "cancelled"),
            (RuntimeError("SLSKD could not find a usable candidate after 3 attempts"), False, "no_results"),
            (RuntimeError("SLSKD failed: HTTP 500; no direct-source fallback is available"), False,
             "provider_failed"),
            (RuntimeError("Downloaded audio did not fingerprint-verify as requested track(s)"), False,
             "verification_failed"),
            (acq.AudioInspectionIncomplete("x"), False, "import_failed"),
            (RuntimeError("SLSKD could not find a usable candidate after 2 failed candidate(s): No queued "
                          "Soulseek files found"), False, "no_results"),
            (RuntimeError("SLSKD import stopped after one candidate: x"), False, "import_failed"),
            # Round 12 N1: the real slskd messages (slskd_service).
            (RuntimeError("No Soulseek results for '112 Room 112'"), False, "no_results"),
            (RuntimeError("No remaining Soulseek candidates after previous failed attempts"), False, "no_results"),
            (RuntimeError("No audio files in Soulseek results"), False, "no_results"),
            # Round 12 N2: an import that went to Review did not fail.
            (RuntimeError("download 1/1 job failed: ERROR: Import stopped: queued for Review: files match "
                          "/downloads/112/Room 112 (Japan)"), False, "queued_for_review"),
            (RuntimeError("Release mismatch; Queued for Review without changing library files."), False,
             "queued_for_review"),
            (KeyError("x"), False, "download_failed"),
        ]
        for exc, cancelled, code in cases:
            with self.subTest(code=code):
                self.assertEqual(acq.download_failure_code(exc, cancelled), code)
                self.assertIn(code, batch_model.ACQUISITION_REASON_CODES)

    def test_the_real_no_results_message_reaches_the_job_state(self):
        """Round 12 N1, through the failure contract: the most common slskd
        failure reads as "no results", not "provider failed"."""
        states = []

        def run(log, cancel_event, update_state):
            raise RuntimeError("No Soulseek results for '112 Room 112'")
        with self.assertRaises(RuntimeError):
            _acq()._with_failure_contract(run)([], None, lambda **kw: states.append(kw))
        self.assertEqual(states[-1]["error_code"], "no_results")
        self.assertEqual(states[-1]["error_summary"], batch_model.failure_reason("no_results"))

    def test_a_review_row_carries_the_review_sentence(self):
        """Round 12 N3: the child failed with another code, but a Review
        entry exists: the row says it waits in Review, with no raw text."""
        from backend.job_service import ChildJobFailed
        exc = ChildJobFailed("download 1/1 job failed: ERROR: Import stopped: files match /downloads/112/Room")
        own = mock.Mock()
        child = mock.Mock(state={"error_code": "verification_failed"})
        with mock.patch.object(_acq().jobs, "get", side_effect=lambda job_id: own if job_id == "b" * 32 else child):
            result, _ = self._run([_entry("a", "A", 0, 9)], [exc], review={"id": "rv1"})
        row = result["batch"]["items"][0]
        sentence = batch_model.failure_reason("queued_for_review")
        self.assertEqual((row["outcome"], row["reason_code"], row["error"]), ("review", "queued_for_review", sentence))
        self.assertEqual(result["failures"][0]["error"], sentence)
        self.assertNotIn("/downloads", json.dumps(row))

    def test_a_review_result_is_its_own_outcome(self):
        """Round 12 N2/N4: a child that handed its request to Review is not
        "already in your library"."""
        result, _ = self._run([_entry("a", "A", 13, 9)], [{"imported": False, "already_complete": False,
                                                           "queued_for_review": True}])
        row = result["batch"]["items"][0]
        self.assertEqual((row["outcome"], row["reason_code"]), ("review", "queued_for_review"))

    def test_no_exception_text_reaches_the_library_or_batch_error(self):
        """Round 12 N6 / security S2: the row's library.error and the
        persisted batch error are fixed sentences; the detail is only logged."""
        secret = "boom at /music/112 apikey=SEKRET123"
        result, _ = self._run([_entry("a", "A", 13, 9)],
                              [{"imported": True, "existing_album_id": 13}], completeness={13: RuntimeError(secret)},
                              album_rows={13: {"id": 13}})
        row = result["batch"]["items"][0]
        self.assertTrue(row["library"]["error"])
        self.assertNotIn("SEKRET", json.dumps(row))
        self.assertNotIn("/music", row["library"]["error"])
        records = []
        real = _acq()._acq_download_all_record
        with mock.patch.object(_acq(), "_acq_download_all_record",
                               side_effect=lambda *a, **kw: records.append(kw) or real(*a, **kw)), \
                mock.patch.object(_acq(), "_acq_classify_result", side_effect=RuntimeError(secret)), \
                mock.patch.object(_acq(), "_acq_child_failure", side_effect=RuntimeError(secret)):
            crashed, _ = self._run([_entry("a", "A", 0, 9)], [{"imported": True}])
        self.assertIsInstance(crashed, RuntimeError)
        failed = [r for r in records if r.get("status") == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn(failed[0]["error"], batch_model.REASON_SENTENCES.values())
        self.assertNotIn("SEKRET", failed[0]["error"])

    def test_no_download_ending_reads_as_a_plain_success(self):
        """#890 QA F6: ok false always carries outcome failed, a canonical
        reason_code and the job's error_code; a staged or not-imported
        result carries imported false and a reason code; only a real import
        has an empty reason."""
        cases = [
            ({"ok": False, "error": "review_handoff_failed", "queued_for_review": False}, "failed",
             "review_unavailable"),
            ({"ok": False, "error": "recovery_carrier_unreadable", "retryable": True}, "failed", "recovery_unreadable"),
            ({"ok": False, "error": "something new"}, "failed", "download_failed"),
            ({"imported": False, "staged_for_slot_gate": True}, "staged", "staged_for_slot_gate"),
            ({"imported": False}, "not_imported", "not_imported"),
            ({"files": 3}, "not_imported", "not_imported"),
            ({"imported": False, "queued_for_review": True}, "review", "queued_for_review"),
            ({"imported": True, "already_complete": True}, "already_complete", "already_complete"),
            ({"imported": True, "import_result": {}}, "imported", ""),
        ]
        for result, outcome, code in cases:
            with self.subTest(result=result):
                states = []
                out = _acq()._with_failure_contract(lambda log, c, u, r=dict(result): r)(
                    [], None, lambda **kw: states.append(kw))
                self.assertEqual((out["outcome"], out["reason_code"]), (outcome, code))
                self.assertIn(code or "already_present", batch_model.ACQUISITION_REASON_CODES)
                if outcome not in ("imported", "already_complete"):
                    self.assertIs(out["imported"], False)
                if out.get("ok") is False:
                    self.assertEqual(states[-1]["error_code"], code)
                else:
                    self.assertEqual(states, [])

    def test_every_golden_download_ending_carries_its_outcome(self):
        """#890 QA F6 over every recorded download scenario."""
        golden = json.loads((Path(__file__).parent / "fixtures" / "album_download_golden.json")
                            .read_text(encoding="utf-8"))
        seen = 0
        for name, trace in golden.items():
            for entry in trace.get("outcomes") or []:
                result = entry.get("result") if isinstance(entry, dict) else None
                if not isinstance(result, dict) or "aldir" not in result and "ok" not in result:
                    continue
                seen += 1
                with self.subTest(name=name):
                    self.assertIn(result.get("outcome"), ("failed", "review", "already_complete", "staged",
                                                          "not_imported", "imported"))
                    if result.get("ok") is False or not result.get("imported"):
                        self.assertTrue(result.get("reason_code"))
                        self.assertIn(result["reason_code"], batch_model.ACQUISITION_REASON_CODES)
        self.assertGreater(seen, 10)

    def test_an_interrupted_row_has_a_plain_reason(self):
        batch = batch_model.new_batch([_entry("a", "A", 0, 9)], method="slskd")
        view = batch_model.present(batch, job_id="j1", job_status="recovery_required")
        row = view["items"][0]
        self.assertEqual((row["reason_code"], row["error"]), ("interrupted", batch_model.failure_reason("interrupted")))


class EveryEmittedReasonCodeIsCanonicalTests(unittest.TestCase):
    """#889 review round 11: one canonical tuple of every reason/error code
    the acquisition backend emits, each with a plain sentence; the #890
    frontend's REASON map has a drift test against the same tuple."""

    def _literals(self):
        import ast
        found = set()
        sources = {"backend/acquisition_service.py": None, "backend/acquisition_batch.py": None,
                   "routes_acquisition.py": None}
        for rel in sources:
            tree = ast.parse((base.REPO_ROOT / rel).read_text(encoding="utf-8")
                             if hasattr(base, "REPO_ROOT") else Path(rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    name = getattr(node.func, "id", "") or getattr(node.func, "attr", "")
                    for kw in node.keywords:
                        if kw.arg in ("reason_code", "error_code") and isinstance(kw.value, ast.Constant):
                            found.add((rel, kw.value.value))
                        if (name == "dict" and kw.arg == "reason" and isinstance(kw.value, ast.Constant)):
                            found.add((rel, kw.value.value))
                    args = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
                    if name in ("DownloadRefused", "skip", "failure_reason") and args:
                        found.add((rel, args[0]))
                    if name == "refuse" and len(args) >= 1:
                        found.add((rel, args[-1]))
                if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) \
                        and isinstance(node.value.value, str):
                    found.add((rel, node.value.value))
                if isinstance(node, ast.Dict):
                    for k, v in zip(node.keys, node.values):
                        if isinstance(k, ast.Constant) and k.value in ("reason_code", "reason", "error_code") \
                                and isinstance(v, ast.Constant) and isinstance(v.value, str):
                            found.add((rel, v.value))
        return found

    def test_every_literal_code_is_canonical(self):
        codes = set(batch_model.ACQUISITION_REASON_CODES) | {""}
        snake = __import__("re").compile(r"^[a-z]+(?:_[a-z]+)+$")
        # Only the snake_case returns/arguments are codes (other returns are
        # labels, paths and such that the scan also sees).
        unknown = sorted((rel, c) for rel, c in self._literals() if snake.match(c or "x") and c not in codes
                         and c not in _NOT_REASON_CODES)
        self.assertEqual(unknown, [])

    def test_dynamic_codes_are_canonical(self):
        acq = _acq()
        self.assertTrue(set(acq._LIBRARY_SKIP_CODES.values()) <= set(batch_model.ACQUISITION_REASON_CODES))
        self.assertTrue(set(acq._LIBRARY_SKIP_CODES) <= set(batch_model.ACQUISITION_REASON_CODES))
        self.assertTrue(set(batch_model.TRANSIENT_SKIP_REASONS) <= set(batch_model.ACQUISITION_REASON_CODES))
        self.assertIn(acq.CHILD_OUTCOME_UNKNOWN, batch_model.ACQUISITION_REASON_CODES)
        for reason in ("identity_missing", "library_unavailable", "library_ambiguous", "tracks_unreadable",
                       "already_present"):  # every acq_retry_library_state reason
            self.assertIn(reason, batch_model.ACQUISITION_REASON_CODES)

    def test_every_code_has_a_plain_sentence(self):
        for code, sentence in batch_model.REASON_SENTENCES.items():
            self.assertTrue(sentence.endswith("."), code)
            for raw in ("/", "\\", "workflow:", "Traceback", "ERROR:"):
                self.assertNotIn(raw, sentence, code)

    def test_emitters_refuse_an_unknown_code(self):
        with self.assertRaises(ValueError):
            _acq().DownloadRefused("made_up_code")
        item = batch_model.new_batch([_entry("a", "A", 0, 9)], method="slskd")["items"][0]
        with self.assertRaises(ValueError):
            batch_model.finish(item, "failed", reason_code="made_up_code")


#: snake_case literals the scan sees that are not reason codes.
_NOT_REASON_CODES = {"no_result"}  # _download_identity_deferral: internal fingerprint deferral, never emitted


class LidarrSearchUnderTheLibraryLockTests(unittest.TestCase):
    """#889 review round 11 (F8): Search Lidarr reads the library under the
    album's release-group lock before it sends anything to Lidarr."""

    RG = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

    def _search(self, state, record=None):
        acq = _acq()
        sent, held = [], []
        key = acq.job_contract.workflow_key(acq.DOWNLOAD_RG_WORKFLOW + self.RG)

        def library(mbid, rgid, recorded=0):
            held.append(key in [r["key"] for r in acq.job_contract.resource_locks().held()])
            if isinstance(state, Exception):
                raise state
            return state
        with mock.patch.object(acq, "acq_retry_library_state", side_effect=library):
            body, status = acq.lidarr_album_search(
                [5], lambda album_id: record if record is not None else {"foreignAlbumId": self.RG},
                lambda ids: sent.append(ids) or {"id": 77, "status": "queued"})
        return body, status, sent, held

    def _state(self, action, reason="", album_id=0):
        return {"action": action, "reason": reason, "album_id": album_id, "local": None, "expected": None}

    def setUp(self):
        from backend.resource_locks import ResourceLocks, set_locks
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        set_locks(ResourceLocks(Path(tmp.name) / "locks"))
        self.addCleanup(set_locks, None)

    def test_a_complete_album_is_not_sent(self):
        body, status, sent, held = self._search(self._state("skip", "already_present", 21))
        self.assertEqual((status, body["ok"], sent, held), (200, True, [], [True]))
        self.assertEqual(body["skipped"][0]["reason_code"], "already_complete")

    def test_an_unreadable_library_is_refused(self):
        body, status, sent, held = self._search(self._state("skip", "library_unavailable"))
        self.assertEqual((status, body["ok"], body["reason_code"], sent, held),
                         (409, False, "library_unavailable", [], [True]))
        self.assertEqual(body["error"], _acq().acquisition_batch.failure_reason("library_unavailable"))

    def test_a_partly_present_album_is_refused(self):
        body, status, sent, _ = self._search(self._state("queue", "", 21))
        self.assertEqual((status, body["reason_code"], sent), (409, "partly_present", []))

    def test_an_album_without_a_release_group_is_refused(self):
        body, status, sent, held = self._search(self._state("queue"), record={"foreignAlbumId": ""})
        self.assertEqual((status, body["reason_code"], sent, held), (409, "identity_unproven", [], []))

    def test_an_album_being_downloaded_is_refused(self):
        acq = _acq()
        with acq.job_contract.held(acq.DOWNLOAD_RG_WORKFLOW + self.RG):
            body, status, sent, held = self._search(self._state("queue"))
        self.assertEqual((status, body["reason_code"], sent, held), (409, "already_downloading", [], []))

    def test_a_missing_album_is_sent_under_the_lock(self):
        body, status, sent, held = self._search(self._state("queue"))
        self.assertEqual((status, body["ok"], body["command_id"], sent, held), (200, True, 77, [[5]], [True]))

    def _two(self, fetch=None, send_answer=None):
        """Search albums 5 (self.RG) and 6 (OTHER); returns body, status, sent."""
        acq = _acq()
        records = {5: {"foreignAlbumId": self.RG}, 6: {"foreignAlbumId": self.OTHER}}
        sent = []
        with mock.patch.object(acq, "acq_retry_library_state", return_value=self._state("queue")):
            body, status = acq.lidarr_album_search(
                [5, 6], fetch or (lambda album_id: records[album_id]),
                lambda ids: sent.append(ids) or (send_answer if send_answer is not None
                                                 else {"id": 77, "status": "queued"}))
        return body, status, sent

    OTHER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    def test_a_busy_group_skips_only_its_album(self):
        """Security S4: another download holds album 5's group; album 6 is
        still searched."""
        acq = _acq()
        with acq.job_contract.held(acq.DOWNLOAD_RG_WORKFLOW + self.RG,
                                   keys=[acq.job_contract.workflow_key(acq.DOWNLOAD_RG_WORKFLOW + self.RG)]):
            body, status, sent = self._two()
        self.assertEqual((status, body["ok"], sent, body["searched"]), (200, True, [[6]], [6]))
        self.assertEqual([(r["album_id"], r["reason_code"]) for r in body["skipped"]], [(5, "already_downloading")])

    def test_an_album_lidarr_cannot_return_is_skipped(self):
        """Security S4: one failed album lookup skips that album only, and
        its error text never reaches the answer."""
        def fetch(album_id):
            if album_id == 5:
                raise RuntimeError("Lidarr 404 at http://lidarr:8686/api/v1/album/5?apikey=SEKRET")
            return {"foreignAlbumId": self.OTHER}
        body, status, sent = self._two(fetch=fetch)
        self.assertEqual((status, sent), (200, [[6]]))
        self.assertEqual([(r["album_id"], r["reason_code"]) for r in body["skipped"]], [(5, "lidarr_unavailable")])
        self.assertNotIn("SEKRET", json.dumps(body))
        self.assertNotIn("lidarr:8686", json.dumps(body))

    def _fresh_locks(self):
        from backend.resource_locks import ResourceLocks, set_locks
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        registry = ResourceLocks(Path(tmp.name) / "locks")
        set_locks(registry)
        return registry

    def test_only_well_formed_command_fields_reach_the_client(self):
        for answer in ({"id": "7; drop", "status": "<b>queued</b>" * 10}, {"id": True, "status": 5}, ["x"], None):
            with self.subTest(answer=answer):
                self._fresh_locks()
                body, status, _ = self._two(send_answer=answer if answer is not None else "")
                self.assertEqual((status, body["command_id"], body["status"]), (200, None, "queued"))
        self._fresh_locks()
        body, _, _ = self._two(send_answer={"id": 12, "status": "started"})
        self.assertEqual((body["command_id"], body["status"]), (12, "started"))

    def test_each_search_owns_its_claims_and_a_claimed_group_is_skipped(self):
        """Round 13 K1/K2: a search owns its claims; a group any search
        already claimed is skipped (already_downloading) and the claim is
        left exactly as it was, not extended."""
        acq = _acq()
        body, status, sent = self._search(self._state("queue"))[:3]
        first = acq.job_contract.resource_locks().active_claim(acq.release_group_claim_key(self.RG))
        self.assertTrue(first["owner"].startswith(acq.LIDARR_SEARCH_CLAIM_OWNER + ":"))
        self.assertEqual(first["data"], {"lidarr_album_ids": [5], "command_id": 77})
        body, status, sent = self._search(self._state("queue"))[:3]
        self.assertEqual((status, sent, body["reason_code"]), (409, [], "already_downloading"))
        again = acq.job_contract.resource_locks().active_claim(acq.release_group_claim_key(self.RG))
        self.assertEqual((again["owner"], again["expires_at"]), (first["owner"], first["expires_at"]))

    def test_a_failed_send_releases_its_claims_only_when_lidarr_did_not_take_it(self):
        """Round 13 K1: HTTP 4xx or no connection -> this search's claims go;
        a timeout, 5xx or unknown error keeps them (Lidarr may have the
        command). Another search's claim is never touched."""
        import socket
        import urllib.error
        acq = _acq()
        not_taken = [urllib.error.HTTPError("http://lidarr/api/v1/command", 400, "bad", {}, None),
                     urllib.error.URLError(ConnectionRefusedError("refused")),
                     urllib.error.URLError(socket.gaierror("no host"))]
        maybe_taken = [TimeoutError("read timed out"),
                       urllib.error.HTTPError("http://lidarr/api/v1/command", 500, "oops", {}, None),
                       RuntimeError("anything"), ValueError("bad json")]
        for exc in not_taken + maybe_taken:
            with self.subTest(exc=type(exc).__name__):
                registry = self._fresh_locks()
                registry.claim(acq.release_group_claim_key(self.RG), "someone-else", ttl=60, reason="other")

                def send(ids, exc=exc):
                    raise exc
                with mock.patch.object(acq, "acq_retry_library_state", return_value=self._state("queue")), \
                        self.assertRaises(type(exc)):
                    acq.lidarr_album_search([5, 6], lambda a: {"foreignAlbumId": {5: self.RG, 6: self.OTHER}[a]},
                                            send)
                mine = registry.active_claim(acq.release_group_claim_key(self.OTHER))
                self.assertEqual(mine is None, exc in not_taken)
                self.assertEqual(registry.active_claim(acq.release_group_claim_key(self.RG))["owner"],
                                 "someone-else")

    def test_a_failure_while_claiming_releases_exactly_what_was_claimed(self):
        acq = _acq()
        registry = self._fresh_locks()
        real = registry.claim
        calls = []

        def claim(key, owner, **kw):
            calls.append(key)
            if len(calls) == 2:
                raise OSError("disk full")
            return real(key, owner, **kw)
        sent = []
        with mock.patch.object(registry, "claim", side_effect=claim), \
                mock.patch.object(acq, "acq_retry_library_state", return_value=self._state("queue")), \
                self.assertRaises(OSError):
            acq.lidarr_album_search([5, 6], lambda a: {"foreignAlbumId": {5: self.RG, 6: self.OTHER}[a]},
                                    lambda ids: sent.append(ids))
        self.assertEqual(sent, [])
        self.assertEqual(registry.active_claims("rg:"), [])

    def test_a_sent_search_claims_the_release_group(self):
        """#889 round 12 N8: Lidarr grabs asynchronously, so the group stays
        claimed after the search returns; a failed send leaves no claim."""
        acq = _acq()
        body, status, sent = self._search(self._state("queue"))[:3]
        claim = acq.release_group_claim(self.RG)
        self.assertEqual((claim or {}).get("reason"), "lidarr_search_pending")
        # The command-id re-claim extends it but keeps its start (round 14, R4).
        self.assertAlmostEqual(claim["expires_at"] - claim["claimed_at"], acq.LIDARR_SEARCH_CLAIM_SECONDS, delta=5)

        import urllib.error

        def fail(ids):
            raise urllib.error.HTTPError("http://lidarr/api/v1/command", 400, "bad", {}, None)
        with mock.patch.object(acq, "acq_retry_library_state", return_value=self._state("queue")), \
                self.assertRaises(urllib.error.HTTPError):
            acq.lidarr_album_search([6], lambda a: {"foreignAlbumId": self.OTHER}, fail)
        self.assertIsNone(acq.release_group_claim(self.OTHER))

    def test_the_route_validates_album_ids(self):
        """Security S1: each album once, no booleans, at most 100."""
        import app as app_module
        import routes_lidarr
        calls = []

        def lidarr(path, **kw):
            calls.append((path, kw.get("method", "GET")))
            return {"foreignAlbumId": self.RG} if path.startswith("/api/v1/album/") else {"id": 1}

        def post(ids):
            calls.clear()
            with mock.patch.object(routes_lidarr, "_lidarr_request_json", side_effect=lidarr), \
                    mock.patch.object(_acq(), "acq_retry_library_state", return_value=self._state("queue")), \
                    app_module.app.test_request_context("/api/lidarr/command", method="POST",
                                                        json={"name": "AlbumSearch", "albumIds": ids}):
                resp, status = routes_lidarr.lidarr_command()
            return resp.get_json(), status
        self._fresh_locks()
        body, status = post([5, 5, "5"])
        self.assertEqual(status, 200)
        self.assertEqual(calls, [("/api/v1/album/5", "GET"), ("/api/v1/command", "POST")])
        self.assertEqual(body["searched"], [5])
        _, status = post(list(range(1, 102)))
        self.assertEqual((status, calls), (400, []))
        self._fresh_locks()
        _, status = post(list(range(1, 101)) * 2)  # 100 distinct after de-duplication
        self.assertEqual(status, 200)
        # Round 13 C6: anything but a positive int or an ASCII digit string
        # refuses the whole request, before Lidarr is called.
        for bad in ("5", [True], [5, 3.7], [float("inf")], ["1e3"], ["-5"], [0], ["9" * 5000],
                    [chr(0xFF11)], [[5]], list(range(1, 1002))):
            with self.subTest(bad=str(bad)[:30]):
                _, status = post(bad)
                self.assertEqual((status, calls), (400, []))

    def _lidarr_answers(self, *, command="completed", queue=(), history=(), total=None, history_total=None,
                        queue_rows=None, history_rows=None):
        """A fake Lidarr for the claim check: command status, queue album ids,
        history (seconds-ago, eventType, albumId[, downloadId]) newest first;
        ``*_rows`` replace the generated rows verbatim."""
        import datetime
        calls = []

        def get(path, params, timeout=None):
            calls.append(path)
            if path.startswith("/api/v1/command/"):
                return {"status": command}
            if path == "/api/v1/queue":
                rows = [{"albumId": a} for a in queue] if queue_rows is None else queue_rows
                return {"records": rows, "totalRecords": len(rows) if total is None else total}
            rows = [dict({"date": datetime.datetime.fromtimestamp(time.time() - h[0], datetime.timezone.utc)
                          .isoformat().replace("+00:00", "Z"), "eventType": h[1], "albumId": h[2]},
                         **({"downloadId": h[3]} if len(h) > 3 else {})) for h in history] \
                if history_rows is None else history_rows
            return {"records": rows, "totalRecords": len(rows) if history_total is None else history_total}
        return get, calls

    def _claim(self, **data):
        return {"key": "rg:" + self.RG, "owner": _acq().LIDARR_SEARCH_CLAIM_OWNER + ":abc", "reason": "r",
                "claimed_at": time.time() - 600, "expires_at": time.time() + 600,
                "data": dict({"lidarr_album_ids": [5], "command_id": 77}, **data)}

    def test_lidarr_shows_when_a_search_is_over(self):
        """Round 13 K4: the claim ends once Lidarr's command finished, the
        album is not in the queue, and no grab since the claim is still
        waiting for an import or a failure. Unknown is never "over"."""
        acq = _acq()
        cases = [
            ("search found nothing", {}, {}, True),
            ("grabbed then imported", {"history": [(60, "downloadImported", 5), (300, "grabbed", 5)]}, {}, True),
            ("grabbed then failed", {"history": [(60, "downloadFailed", 5), (300, "grabbed", 5)]}, {}, True),
            ("other album grabbed", {"history": [(60, "grabbed", 9)]}, {}, True),
            ("command still running", {"command": "started"}, {}, False),
            ("album in the queue", {"queue": [5]}, {}, False),
            ("queue not fully read", {"total": 5000}, {}, False),
            ("grabbed, not imported yet", {"history": [(60, "grabbed", 5)]}, {}, False),
            ("imported before the claim, grabbed after", {"history": [(60, "grabbed", 5), (5000, "downloadImported", 5)]},
             {}, False),
            ("history page does not reach the claim", {"history": [(10, "grabbed", 9)], "history_total": 999}, {},
             False),
            ("no command id", {}, {"command_id": None}, False),
            # Round 14, R1: every grab needs its own later ending.
            ("two grabs, one imported", {"history": [(60, "downloadImported", 5, "d1"), (200, "grabbed", 5, "d2"),
                                                      (300, "grabbed", 5, "d1")]}, {}, False),
            ("two grabs, one ending, no ids", {"history": [(60, "downloadImported", 5), (200, "grabbed", 5),
                                                            (300, "grabbed", 5)]}, {}, False),
            ("an id-less ending does not end a grab with an id (N2)",
             {"history": [(60, "trackFileImported", 5), (300, "grabbed", 5, "X")]}, {}, False),
            ("two grabs, both ended", {"history": [(50, "downloadFailed", 5, "d2"), (60, "downloadImported", 5, "d1"),
                                                    (200, "grabbed", 5, "d2"), (300, "grabbed", 5, "d1")]}, {}, True),
            # Round 14, R2/L2: anything malformed is "not over".
            ("non-dict queue row", {"queue_rows": ["x"]}, {}, False),
            ("queue row naming no album", {"queue_rows": [{"title": "x"}]}, {}, False),
            ("queue row nesting the album", {"queue_rows": [{"album": {"id": 5}}]}, {}, False),
            ("queue row of another album", {"queue_rows": [{"album": {"id": 9}}]}, {}, True),
            ("non-dict history row", {"history_rows": [None]}, {}, False),
            ("history row without an album", {"history_rows": [{"date": "2026-12-21T00:00:00Z",
                                                                "eventType": "grabbed"}]}, {}, False),
            ("history album id a string", {"history_rows": [{"date": "2026-12-21T00:00:00Z", "eventType": "x",
                                                             "albumId": "5"}]}, {}, False),
            ("history album id a bool", {"history_rows": [{"date": "2026-12-21T00:00:00Z", "eventType": "x",
                                                           "albumId": True}]}, {}, False),
            ("naive timestamp", {"history_rows": [{"date": "2099-01-01T00:00:00", "eventType": "grabbed",
                                                   "albumId": 9}]}, {}, False),
            ("queue total a bool", {"total": True}, {}, False),
            ("queue total negative", {"total": -1}, {}, False),
            ("history total a string", {"history_total": "0"}, {}, False),
            ("history total negative", {"history_total": -1}, {}, False),
            ("claimed_at missing", {}, {}, False),
        ]
        for name, answers, data, over in cases:
            with self.subTest(name), mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), \
                    mock.patch.object(acq, "LIDARR_KEY", "k"):
                acq._claim_checks.clear()
                get, _ = self._lidarr_answers(**answers)
                claim = self._claim(**data)
                if name == "claimed_at missing":
                    del claim["claimed_at"]
                with mock.patch.object(acq, "_lidarr_get", side_effect=get):
                    self.assertEqual(acq._lidarr_search_over(claim), over)
        self.assertIsNone(acq._lidarr_time("2026-12-21T00:00:00"))
        self.assertIsNotNone(acq._lidarr_time("2026-12-21T00:00:00Z"))

    def _many_claims(self, n, command_ids=None):
        acq = _acq()
        acq._claim_checks.clear()
        self.addCleanup(acq._claim_checks.clear)
        if hasattr(acq, "_lidarr_lists_seconds"):  # round 17: no measurement carried between tests
            acq._lidarr_lists_seconds = None
            self.addCleanup(setattr, acq, "_lidarr_lists_seconds", None)
        registry = self._fresh_locks()
        for i in range(n):
            group = f"{i:08d}-0000-4000-8000-000000000000"
            registry.claim(acq.release_group_claim_key(group), f"{acq.LIDARR_SEARCH_CLAIM_OWNER}:{i}", ttl=600,
                           reason="lidarr_search_pending",
                           data={"lidarr_album_ids": [100 + i],
                                 "command_id": command_ids[i] if command_ids else 1000 + i})
        return acq, registry

    def test_a_hung_lidarr_costs_one_attempt_per_pass(self):
        """Round 14, T1/L1: N claims against a Lidarr that never answers make
        one single-attempt request per pass, keep every claim, and the next
        pass within a minute does not call Lidarr at all."""
        import contextlib
        acq, registry = self._many_claims(25)
        calls = []

        @contextlib.contextmanager
        def opened(provider, req, *, timeout=None, max_attempts=None, **kw):
            calls.append((provider, timeout, max_attempts))
            raise TimeoutError("timed out")
            yield
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"), \
                mock.patch.object(acq.provider_boundary, "opened", side_effect=opened):
            self.assertEqual(acq.settle_lidarr_search_claims(), 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "lidarr")
            self.assertEqual(calls[0][2], 1)
            self.assertLessEqual(calls[0][1], acq.LIDARR_CHECK_PASS_SECONDS)
            self.assertEqual(acq.settle_lidarr_search_claims(), 0)
            self.assertEqual(len(calls), 1)  # Lidarr was just down: no call
            self.assertIsNotNone(acq.release_group_claim("00000003-0000-4000-8000-000000000000"))
            self.assertEqual(len(calls), 1)
        self.assertEqual(len(registry.active_claims("rg:")), 25)

    def test_settle_keeps_its_deadline_and_reads_each_answer_once(self):
        """Round 14, T1: a slow Lidarr cannot hold the Find Music build past
        the pass deadline; within a pass the queue and history are read once
        and a command once per id."""
        acq, registry = self._many_claims(40)
        get, calls = self._lidarr_answers(command="started")

        def slow(path, params, timeout=None):
            time.sleep(0.1)
            self.assertLessEqual(timeout, 0.5 + 0.01)
            return get(path, params)
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"), \
                mock.patch.object(acq, "_lidarr_get", side_effect=slow):
            started = time.monotonic()
            acq.settle_lidarr_search_claims(seconds=0.5)
            self.assertLess(time.monotonic() - started, 0.5 + 0.6)
        self.assertLess(len(calls), 40)
        self.assertEqual(len(registry.active_claims("rg:")), 40)

        acq, registry = self._many_claims(6, command_ids=[7] * 6)
        get, calls = self._lidarr_answers()
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"), \
                mock.patch.object(acq, "_lidarr_get", side_effect=get):
            self.assertEqual(acq.settle_lidarr_search_claims(), 6)
        self.assertEqual(sorted(calls), ["/api/v1/command/7", "/api/v1/history", "/api/v1/queue"])

    def test_no_claim_is_judged_on_a_queue_read_before_its_command(self):
        """Round 15, B1 (QA X1): claim B's search grabs right after the
        history is read and its command then reads completed. Every command
        is read before the queue and history, so B is judged on its earlier
        "started" answer and kept; A, really over, is released."""
        import datetime
        acq, registry = self._many_claims(2, command_ids=[1, 2])
        state = {"b_grabbed": False}
        order = []

        def get(path, params, timeout=None):
            order.append(path)
            if path == "/api/v1/command/1":
                return {"status": "completed"}
            if path == "/api/v1/command/2":
                return {"status": "completed" if state["b_grabbed"] else "started"}
            if path == "/api/v1/queue":
                rows = [{"albumId": 101}] if state["b_grabbed"] else []
                return {"records": rows, "totalRecords": len(rows)}
            rows = [{"date": datetime.datetime.now(datetime.timezone.utc).isoformat(), "eventType": "grabbed",
                     "albumId": 101, "downloadId": "X"}] if state["b_grabbed"] else []
            state["b_grabbed"] = True  # B grabs right after this read
            return {"records": rows, "totalRecords": len(rows)}
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"), \
                mock.patch.object(acq, "_lidarr_get", side_effect=get):
            self.assertEqual(acq.settle_lidarr_search_claims(), 1)
        self.assertEqual(sorted(order[:2]), ["/api/v1/command/1", "/api/v1/command/2"])
        left = [c["data"]["command_id"] for c in registry.active_claims("rg:")]
        self.assertEqual(left, [2])

    def test_every_pass_makes_progress_against_a_busy_lidarr(self):
        """Round 16, S1 / QA B2: finished searches against a Lidarr that
        takes ``delay`` per request. Each pass reads only as many commands as
        leave time for the queue and history, judges those, and the next
        pass starts with the claims tried least recently: every pass frees
        some, stays within its budget, and all are freed in the end. In
        every pass each judged claim's command is read before the queue and
        history (B1). A virtual clock keeps the 500-claim cases fast."""
        full = _acq().LIDARR_CHECK_PASS_SECONDS
        cases = [(12, 0.15, 1.0), (500, 0.02, full), (500, 0.4, full)]  # security S1, QA ST, QA S2
        for n, delay, seconds in cases:
            with self.subTest(n=n, delay=delay):
                acq, registry = self._many_claims(n)
                tried = getattr(acq, "_claim_tried", {})
                tried.clear()
                self.addCleanup(tried.clear)
                get, calls = self._lidarr_answers()
                clock = {"t": time.monotonic()}

                def slow(path, params, timeout=None):
                    clock["t"] += delay
                    return get(path, params)
                per_pass = []
                with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), \
                        mock.patch.object(acq, "LIDARR_KEY", "k"), \
                        mock.patch.object(acq, "_lidarr_get", side_effect=slow), \
                        mock.patch.object(acq.time, "monotonic", side_effect=lambda: clock["t"]):
                    for _ in range(40):
                        if not registry.active_claims("rg:"):
                            break
                        del calls[:]
                        began = clock["t"]
                        per_pass.append(acq.settle_lidarr_search_claims(seconds=seconds))
                        self.assertLessEqual(clock["t"] - began, seconds + 0.5)
                        self.assertIn("/api/v1/queue", calls)
                        first_list = min(calls.index("/api/v1/queue"), calls.index("/api/v1/history"))
                        self.assertTrue(all(c.startswith("/api/v1/command/") for c in calls[:first_list]))
                        self.assertFalse(any(c.startswith("/api/v1/command/") for c in calls[first_list:]))
                self.assertTrue(all(r > 0 for r in per_pass), per_pass)
                self.assertEqual(sum(per_pass), n, per_pass)
                self.assertEqual(registry.active_claims("rg:"), [])

    def test_slow_lists_are_not_starved_by_fast_commands(self):
        """Round 17, security S1b / QA B3: a command read starts only while
        the time left covers it plus the queue and history reads (as long as
        they took last pass, with headroom; half the budget before), and the
        first due claim always reaches evaluation. Latencies per request
        (command, queue, history), on a virtual clock where a request that
        outlasts its timeout times out, as urlopen would: every pass frees
        some claims, stays within its budget, never trips the breaker, and
        reads commands before the lists (B1)."""
        cases = [  # (claims, command s, queue s, history s, budget s, list time remembered from before)
            (5, 1.5, 1.5, 1.5, 10.0, None),  # QA (a) uniform 1.5 s
            (2, 3.0, 3.0, 3.0, 10.0, None),  # QA (b) uniform 3 s
            (500, 0.05, 1.0, 2.0, 10.0, None),  # QA (c) slow lists
            (40, 0.1, 0.8, 0.8, 3.0, None),  # security S1b
            (500, 0.05, 1.0, 2.0, 10.0, 0.5),  # QA UN2: Lidarr got slower than last measured
            # Round 18 (S1c): lists that need most of the budget. The first
            # pass may run out of time on the half-budget default; the next
            # ones must not repeat it.
            (40, 0.03, 1.2, 1.2, 3.0, "first"),  # security BAND80
            (500, 0.05, 4.0, 4.0, 10.0, "first"),  # QA SL1
        ]
        for n, cmd, queue, history, seconds, stale in cases:
            with self.subTest(n=n, command=cmd, queue=queue, history=history, stale=stale):
                acq, registry = self._many_claims(n)
                acq._lidarr_lists_seconds = stale if isinstance(stale, float) else None
                tried = getattr(acq, "_claim_tried", {})
                tried.clear()
                self.addCleanup(tried.clear)
                get, calls = self._lidarr_answers()
                clock = {"t": time.monotonic()}

                def slow(path, params, timeout=None, cmd=cmd, queue=queue, history=history):
                    took = cmd if path.startswith("/api/v1/command/") else (
                        queue if path == "/api/v1/queue" else history)
                    if timeout is not None and took > timeout:
                        calls.append(path)
                        clock["t"] += timeout
                        raise TimeoutError("timed out")
                    clock["t"] += took
                    return get(path, params)
                per_pass = []
                with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), \
                        mock.patch.object(acq, "LIDARR_KEY", "k"), \
                        mock.patch.object(acq, "_lidarr_get", side_effect=slow), \
                        mock.patch.object(acq.time, "monotonic", side_effect=lambda: clock["t"]):
                    for _ in range(60):
                        if not registry.active_claims("rg:"):
                            break
                        del calls[:]
                        began = clock["t"]
                        per_pass.append(acq.settle_lidarr_search_claims(seconds=seconds))
                        self.assertLessEqual(clock["t"] - began, seconds + 0.5)
                        lists = [i for i, c in enumerate(calls) if not c.startswith("/api/v1/command/")]
                        self.assertTrue(lists, calls[:5])
                        self.assertFalse(any(c.startswith("/api/v1/command/") for c in calls[lists[0]:]))
                        if stale is not None and len(per_pass) == 1:
                            # One pass may run out of time on a stale or default
                            # estimate; the breaker it tripped lapses.
                            acq._claim_checks.clear()
                        self.assertNotIn(acq._LIDARR_DOWN, acq._claim_checks)
                progress = per_pass[1:] if stale is not None else per_pass
                self.assertTrue(all(r > 0 for r in progress), per_pass)
                self.assertEqual(sum(per_pass), n, per_pass)

    def test_a_search_still_running_is_left_out_of_the_pass(self):
        """Round 16 (QA's shortcut): a claim whose command is not finished
        cannot be over; it is cached as in progress and not judged, so the
        pass spends its time on the others."""
        acq, registry = self._many_claims(4, command_ids=[1, 2, 3, 4])
        get, calls = self._lidarr_answers()

        def answer(path, params, timeout=None):
            if path in ("/api/v1/command/1", "/api/v1/command/3"):
                calls.append(path)
                return {"status": "started"}
            return get(path, params)
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"), \
                mock.patch.object(acq, "_lidarr_get", side_effect=answer):
            self.assertEqual(acq.settle_lidarr_search_claims(), 2)
            self.assertEqual(sorted(c["data"]["command_id"] for c in registry.active_claims("rg:")), [1, 3])
            del calls[:]
            self.assertEqual(acq.settle_lidarr_search_claims(), 0)
        self.assertEqual(calls, [])  # cached for a minute, like any "in progress" answer

    def test_a_404_on_the_queue_trips_the_breaker(self):
        """Round 16, N1: only a missing command is exempt from the breaker."""
        import urllib.error
        acq, registry = self._many_claims(2)
        get, _ = self._lidarr_answers()

        def answer(path, params, timeout=None):
            if path == "/api/v1/queue":
                raise urllib.error.HTTPError("u", 404, "no", {}, None)
            return get(path, params)
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"), \
                mock.patch.object(acq, "_lidarr_get", side_effect=answer):
            self.assertEqual(acq.settle_lidarr_search_claims(), 0)
        self.assertIn(acq._LIDARR_DOWN, acq._claim_checks)
        self.assertEqual(len(registry.active_claims("rg:")), 2)

    def test_a_command_lidarr_no_longer_has_fails_only_its_claim(self):
        """Round 15, F3: a 404 for one command keeps that claim but neither
        stops the pass nor trips the breaker."""
        import urllib.error
        acq, registry = self._many_claims(3, command_ids=[1, 2, 3])
        get, calls = self._lidarr_answers()

        def answer(path, params, timeout=None):
            if path == "/api/v1/command/1":
                calls.append(path)
                raise urllib.error.HTTPError("u", 404, "gone", {}, None)
            return get(path, params)
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"), \
                mock.patch.object(acq, "_lidarr_get", side_effect=answer):
            self.assertEqual(acq.settle_lidarr_search_claims(), 2)
        self.assertEqual(calls.count("/api/v1/command/1"), 1)
        self.assertEqual([c["data"]["command_id"] for c in registry.active_claims("rg:")], [1])
        self.assertNotIn(acq._LIDARR_DOWN, acq._claim_checks)

    def test_a_search_makes_no_lidarr_check_under_its_locks(self):
        """Round 14, T1: an already claimed group is skipped from the claim
        file alone; no claim check runs while the group locks are held."""
        acq = _acq()
        acq._claim_checks.clear()
        self.addCleanup(acq._claim_checks.clear)
        registry = self._fresh_locks()
        registry.claim(acq.release_group_claim_key(self.RG), acq.LIDARR_SEARCH_CLAIM_OWNER + ":x", ttl=600,
                       reason="lidarr_search_pending", data={"lidarr_album_ids": [5], "command_id": 3})
        sent = []
        get, calls = self._lidarr_answers()
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"), \
                mock.patch.object(acq, "_lidarr_get", side_effect=get), \
                mock.patch.object(acq, "acq_retry_library_state", return_value=self._state("queue")):
            body, status = acq.lidarr_album_search([5], lambda a: {"foreignAlbumId": self.RG}, sent.append)
        self.assertEqual((status, sent, body["reason_code"], calls), (409, [], "already_downloading", []))

    def test_only_a_refusal_proves_lidarr_did_not_take_a_command(self):
        """Round 14, R3: 408, 429, 499 and 5xx may follow a command Lidarr
        took, so they keep the claims."""
        import urllib.error
        acq = _acq()
        for code in (400, 401, 403, 404, 405, 409, 413, 415, 422):
            self.assertTrue(acq._lidarr_send_not_accepted(urllib.error.HTTPError("u", code, "x", {}, None)), code)
        for code in (402, 408, 410, 429, 499, 500, 502, 503, 504):
            self.assertFalse(acq._lidarr_send_not_accepted(urllib.error.HTTPError("u", code, "x", {}, None)), code)

    def test_a_finished_search_frees_the_group_and_checks_are_cached(self):
        """Round 13 K4: a download's gate (via release_group_claim) releases a
        claim Lidarr shows is over; an in-progress answer is reused for a
        minute; an unreadable Lidarr keeps the claim."""
        acq = _acq()
        acq._claim_checks.clear()
        self.addCleanup(acq._claim_checks.clear)
        registry = self._fresh_locks()
        key = acq.release_group_claim_key(self.RG)
        owner = acq.LIDARR_SEARCH_CLAIM_OWNER + ":abc"
        registry.claim(key, owner, ttl=600, reason="lidarr_search_pending",
                       data={"lidarr_album_ids": [5], "command_id": 77})
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"):
            get, calls = self._lidarr_answers(queue=[5])
            with mock.patch.object(acq, "_lidarr_get", side_effect=get):
                self.assertIsNotNone(acq.release_group_claim(self.RG))
                n = len(calls)
                self.assertIsNotNone(acq.release_group_claim(self.RG))
                self.assertEqual(len(calls), n)  # cached
            acq._claim_checks.clear()
            with mock.patch.object(acq, "_lidarr_get", side_effect=OSError("down")):
                self.assertIsNotNone(acq.release_group_claim(self.RG))
            acq._claim_checks.clear()
            get, _ = self._lidarr_answers()
            with mock.patch.object(acq, "_lidarr_get", side_effect=get):
                self.assertIsNone(acq.release_group_claim(self.RG))
        self.assertIsNone(registry.active_claim(key))

    def test_the_find_music_build_settles_finished_searches(self):
        acq = _acq()
        acq._claim_checks.clear()
        self.addCleanup(acq._claim_checks.clear)
        registry = self._fresh_locks()
        registry.claim(acq.release_group_claim_key(self.RG), acq.LIDARR_SEARCH_CLAIM_OWNER + ":a", ttl=600,
                       reason="r", data={"lidarr_album_ids": [5], "command_id": 1})
        registry.claim(acq.release_group_claim_key(self.OTHER), acq.LIDARR_SEARCH_CLAIM_OWNER + ":b", ttl=600,
                       reason="r", data={"lidarr_album_ids": [6], "command_id": 2})
        with mock.patch.object(acq, "LIDARR_URL", "http://lidarr:8686"), mock.patch.object(acq, "LIDARR_KEY", "k"):
            get, _ = self._lidarr_answers(queue=[6])
            with mock.patch.object(acq, "_lidarr_get", side_effect=get):
                self.assertEqual(acq.settle_lidarr_search_claims(), 1)
        self.assertEqual([c["key"] for c in registry.active_claims("rg:")], [acq.release_group_claim_key(self.OTHER)])
        src = Path(acq.__file__).read_text(encoding="utf-8")
        build = src[src.index("def _build_acquisition_queue_payload("):]
        build = build[:build.index("\ndef ")]
        # Round 14, T1: after the UI shows the Lidarr phase, not before.
        self.assertLess(build.index('phase(phase="lidarr", current_task='), build.index("settle_lidarr_search_claims()"))

    def test_a_failed_album_lookup_logs_no_provider_text(self):
        """Round 13 C5: the warning names the error type and status only."""
        acq = _acq()

        def fetch(album_id):
            raise RuntimeError("Lidarr 404 at http://lidarr:8686/?apikey=SEKRET\r\nForged: line")
        with self.assertLogs(acq._app_logger.name, level="WARNING") as logs:
            acq.lidarr_album_search([5], fetch, lambda ids: None)
        text = "\n".join(logs.output)
        self.assertNotIn("SEKRET", text)
        self.assertNotIn("Forged", text)
        self.assertIn("RuntimeError", text)

    def test_route_errors_never_echo_exception_text(self):
        """Round 13 K6: only the known config message passes through; a busy
        workflow answers with the already_downloading sentence."""
        import routes_lidarr
        acq = _acq()
        msg, status = routes_lidarr._http_error_message(RuntimeError("boom at /music/x apikey=SEKRET"))
        self.assertNotIn("SEKRET", msg)
        self.assertEqual(status, 502)
        msg, status = routes_lidarr._http_error_message(acq.job_contract.WorkflowBusyError("lock workflow:x"))
        self.assertEqual((msg, status), (acq.acquisition_batch.failure_reason("already_downloading"), 409))
        with mock.patch.object(routes_lidarr, "LIDARR_KEY", ""):
            config = routes_lidarr._lidarr_config_error()
            self.assertEqual(routes_lidarr._http_error_message(RuntimeError(config)), (config, 503))

    def test_the_route_sends_nothing_when_refused(self):
        import app as app_module
        import routes_lidarr
        calls = []

        def lidarr(path, **kw):
            calls.append((path, kw.get("method", "GET")))
            return {"foreignAlbumId": self.RG} if path.startswith("/api/v1/album/") else {"id": 1}
        with mock.patch.object(routes_lidarr, "_lidarr_request_json", side_effect=lidarr), \
                mock.patch.object(_acq(), "acq_retry_library_state",
                                  return_value=self._state("skip", "library_unavailable")), \
                app_module.app.test_request_context("/api/lidarr/command", method="POST",
                                                    json={"name": "AlbumSearch", "albumIds": [5]}):
            resp, status = routes_lidarr.lidarr_command()
        self.assertEqual(status, 409)
        self.assertEqual(calls, [("/api/v1/album/5", "GET")])
        self.assertEqual(resp.get_json()["reason_code"], "library_unavailable")


class LegacyTotalsReconcileTests(_RunnerCase):
    """#889 review round 3: every selected row is counted once in the legacy
    totals (total == success + failed + skipped), and rows a pre-start check
    settled are rows of the new batch."""

    RG = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

    def _reconciles(self, result):
        self.assertEqual(result["total"], result["success"] + result["failed"] + result["skipped"], result)
        self.assertTrue(batch_model.reconciles(result["batch"]))

    def _row(self, key, rg=None):
        row = _entry(key, key, 0, 9)
        row["release_group_id"] = self.RG if rg is None else rg
        return row

    def test_a_one_row_retry_that_is_already_present_counts_one_skip(self):
        with mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict",
                               return_value=[{"id": 21}]):
            result, _ = self._run([self._row("a")], [], mode="retry_failed",
                                  completeness={21: _completeness(FOREVER, set(range(1, 10)))})
        self.assertEqual((result["total"], result["success"], result["failed"], result["skipped"]), (1, 0, 0, 1))
        self.assertEqual(result["batch"]["items"][0]["outcome"], "already_present")
        self._reconciles(result)

    def test_identity_missing_counts_one_skip(self):
        result, _ = self._run([self._row("a", rg="")], [], mode="retry_failed")
        self.assertEqual((result["total"], result["skipped"]), (1, 1))
        self._reconciles(result)

    def test_a_classification_error_counts_the_row_once(self):
        """#889 review round 4: success was counted before classification, so a
        raise there also counted the row as failed."""
        row = _entry("a", "A", 0, 9)
        row["payload"]["existing_album_id"] = "not-a-number"
        result, _ = self._run([row], [{"imported": True, "import_result": {"album_ids": []}}])
        self.assertEqual((result["total"], result["success"], result["failed"], result["skipped"]), (1, 0, 1, 0))
        self.assertEqual(result["batch"]["items"][0]["outcome"], "failed")
        self._reconciles(result)

    def test_rows_cancelled_before_start_are_skips(self):
        cancel = threading.Event()

        def first():
            cancel.set()
            return RuntimeError("cancelled")
        with mock.patch.object(_acq(), "_acq_download_all_record", return_value={}) as record:
            raised, _ = self._run([_entry("a", "A", 0, 9), _entry("b", "B", 0, 9)], [first], cancel=cancel)
        self.assertIsInstance(raised, RuntimeError)  # a cancelled batch raises; read the persisted totals
        result = record.call_args.args[2]
        self.assertEqual([i["outcome"] for i in result["batch"]["items"]], ["cancelled", "cancelled"])
        self.assertEqual((result["total"], result["success"], result["failed"], result["skipped"]), (2, 0, 1, 1))
        self._reconciles(result)

    def test_route_skips_are_rows_of_the_new_batch_and_logged(self):
        log = []
        entries = [self._row("a"), dict(self._row("b"), pre_skip={"reason": "already_downloading", "album_id": 0}),
                   dict(self._row("c"), pre_skip={"action": "skip", "reason": "already_present", "album_id": 31,
                                                  "local": 9, "expected": 9})]
        with mock.patch.object(_acq().beets_adapter, "find_albums_by_releasegroupid_strict", return_value=[]), \
                mock.patch.object(_acq(), "_acq_start_download_job", side_effect=lambda p: "1" * 32), \
                mock.patch.object(_acq(), "_wait_for_child_job",
                                  return_value={"imported": True, "import_result": {"album_ids": [21]}}), \
                mock.patch.object(_acq(), "_album_mb_completeness",
                                  return_value=_completeness(FOREVER, set(range(1, 10)))), \
                mock.patch.object(_acq(), "_acq_pending_review_for", return_value=None), \
                mock.patch.object(_acq(), "_invalidate_lib_cache"), \
                mock.patch.object(_acq(), "_save_acq_download_all_last"), \
                mock.patch.object(_acq().job_contract, "enter"):
            result = _acq().run_download_batch(entries, method="slskd", skipped=2, label="t", job_metadata={},
                                               job_ref={"job_id": "b" * 32}, log=log, mode="retry_failed",
                                               retry_of="f" * 32)
        batch = result["batch"]
        self.assertEqual([(i["key"], i["outcome"], i["reason_code"]) for i in batch["items"]],
                         [("a", "imported", ""), ("b", "skipped", "already_downloading"),
                          ("c", "already_present", "already_present")])
        self.assertEqual(batch["skipped_before_start"], 2)
        self.assertEqual((result["total"], result["success"], result["failed"], result["skipped"]), (3, 1, 0, 2))
        self._reconciles(result)
        self.assertTrue(any("SKIPPED before download (already_downloading)" in line for line in log), log)
        self.assertTrue(any("SKIPPED before download (already_present)" in line for line in log), log)


class PartialImportStaysInFindMusicTests(_RunnerCase):
    """#889 review round 3: only a verified complete album leaves Find Music."""

    def test_a_partial_import_is_not_marked_done(self):
        entries = [_entry("full", "Forever", 0, 9), _entry("part", "Part III", 0, 24)]
        ok = lambda aid: {"imported": True, "import_result": {"album_ids": [aid], "mb_albumid": ""}}
        with mock.patch.object(_acq(), "acquisition_queue_mark_done") as mark:
            result, _ = self._run(entries, [ok(11), ok(12)], completeness={
                11: _completeness(FOREVER, set(range(1, 10))),
                12: _completeness(PART_III, set(range(1, 11)))})
        self.assertEqual([i["outcome"] for i in result["batch"]["items"]], ["imported", "partial"])
        mark.assert_called_once_with(keys=["full"])

    def _install_list(self, keys):
        items = [{"key": k, "mbid": f"mbid-{k}", "sources": ["beets"], "local": {}} for k in keys]
        with _acq()._acq_queue_lock:
            _acq()._acq_queue.update(loaded=True, snapshot={"built_at": time.time(), "items": items,
                                                            "counts": _acq()._acq_queue_counts(items)})

    def _listed(self):
        return [r["key"] for r in _acq().acquisition_queue_snapshot()[0]["items"]]

    def test_a_list_rebuilt_while_a_later_row_runs_keeps_an_album_incomplete_again(self):
        """#889 review round 7: A completes and leaves the list at once. While
        B runs, one of A's tracks is deleted and the list is rebuilt, so A is
        listed again. The batch end must not remove A a second time."""
        entries = [_entry("a", "Forever", 0, 9), _entry("b", "Part III", 0, 24)]
        ok = lambda aid: {"imported": True, "import_result": {"album_ids": [aid], "mb_albumid": ""}}
        self._install_list(["a", "b"])
        seen = {}

        def b_runs_while_the_list_is_rebuilt():
            seen["after_a"] = self._listed()
            self._install_list(["a", "b"])  # A lost a track: the rebuild lists it again
            return ok(12)
        result, _ = self._run(entries, [ok(11), b_runs_while_the_list_is_rebuilt], completeness={
            11: _completeness(FOREVER, set(range(1, 10))),
            12: _completeness(PART_III, set(range(1, 11)))})
        self.assertEqual([i["outcome"] for i in result["batch"]["items"]], ["imported", "partial"])
        self.assertEqual(seen["after_a"], ["b"])  # A left the list when it was verified
        self.assertEqual(self._listed(), ["a", "b"])  # and the rebuilt list keeps it

    def test_the_child_wrapper_marks_done_only_a_verified_complete_album(self):
        entered = {"imported": True, "import_result": {"album_ids": [12], "mb_albumid": ""}}
        cases = ((_completeness(PART_III, set(range(1, 11))), False),       # partial
                 (RuntimeError("tracklist unavailable"), False),             # album only / unverified
                 (_completeness(FOREVER, set(range(1, 10))), True))          # complete
        for value, done in cases:
            with self.subTest(done=done), \
                    mock.patch.object(_acq(), "_album_mb_completeness",
                                      side_effect=value if isinstance(value, Exception) else None,
                                      return_value=None if isinstance(value, Exception) else value), \
                    mock.patch.object(_acq().beets_adapter, "get_album_strict", return_value={"id": 12}), \
                    mock.patch.object(_acq(), "acquisition_queue_mark_done") as mark:
                _acq()._mark_queue_done_after(lambda log, cancel=None: entered, mbid="m", album_id=0)([])
                self.assertEqual(mark.called, done)


if __name__ == "__main__":
    unittest.main()
