"""ACQ-COORD PR2: pre-acquisition checks and one acquisition per album/recording.

Before any source is asked for an album, the download job (under the release
group's durable lock) refuses when Web Manager's Review queue or staging, or
Lidarr (its queue, matched by foreignAlbumId = mb_releasegroupid, and its
files), already has or is getting it. Lidarr is faked at the lidarr_service
boundary (its transport is covered by test_lidarr_coordination_reads);
Beets, slskd and MusicBrainz are faked. No network, no credentials.
"""
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import tests.test_acquisition_queue_cache as base
from tests.test_acquisition_queue_cache import _CacheCase
from tests.test_wb01_acquisition_batch_state import _patch_job_stores

from backend.provider_boundary import ProviderOutcome as O, ProviderResult

RG = "33333333-3333-4333-8333-333333333333"
RG2 = "44444444-4444-4444-8444-444444444444"
REL = "99999999-9999-4999-8999-999999999999"
REL2 = "88888888-8888-4888-8888-888888888888"
REC = "77777777-7777-4777-8777-777777777777"


def setUpModule():
    base.setUpModule()


def _lidarr_album(files=0):
    return ProviderResult("lidarr", O.CONFIRMED, data={
        "id": 5, "foreign_album_id": RG, "title": "Room 112", "monitored": True, "any_release_ok": True,
        "artist_id": 3, "artist_path": "", "releases": [], "track_file_count": files, "track_count": 14})


