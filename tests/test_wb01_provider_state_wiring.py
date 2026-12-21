"""WB-01 T1.1 + T1.2 wiring: slskd transfer state into the batch row, the
Lidarr wanted-list status on the Find Music list, the Lidarr-only retry,
release-group dedupe in Download All, the job list filter and the recent
import's library identity. Providers and Beets are faked."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests.test_acquisition_queue_cache as base
from tests.test_acquisition_queue_cache import _CacheCase, _wanted
from tests._batch_slot import free_download_all_slot

batch_model = None


def setUpModule():
    global batch_model
    base.setUpModule()
    import backend.acquisition_batch as batch_model


def _acq():
    return base.acq


def _entry(key, album, local_tracks, expected):
    return {"key": key, "artist": "112", "album": album, "year": "1998", "mbid": f"mbid-{key}",
            "local_track_count": local_tracks, "expected_track_count": expected, "payload": {}}


def _file(state, done, size, speed=None, eta=None, pos=None):
    return {"file": "x.flac", "state": state, "queue_position": pos, "bytes_transferred": done,
            "size": size, "speed_bps": speed, "eta_seconds": eta, "last_progress_at": 1.0, "reason": None}


class SlskdTransferStateTests(unittest.TestCase):
    def _run(self):
        published = []
        run = _acq()._AlbumDownloadRun(mock.Mock(wanted_tracks=[]), [], None, lambda **kw: published.append(kw))
        return run, published

    def test_transferring_summary_with_sizes_is_reliable(self):
        run, published = self._run()
        files = [_file("completed", 10, 10)] * 8 + [_file("transferring", 5, 10, 2.0, 3)] * 8
        run.report_transfer({"provider": "slskd", "state": "transferring", "peer": "peer1", "reason": None,
                             "next_retry_at": None, "counts": {"completed": 8, "transferring": 8}, "files": files})
        report = published[-1]["acquisition"]
        t = report["transfer"]
        self.assertEqual((report["stage"], t["files_total"], t["files_done"], t["bytes_total"], t["bytes_done"],
                          t["speed_bps"], t["eta_seconds"], t["reliable"], t["peer"]),
                         ("transferring", 16, 8, 160, 120, 16, 3, True, "peer1"))
        item = batch_model.new_item(1, _entry("k", "Part III", 2, 24))
        batch_model.apply_child_state(item, published[-1])
        self.assertEqual((item["stage"], item["transfer"]["files_done"], item["transfer"]["bytes_done"],
                          item["transfer"]["peer"], len(item["transfer"]["files"])),
                         ("transferring", 8, 120, "peer1", 16))

    def test_unknown_sizes_and_speeds_are_not_shown(self):
        run, published = self._run()
        files = [_file("queued_at_peer", 0, None, pos=4), _file("queued_at_peer", 0, None, pos=2)]
        run.report_transfer({"state": "queued_at_peer", "counts": {"completed": 0}, "files": files})
        report = published[-1]["acquisition"]
        self.assertEqual((report["stage"], report["transfer"]["bytes_total"], report["transfer"]["speed_bps"],
                          report["transfer"]["reliable"], report["wait_reason"]),
                         ("queued_at_peer", None, None, False, "Queued at the peer (position 2)"))

    def test_stalled_and_bad_summaries(self):
        run, published = self._run()
        for bad in (None, "x", 3):
            run.report_transfer(bad)
        self.assertEqual(published, [])
        run.report_transfer({"state": "stalled", "files": [_file("stalled", 3, 10)], "counts": {}})
        self.assertEqual((published[-1]["acquisition"]["stage"], published[-1]["acquisition"]["wait_reason"]),
                         ("stalled", "No data from the peer"))
        run.report_transfer({"state": "failed", "files": ["junk"], "reason": "File not shared."})
        self.assertEqual((published[-1]["acquisition"]["stage"], published[-1]["acquisition"]["wait_reason"]),
                         ("transferring", "File not shared."))
        seqs = [p["acquisition"]["seq"] for p in published]
        self.assertEqual(seqs, sorted(set(seqs)))

    def test_search_and_wait_receive_the_callback(self):
        import inspect
        src = inspect.getsource(_acq()._AlbumDownloadRun)
        self.assertEqual(src.count("on_state=self.report_transfer"), 2)


class LidarrStatusTests(_CacheCase):
    def test_counts_are_null_not_zero_while_lidarr_is_down_and_last_good_is_kept(self):
        self.wanted = [_wanted(i) for i in range(1, 4)]
        self._build()
        body = self._get()[1]
        self.assertEqual((body["lidarr"]["state"], body["lidarr"]["wanted_count"]), ("available", 3))
        self.wanted_error = "Lidarr did not respond in time (wanted list)"
        self._build(force=True)
        body = self._get()[1]
        self.assertEqual(body["lidarr"]["state"], "unavailable")
        self.assertTrue(body["lidarr"]["retryable"])
        self.assertIsNone(body["lidarr"]["wanted_count"])
        self.assertIsNone(body["counts"]["lidarr"])
        self.assertEqual(body["lidarr"]["last_good"]["wanted_count"], 3)
        self._build(force=True)  # a second failure still carries the last good fetch
        self.assertEqual(self._get()[1]["lidarr"]["last_good"]["wanted_count"], 3)

    def test_a_real_zero_is_zero(self):
        self.wanted = []
        self._build()
        body = self._get()[1]
        self.assertEqual((body["lidarr"]["state"], body["lidarr"]["wanted_count"], body["counts"]["lidarr"]),
                         ("available", 0, 0))

    def test_not_configured_is_its_own_state(self):
        self.wanted_error = "LIDARR_API_KEY not configured"
        self._build()
        self.assertEqual(self._get()[1]["lidarr"]["state"], "not_configured")

    def test_a_list_built_before_the_status_existed_is_not_a_zero(self):
        self._build()
        snap = dict(_acq()._acq_queue["snapshot"])
        for key in ("wanted_count", "lidarr_fetched_at", "lidarr_last_good"):
            snap.pop(key, None)
        _acq()._acq_queue["snapshot"] = snap
        body = self._get()[1]
        self.assertEqual((body["lidarr"]["state"], body["counts"]["lidarr"]), ("unavailable", None))

    def test_retry_lidarr_reuses_the_library_side_already_read(self):
        self.wanted = [_wanted(1)]
        self._build()
        self.library_calls.clear()
        cached = {"ok": True, "artists": [], "library_version": 3}
        with mock.patch.object(_acq().library_cache, "snapshot", return_value=(cached, 1.0)), \
                mock.patch.object(_acq(), "_library_payload_for_response", side_effect=lambda p, *a: p):
            res = self.client.post("/api/acquisition/queue/retry-lidarr", json={})
            self.assertEqual(res.status_code, 202)
            job = self.store.get(res.get_json()["job_id"])
            job._thread.join(10)
        self.assertEqual(job.status, "success", job.log)
        self.assertTrue(job.metadata["lidarr_retry"])
        self.assertEqual(self.library_calls, [])  # no library walk
        self.assertEqual(len(self.fetch_calls), 2)


    def test_retry_lidarr_with_a_cold_cache_reads_the_library(self):
        """#889 review: with nothing cached, retry-lidarr walks the library
        (the manifest marks it accesses_files)."""
        self.wanted = [_wanted(1)]
        with mock.patch.object(_acq().library_cache, "snapshot", return_value=(None, 0.0)):
            res = self.client.post("/api/acquisition/queue/retry-lidarr", json={})
            self.assertEqual(res.status_code, 202)
            job = self.store.get(res.get_json()["job_id"])
            job._thread.join(10)
        self.assertEqual(job.status, "success", job.log)
        self.assertEqual(len(self.library_calls), 1)
        manifest = json.loads(Path("security/endpoint_review_manifest.json").read_text(encoding="utf-8"))
        rows = manifest if isinstance(manifest, list) else next(v for v in manifest.values() if isinstance(v, list))
        entry = next(r for r in rows if r.get("endpoint") == "acquisition_queue_retry_lidarr")
        self.assertTrue(entry["accesses_files"])


class AiBatchStatusEmptyTests(_CacheCase):
    """Q1-D13: no batch asked for and none ever ran is an empty state, not a
    404 (it logged a console error on every Workbench load)."""

    def _get(self, query=""):
        import routes_import
        with mock.patch.object(routes_import, "_ai_batch_latest_state", return_value=None), \
                mock.patch.object(routes_import, "_ai_batch_find_state", return_value=None):
            return self.client.get("/api/ai-batch-import/status" + query)

    def test_no_id_and_no_batch_is_200_with_a_null_state(self):
        res = self._get()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {"ok": True, "state": None})

    def test_an_explicit_unknown_id_is_still_404_not_found(self):
        res = self._get("?batch_job_id=" + "e" * 32)
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.get_json()["reason"], "not_found")


class DownloadAllDedupeTests(_CacheCase):
    def test_one_row_per_release_group(self):
        # Two rows for one release group (two local editions) in the list.
        self._build()
        rg = "aaaaaaaa-0000-4000-8000-000000000000"

        def row(key, album_id):
            return {"key": key, "sort_key": key, "artist": "112", "album": "Part III", "year": "2001",
                    "mbid": f"{album_id:08d}-0000-4000-8000-000000000000", "sources": ["beets"],
                    "local": {"album_id": album_id, "mb_releasegroupid": rg, "track_count": 2},
                    "wanted": None, "actions": {"can_download": True}}
        snap = dict(_acq()._acq_queue["snapshot"], items=[row("a", 7), row("b", 8)])
        _acq()._acq_queue["snapshot"] = snap
        started = mock.Mock(return_value=mock.Mock(job_id="b"))
        self.addCleanup(free_download_all_slot)
        with mock.patch.object(base.routes.jobs, "start_python", started):
            res = self.client.post("/api/acquisition/download-all", json={"keys": ["a", "b"]})
        body = res.get_json()
        self.assertEqual((res.status_code, body["count"], body["skipped"]), (200, 1, 1), body)


class JobsFilterAndRecentImportTests(unittest.TestCase):
    def test_jobs_filter_by_type_and_status(self):
        import routes_jobs
        store = base.job_engine.JobStore()
        self.addCleanup(store.close)

        def boom(log):
            raise RuntimeError("x")
        ok = store.start_python(lambda log: None, metadata={"type": "reimport-disk"})
        bad = store.start_python(boom, metadata={"type": "reimport-disk"})
        other = store.start_python(boom, metadata={"type": "acquisition-queue-build"})
        for job in (ok, bad, other):
            job._thread.join(5)
        with mock.patch.object(routes_jobs, "jobs", store), \
                mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}):
            client = base.flask_app.test_client()
            body = client.get("/api/jobs?status=failed&type=reimport-disk").get_json()
            everything = client.get("/api/jobs").get_json()
        self.assertEqual([j["job_id"] for j in body["jobs"]], [bad.job_id])
        self.assertEqual(everything["count"], 3)

    def test_recent_import_names_album_id_and_release_group(self):
        import backend.ai_service as ai
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        target = Path(tmp.name) / "recent.json"
        album = {"albumartist": "112", "album": "Forever", "year": 2001, "mb_albumid": "rel",
                 "mb_releasegroupid": "RG-1"}
        with mock.patch.object(ai, "_RECENT_IMPORTS_FILE", target), \
                mock.patch.object(ai.composite_workflows, "get_album", return_value=album), \
                mock.patch.object(ai.composite_workflows, "find_all_items_by_album_id",
                                  return_value=[{"path": "/m/112/Forever/01.flac"}] * 9):
            ai._record_recent_import_for_album(11, [])
        entry = json.loads(target.read_text(encoding="utf-8"))[0]
        self.assertEqual((entry["album_id"], entry["mb_releasegroupid"], entry["tracks"]), (11, "rg-1", 9))


if __name__ == "__main__":
    unittest.main()