class _Case(_CacheCase):
    def setUp(self):
        super().setUp()
        self.acq = base.acq
        _patch_job_stores(self, self.store)  # the batch waits on its child through job_service
        from backend.resource_locks import ResourceLocks, set_locks
        import backend.pending_review_store as review_store
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: the carrier DB stays open
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.registry = ResourceLocks(self.tmp / "locks")
        set_locks(self.registry)
        self.addCleanup(set_locks, None)
        self.review_file = self.tmp / "ai_pending_review.json"
        self.groups = {REL: RG, REL2: RG2}
        self.runs, self.block, self.download_error = [], threading.Event(), None
        self.addCleanup(self.block.set)
        self.lidarr_album = ProviderResult("lidarr", O.NOT_CONFIGURED)
        self.lidarr_queue = ProviderResult("lidarr", O.CONFIRMED, data=[])

        def resolve(run):
            run.resolved_mbid = run.req.mb_albumid
            run.resolved_release_group_id = self.groups.get(run.req.mb_albumid, "")

        def download(run):  # the first step after every check: stands in for the provider call
            self.runs.append(run.req.mb_albumid)
            while not self.block.wait(0.02):
                if run.cancel_event is not None and run.cancel_event.is_set():
                    raise RuntimeError("cancelled")
            if self.download_error:
                raise self.download_error
            return {"ok": True, "already_complete": True}
        acq = self.acq
        for patcher in (
            mock.patch.dict(os.environ, {"RECOVERY_CARRIER_STATE_DIR": str(self.tmp / "carriers")}),
            mock.patch.object(review_store, "_AI_PENDING_FILE", self.review_file),
            mock.patch.object(acq, "validated_downloads_root", return_value=self.tmp),
            mock.patch.object(acq, "slskd_configured", return_value=True),
            mock.patch.object(acq.beets_adapter, "find_albums_by_releasegroupid_strict", return_value=[]),
            mock.patch.object(acq._AlbumDownloadRun, "_resolve_release", resolve),
            mock.patch.object(acq._AlbumDownloadRun, "_reconcile_existing_album", download),
            mock.patch.object(acq.lidarr_service, "album_for_release_group",
                              side_effect=lambda rg: self.lidarr_album),
            mock.patch.object(acq.lidarr_service, "queue_for_album",
                              side_effect=lambda album_id, artist_id: self.lidarr_queue),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def start(self, mb_albumid=REL, **extra):
        body, status = self.acq.start_album_download(dict(
            {"artist": "112", "album": "Room 112", "method": "slskd", "mb_albumid": mb_albumid,
             "auto_import": False}, **extra))
        self.assertEqual((status, body["ok"]), (200, True), body)
        return self.store.get(body["job_id"])

    def finish(self, job):
        self.block.set()
        job._thread.join(10)
        return job

    def wait_running(self, n=1):
        deadline = time.time() + 5
        while time.time() < deadline and len(self.runs) < n:
            time.sleep(0.01)
        self.assertEqual(len(self.runs), n, self.runs)

    def refused(self, job, code):
        self.finish(job)
        self.assertEqual((job.status, job.state.get("error_code"), self.runs), ("failed", code, []),
                         " ".join(map(str, job.log)))

    def held_keys(self):
        return sorted(r["key"] for r in self.registry.held())


class LidarrSideTests(_Case):
    def test_both_sides_discover_the_same_album(self):
        """Lidarr wants the album (monitored, no files, nothing queued) and so
        does Find Music. Web Manager downloads it once; while it does, a
        Search Lidarr for the same album is refused, so only one acquires."""
        self.lidarr_album = _lidarr_album(files=0)
        job = self.start()
        self.wait_running()
        body, status = self.acq.lidarr_album_search([5], lambda album_id: {"foreignAlbumId": RG},
                                                    lambda ids: self.fail_test("Lidarr must not be sent a search"))
        self.assertEqual((status, body["searched"], body["skipped"][0]["reason_code"]),
                         (409, [], "already_downloading"))
        self.finish(job)
        self.assertEqual((job.status, self.runs), ("success", [REL]))

    def fail_test(self, message):
        raise AssertionError(message)

    def test_lidarr_already_downloading_it(self):
        self.lidarr_album = _lidarr_album()
        self.lidarr_queue = ProviderResult("lidarr", O.CONFIRMED, data=[{"id": 1, "album_id": 5,
                                                                          "status": "downloading"}])
        self.refused(self.start(), "lidarr_downloading")

    def test_lidarr_already_has_its_files(self):
        self.lidarr_album = _lidarr_album(files=14)
        self.refused(self.start(), "lidarr_has_files")

    def test_lidarr_files_do_not_block_missing_tracks_of_a_known_album(self):
        """A recording-level download (wanted tracks) is not refused for the
        files Lidarr has: the album's own tracks are checked by the library gate."""
        self.lidarr_album = _lidarr_album(files=13)
        job = self.finish(self.start(missing_tracks=[{"disc": 1, "track": 3, "title": "T3", "mb_trackid": REC}]))
        self.assertEqual((job.status, self.runs), ("success", [REL]))

    def test_lidarr_that_cannot_answer_fails_closed(self):
        for outcome in (O.TRANSIENT_ERROR, O.UNAVAILABLE, O.AUTHENTICATION_ERROR, O.RATE_LIMITED, O.AMBIGUOUS):
            with self.subTest(outcome=outcome):
                self.runs.clear()
                self.lidarr_album = ProviderResult("lidarr", outcome)
                self.refused(self.start(), "lidarr_check_failed")
        self.lidarr_album = _lidarr_album()
        self.lidarr_queue = ProviderResult("lidarr", O.TRANSIENT_ERROR)
        self.refused(self.start(), "lidarr_check_failed")

    def test_no_lidarr_or_an_album_lidarr_does_not_have_downloads(self):
        for result in (ProviderResult("lidarr", O.NOT_CONFIGURED), ProviderResult("lidarr", O.NO_RESULT)):
            with self.subTest(outcome=result.outcome):
                self.runs.clear()
                self.lidarr_album = result
                job = self.finish(self.start())
                self.block.clear()
                self.assertEqual((job.status, self.runs), ("success", [REL]))


class WebManagerSideTests(_Case):
    def review(self, **suggestion):
        self.review_file.write_text(json.dumps([{"id": "rev1", "path": str(self.tmp / "dl" / "Room 112"),
                                                 "added_at": time.time(), "suggestion": suggestion}]),
                                    encoding="utf-8")

    def test_an_album_pending_review_is_not_downloaded(self):
        for suggestion in ({"mb_releasegroupid": RG}, {"rejected_mb_albumid": REL},
                           {"recovery_mb_releasegroupid": RG, "recovery": True}):
            with self.subTest(**suggestion):
                self.review(**suggestion)
                self.refused(self.start(), "pending_review")

    def test_a_review_row_for_another_album_does_not_block(self):
        self.review(mb_releasegroupid=RG2, album="Room 112")  # same title, other release group: not this album
        job = self.finish(self.start())
        self.assertEqual((job.status, self.runs), ("success", [REL]))

    def test_no_carrier_database_means_nothing_staged_and_is_not_created(self):
        """CI and fresh installs: an absent (or uncreatable) carrier store is
        "no recovery staged anything", never a failed check, and the gate
        never creates it."""
        import backend.recovery_carrier as carriers
        self.assertFalse(carriers.store_path().exists())
        job = self.finish(self.start())
        self.assertEqual((job.status, self.runs), ("success", [REL]))
        self.assertFalse(carriers.store_path().exists())

    def test_an_unreadable_review_queue_fails_closed(self):
        self.review_file.write_text("{not json", encoding="utf-8")
        self.refused(self.start(), "coordination_check_failed")

    def test_search_lidarr_is_refused_for_an_album_pending_review(self):
        self.review(mb_releasegroupid=RG)
        body, status = self.acq.lidarr_album_search([5], lambda album_id: {"foreignAlbumId": RG},
                                                    lambda ids: {"id": 1})
        self.assertEqual((status, body["skipped"][0]["reason_code"]), (409, "pending_review"))

    def test_files_already_in_staging_are_not_downloaded_again(self):
        import backend.recovery_carrier as carriers
        folder = self.tmp / "dl" / "Room 112 - slskd missing rec-0123456789abcdef"
        folder.mkdir(parents=True)
        carriers.create_carrier(existing_album_id=13, mb_releasegroupid=RG, staged_folder_path=str(folder),
                                state="downloaded")
        self.refused(self.start(), "staged_unimported")
        folder.rmdir()  # the staged files are gone: the stale record no longer blocks
        job = self.finish(self.start())
        self.assertEqual((job.status, self.runs), ("success", [REL]))

    def test_a_download_all_row_refused_by_coordination_is_skipped(self):
        self.review(mb_releasegroupid=RG)
        self.block.set()  # should the gate ever let it through, the child ends at once instead of hanging
        entry = {"key": "room", "artist": "112", "album": "Room 112", "year": "", "mbid": REL,
                 "release_group_id": RG, "local_track_count": 0, "expected_track_count": 14,
                 "payload": {"artist": "112", "album": "Room 112", "mb_albumid": REL, "method": "slskd",
                             "auto_import": False}}
        out = self.acq.run_download_batch([entry], method="slskd", skipped=0, label="t", job_metadata={},
                                          job_ref={}, log=[])
        row = out["batch"]["items"][0]
        self.assertEqual((row["outcome"], row["reason_code"], self.runs), ("skipped", "pending_review", []))


class OneAcquisitionTests(_Case):
    def test_two_concurrent_starts_of_one_album_acquire_once(self):
        barrier, jobs = threading.Barrier(2), []

        def go():
            barrier.wait(5)
            jobs.append(self.start())
        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.wait_running()
        time.sleep(0.2)
        for job in jobs:
            self.finish(job)
        self.assertEqual(self.runs, [REL])
        self.assertEqual(sorted(j.status for j in jobs), ["failed", "success"])
        self.assertIn("already_downloading", [j.state.get("error_code") for j in jobs])

    def test_one_recording_wanted_for_two_editions_is_acquired_once(self):
        track = [{"disc": 1, "track": 3, "title": "T3", "mb_trackid": REC}]
        first = self.start(REL, missing_tracks=track)
        self.wait_running()
        self.assertIn(f"workflow:{self.acq.DOWNLOAD_REC_WORKFLOW}{REC}", self.held_keys())
        second = self.start(REL2, album="Room 112 (Deluxe)", missing_tracks=track)
        second._thread.join(10)
        self.assertEqual((second.status, second.state.get("error_code")), ("failed", "already_downloading"))
        self.finish(first)
        self.assertEqual((first.status, self.runs), ("success", [REL]))

    def test_a_failed_or_cancelled_job_releases_its_claims(self):
        track = [{"disc": 1, "track": 3, "title": "T3", "mb_trackid": REC}]
        self.download_error = RuntimeError("no results for this album")
        job = self.finish(self.start(missing_tracks=track))
        self.assertEqual((job.status, self.held_keys()), ("failed", []))
        self.download_error, self.runs[:] = None, []
        self.block.clear()
        job = self.start(missing_tracks=track)
        self.wait_running()
        self.assertTrue(self.held_keys())
        job.kill()
        job._thread.join(10)
        self.assertEqual((job.status, self.held_keys()), ("cancelled", []))
        job = self.finish(self.start(missing_tracks=track))  # nothing left over blocks the next attempt
        self.assertEqual(job.status, "success")

    def test_an_expired_lidarr_search_claim_no_longer_blocks(self):
        key = self.acq.release_group_claim_key(RG)
        self.registry.claim(key, self.acq.LIDARR_SEARCH_CLAIM_OWNER, ttl=0.5, reason="lidarr_search_pending")
        self.refused(self.start(), "already_downloading")
        time.sleep(0.6)
        self.block.clear()
        job = self.finish(self.start())
        self.assertEqual((job.status, self.runs), ("success", [REL]))
