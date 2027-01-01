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


R1, R2, R3 = ("a1111111-1111-4111-8111-111111111111", "a2222222-2222-4222-8222-222222222222",
              "a3333333-3333-4333-8333-333333333333")
CLEAN = "c4444444-4444-4444-8444-444444444444"  # the clean edit: another recording of the same song


def _tracks(*held, missing=()):
    """Lidarr's tracks of its monitored release: ``held`` with a file, ``missing`` without."""
    return ProviderResult("lidarr", O.CONFIRMED, data=[{"recording_id": r, "has_file": True, "title": "?"}
                                                       for r in held] +
                          [{"recording_id": r, "has_file": False, "title": "?"} for r in missing])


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
        self.lidarr_tracks = ProviderResult("lidarr", O.CONFIRMED, data=[])
        self.wanted = []  # the wanted tracks each download started with

        def resolve(run):
            run.resolved_mbid = run.req.mb_albumid
            run.resolved_release_group_id = self.groups.get(run.req.mb_albumid, "")

        def download(run, wanted=None, count=0):  # the first provider call after every check
            self.runs.append(run.req.mb_albumid)
            self.wanted.append([t.get("mb_trackid") for t in run.job_wanted_tracks])
            while not self.block.wait(0.02):
                if run.cancel_event is not None and run.cancel_event.is_set():
                    raise RuntimeError("cancelled")
            if self.download_error:
                raise self.download_error
            return {"aldir": "", "files": []}
        acq = self.acq
        for patcher in (
            mock.patch.dict(os.environ, {"RECOVERY_CARRIER_STATE_DIR": str(self.tmp / "carriers")}),
            mock.patch.object(review_store, "_AI_PENDING_FILE", self.review_file),
            mock.patch.object(acq, "validated_downloads_root", return_value=self.tmp),
            mock.patch.object(acq, "slskd_configured", return_value=True),
            mock.patch.object(acq.beets_adapter, "find_albums_by_releasegroupid_strict", return_value=[]),
            mock.patch.object(acq._AlbumDownloadRun, "_resolve_release", resolve),
            mock.patch.object(acq._AlbumDownloadRun, "_download_slskd_selection", download),
            mock.patch.object(acq._AlbumDownloadRun, "_finish_without_import",
                              lambda run, result: {"ok": True, "already_complete": True}),
            mock.patch.object(acq, "LIDARR_HOLD_SECONDS", 0.5),
            mock.patch.object(acq, "LIDARR_CHECK_BUDGET_SECONDS", 0.5),
            mock.patch.object(acq, "_LIDARR_CHECK_BACKOFF", (0.05,)),
            mock.patch.object(acq.lidarr_service, "tracks_for_album",
                              side_effect=lambda album_id: self.lidarr_tracks),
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


class RecordingCheckTests(_Case):
    """Answers 2 and 3: Lidarr's files are checked per recording (its
    track?albumId=, foreignRecordingId + hasFile), never by album or title."""

    def setUp(self):
        super().setUp()
        self.release = [{"disc": 1, "track": n, "title": f"T{n}", "mb_trackid": r, "disambiguation": ""}
                        for n, r in enumerate((R1, R2, R3), 1)]
        self.lidarr_album = _lidarr_album(files=1)
        resolve = self.acq._AlbumDownloadRun._resolve_release

        def with_tracks(run):
            resolve(run)
            run.release_tracks = [dict(t) for t in self.release]
        patcher = mock.patch.object(self.acq._AlbumDownloadRun, "_resolve_release", with_tracks)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mb_tracklists = {}  # MusicBrainz tracklists by release id (Lidarr's release, no-overlap case)
        patcher = mock.patch.object(self.acq, "_fetch_mb_release_tracklist", side_effect=lambda rel, log=None:
                                    self.mb_tracklists.get(rel) or {"ok": False, "tracks": []})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_lidarr_has_every_recording_of_the_album(self):
        self.lidarr_tracks = _tracks(R1, R2, R3)
        job = self.start()
        self.refused(job, "lidarr_has_files")
        self.assertIn("Tag+Import from disk", job.state.get("error_summary"))

    def test_a_whole_album_downloads_only_what_lidarr_lacks(self):
        self.lidarr_tracks = _tracks(R1, missing=(R2, R3))
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[R2, R3]]))
        self.assertTrue(any("already has 1 of the 3 wanted recording(s)" in line for line in job.log), job.log)

    def test_lidarr_has_none_of_them(self):
        for tracks in (_tracks(missing=(R1, R2, R3)), _tracks()):
            with self.subTest(tracks=len(tracks.data)):
                self.runs.clear(), self.wanted.clear()
                self.lidarr_tracks = tracks
                job = self.finish(self.start())
                self.block.clear()
                self.assertEqual((job.status, self.wanted), ("success", [[]]))  # the whole album

    def test_missing_tracks_lidarr_holds_are_refused_with_import_from_disk(self):
        """112 Forever: the wanted tracks are on disk (Lidarr has them), the
        library does not track them: refuse, point at Tag+Import from disk."""
        self.lidarr_tracks = _tracks(R1, R2, R3)
        job = self.start(missing_tracks=[{"disc": 1, "track": 2, "title": "T2", "mb_trackid": R2}])
        self.refused(job, "lidarr_has_files")

    def test_a_clean_or_remix_recording_lidarr_lacks_is_downloaded(self):
        """The album being in Lidarr is not the clean edit being there."""
        self.lidarr_tracks = _tracks(R1, R2, R3)
        job = self.finish(self.start(missing_tracks=[{"disc": 2, "track": 2, "title": "T2", "mb_trackid": CLEAN},
                                                     {"disc": 1, "track": 3, "title": "T3", "mb_trackid": R3}]))
        self.assertEqual((job.status, self.wanted), ("success", [[CLEAN]]))

    def test_another_release_with_the_same_recordings_matches_by_recording_not_title(self):
        """Lidarr monitors another release of the group (other titles, other
        release id): its recordings still say what it holds."""
        self.lidarr_album = ProviderResult("lidarr", O.CONFIRMED, data=dict(
            _lidarr_album(files=2).data, releases=[{"id": 1, "foreign_release_id": REL2, "monitored": True}]))
        self.lidarr_tracks = ProviderResult("lidarr", O.CONFIRMED, data=[
            {"recording_id": R1, "has_file": True, "title": "Intro (Explicit)"},
            {"recording_id": R2, "has_file": True, "title": "Something else"},
            {"recording_id": "", "has_file": True, "title": "T3"}])  # same title, no recording: no match
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[R3]]))

    LREL = "77777777-0000-4000-8000-000000000001"  # the release Lidarr monitors
    D = ("d1111111-1111-4111-8111-111111111111", "d2222222-2222-4222-8222-222222222222",
         "d3333333-3333-4333-8333-333333333333")

    def _other_ids(self, *titles, duration_ms=0, disambiguation=""):
        """Lidarr's files under other recording ids (unmerged MB duplicates),
        and the MusicBrainz tracklist of Lidarr's monitored release."""
        self.lidarr_album = ProviderResult("lidarr", O.CONFIRMED, data=dict(
            _lidarr_album(files=1).data, releases=[{"id": 1, "foreign_release_id": self.LREL, "monitored": True}]))
        self.mb_tracklists[self.LREL] = {"ok": True, "tracks": [
            {"mb_trackid": r, "title": t, "disambiguation": disambiguation} for r, t in zip(self.D, titles)]}
        return ProviderResult("lidarr", O.CONFIRMED, data=[
            {"recording_id": r, "has_file": True, "title": t, "duration_ms": duration_ms} for r, t in zip(self.D, titles)])

    def test_lidarr_files_under_other_recording_ids_are_not_downloaded_again(self):
        """QA N1 on #1050: no held id is wanted, but the files are the same
        songs (equal title and length, no version marker): refuse, nothing
        downloads next to Lidarr's files."""
        for n, t in enumerate(self.release):
            t["duration_ms"] = 200000 + n
        self.lidarr_tracks = self._other_ids("T1", "t2", "T3", duration_ms=201500)
        job = self.start()
        self.refused(job, "lidarr_has_files")
        self.assertIn("Tag+Import from disk", job.state.get("error_summary"))
        self.assertTrue(any("same song" in line for line in job.log), job.log)

    def test_other_recording_ids_narrow_a_whole_album_to_the_songs_lidarr_lacks(self):
        self.lidarr_tracks = self._other_ids("T1")
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[R2, R3]]))

    def test_a_clean_or_remix_version_under_other_ids_still_downloads(self):
        """Lidarr holds T2 under another id; the wanted clean and remix
        versions, and a T3 of another length, are other recordings."""
        self.lidarr_tracks = self._other_ids("T2", "T3", duration_ms=200000)
        job = self.finish(self.start(missing_tracks=[
            {"disc": 1, "track": 2, "title": "T2 (Clean)", "mb_trackid": CLEAN},
            {"disc": 1, "track": 2, "title": "T2 (Remix)", "mb_trackid": R2},
            {"disc": 1, "track": 3, "title": "T3", "mb_trackid": R3, "duration_ms": 260000}]))
        self.assertEqual((job.status, self.wanted), ("success", [[CLEAN, R2, R3]]))

    def test_a_clean_edition_marked_only_by_disambiguation_downloads(self):
        """QA #1055 B1: the wanted clean edition has the explicit songs'
        titles and lengths; its MusicBrainz disambiguation says "clean"."""
        for t in self.release:
            t["disambiguation"], t["duration_ms"] = "clean", 200000
        self.lidarr_tracks = self._other_ids("T1", "T2", "T3", duration_ms=200000)
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[]]))  # the whole album

    def test_lidarr_holding_the_clean_edition_does_not_stand_for_the_explicit(self):
        """QA #1055 N1: Lidarr's files are the clean edition (its release's
        MusicBrainz disambiguation), the explicit one is wanted."""
        self.lidarr_tracks = self._other_ids("T1", "T2", "T3", disambiguation="clean")
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[]]))

    def test_an_unreadable_lidarr_release_compares_by_recording_id_only(self):
        self.lidarr_tracks = self._other_ids("T1", "T2", "T3")
        self.mb_tracklists.clear()
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[]]))
        self.assertTrue(any("by recording id only" in line for line in job.log), job.log)

    def test_a_held_recording_missing_from_lidarrs_tracklist_downloads(self):
        """QA #1055 N-B: its disambiguation is unknown, so it is not equivalent."""
        self.lidarr_tracks = self._other_ids("T1", "T2", "T3")
        self.mb_tracklists[self.LREL]["tracks"].pop(0)
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[R1]]))

    def test_a_wanted_recording_missing_from_the_resolved_release_downloads(self):
        self.lidarr_tracks = self._other_ids("T1", "T2", "T3")
        job = self.finish(self.start(missing_tracks=[{"disc": 1, "track": 1, "title": "T1", "mb_trackid": CLEAN}]))
        self.assertEqual((job.status, self.wanted), ("success", [[CLEAN]]))

    def test_tracklist_rows_without_a_disambiguation_key_are_unknown(self):
        """QA #1055 N-A: an old cached tracklist (no key) cannot clear a clean edition."""
        for t in self.release:
            del t["disambiguation"]
        self.lidarr_tracks = self._other_ids("T1", "T2", "T3")
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[]]))
        self.release = [dict(t, disambiguation="") for t in self.release]
        for t in self.mb_tracklists[self.LREL]["tracks"]:
            del t["disambiguation"]
        self.block.clear(), self.runs.clear(), self.wanted.clear()
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[]]))

    def test_the_same_marker_on_both_sides_still_downloads(self):
        """QA #1055 N4: two live recordings of a song are not the same version."""
        self.release[0]["title"] = "T1 (Live)"
        self.lidarr_tracks = self._other_ids("T1 (Live)")
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[]]))

    def test_one_held_file_stands_for_one_wanted_track(self):
        """QA #1055 N2: two wanted tracks titled T1, one held T1 file."""
        self.release[1]["title"] = "T1"
        self.lidarr_tracks = self._other_ids("T1")
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[R2, R3]]))

    def test_an_untitled_lidarr_file_under_another_id_refuses(self):
        self.lidarr_tracks = self._other_ids("", "T9")
        self.refused(self.start(), "lidarr_has_files")

    def test_lidarr_files_with_an_unknown_tracklist_refuse_a_whole_album(self):
        """QA F1: which recordings are missing cannot be told, so Lidarr's files are not downloaded over."""
        self.release = []
        self.lidarr_tracks = _tracks(R1, R2, R3)
        self.refused(self.start(), "lidarr_has_files")

    def test_a_wanted_track_without_a_recording_id_is_never_skipped(self):
        self.lidarr_tracks = _tracks(R1, R2, R3)
        job = self.finish(self.start(missing_tracks=[{"disc": 1, "track": 1, "title": "T1"}]))
        self.assertEqual((job.status, self.runs), ("success", [REL]))

    def test_an_existing_album_is_narrowed_after_the_library_check(self):
        """Missing tracks of a known album: what Beets has is dropped first,
        then what Lidarr holds on disk; only the rest downloads."""
        self.lidarr_tracks = _tracks(R2)
        acq = self.acq
        with mock.patch.object(acq._AlbumDownloadRun, "_library_gate", lambda run: None), \
                mock.patch.object(acq, "_wanted_tracks_not_in_album",
                                  side_effect=lambda album, mbid, wanted, log, strict: wanted[1:]) as library, \
                mock.patch.object(acq._AlbumDownloadRun, "_recovery_create_carrier", lambda run: None):
            job = self.finish(self.start(existing_album_id=13, missing_tracks=self.release))
        library.assert_called_once()
        self.assertEqual((job.status, self.wanted), ("success", [[R3]]))

    def test_lidarr_not_configured_skips_the_check(self):
        self.lidarr_album = ProviderResult("lidarr", O.NOT_CONFIGURED)
        self.lidarr_tracks = _tracks(R1, R2, R3)
        job = self.finish(self.start())
        self.assertEqual((job.status, self.wanted), ("success", [[]]))


class LidarrRetryTests(_Case):
    """Answer 1: a Lidarr that does not answer is asked again with backoff;
    a download never starts without its answer."""

    def answers(self, *results):
        it = iter(results)
        last = results[-1]
        patcher = mock.patch.object(self.acq.lidarr_service, "album_for_release_group",
                                    side_effect=lambda rg: next(it, last))
        fake = patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def test_a_timeout_then_an_answer_inside_the_budget_downloads(self):
        timeout = ProviderResult("lidarr", O.TRANSIENT_ERROR, message="timed out")
        fake = self.answers(timeout, timeout, _lidarr_album())
        job = self.finish(self.start())
        self.assertEqual((job.status, self.runs, fake.call_count), ("success", [REL], 3))
        self.assertTrue(any("Waiting for Lidarr: the album lookup failed (transient_error: timed out)" in line
                            for line in job.log), job.log)

    def test_the_message_names_the_call_and_the_real_error(self):
        for result, call, why in (
                (ProviderResult("lidarr", O.TRANSIENT_ERROR, message="timed out"), "the album lookup",
                 "transient_error: timed out"),
                (ProviderResult("lidarr", O.UNAVAILABLE, message="HTTP 503", status_code=503), "the album lookup",
                 "unavailable: HTTP 503"),
                (ProviderResult("lidarr", O.UNAVAILABLE, message="unreachable: refused"), "the album lookup",
                 "unavailable: unreachable: refused"),
                (ProviderResult("lidarr", O.AUTHENTICATION_ERROR, message="HTTP 401", status_code=401),
                 "the album lookup", "authentication_error: HTTP 401")):
            with self.subTest(why=why):
                self.runs.clear()
                self.lidarr_album = result
                job = self.start()
                self.refused(job, "lidarr_check_failed")
                self.assertTrue(any(f"Lidarr did not answer {call} ({why})" in line for line in job.log), job.log)
        self.lidarr_album = _lidarr_album()
        self.lidarr_tracks = ProviderResult("lidarr", O.TRANSIENT_ERROR, message="timed out")
        job = self.start()
        self.refused(job, "lidarr_check_failed")
        self.assertTrue(any("Lidarr did not answer the track read (transient_error: timed out)" in line
                            for line in job.log), job.log)

    def test_an_authentication_failure_is_not_retried(self):
        fake = self.answers(ProviderResult("lidarr", O.AUTHENTICATION_ERROR, message="HTTP 401"))
        self.refused(self.start(), "lidarr_check_failed")
        self.assertEqual(fake.call_count, 1)

    def test_a_standalone_download_holds_for_lidarr_then_stays_retryable(self):
        fake = self.answers(ProviderResult("lidarr", O.TRANSIENT_ERROR, message="timed out"))
        job = self.start()
        self.refused(job, "lidarr_check_failed")
        self.assertGreater(fake.call_count, 2)
        self.assertEqual(self.held_keys(), [])  # nothing left locked: starting it again works
        self.assertIn("safe to start it again", job.state.get("error_summary"))

    def test_cancel_while_waiting_for_lidarr(self):
        with mock.patch.object(self.acq, "LIDARR_HOLD_SECONDS", 60), \
                mock.patch.object(self.acq, "_LIDARR_CHECK_BACKOFF", (30.0,)):
            self.answers(ProviderResult("lidarr", O.TRANSIENT_ERROR, message="timed out"))
            job = self.start()
            deadline = time.time() + 5
            while time.time() < deadline and not any("Waiting for Lidarr" in line for line in job.log):
                time.sleep(0.01)
            job.kill()
            job._thread.join(10)
        self.assertEqual((job.status, self.runs, self.held_keys()), ("cancelled", [], []))

    def entry(self):
        return {"key": "room", "artist": "112", "album": "Room 112", "year": "", "mbid": REL,
                "release_group_id": RG, "local_track_count": 0, "expected_track_count": 14,
                "payload": {"artist": "112", "album": "Room 112", "mb_albumid": REL, "method": "slskd",
                            "auto_import": False}}

    def batch(self, log=None):
        self.block.set()
        with mock.patch.object(self.acq, "LIDARR_HOLD_WAIT_SECONDS", 0.05):
            return self.acq.run_download_batch([self.entry()], method="slskd", skipped=0, label="t",
                                               job_metadata={}, job_ref={"job_id": "f" * 32},
                                               log=[] if log is None else log)

    def test_download_all_holds_the_row_and_tries_it_again(self):
        """Lidarr is down for the row's first child (it gives up after its
        budget); once the batch holds the row, Lidarr answers and the retry downloads."""
        log = []
        down = ProviderResult("lidarr", O.TRANSIENT_ERROR, message="timed out")
        held = lambda: any("for Lidarr, then trying 1 held album(s) again" in line for line in log)
        fake = self.answers(down)
        fake.side_effect = lambda rg: _lidarr_album() if held() else down
        out = self.batch(log)
        row = out["batch"]["items"][0]
        self.assertTrue(held(), log)
        self.assertEqual((row["outcome"], self.runs), ("already_present", [REL]))
        self.assertEqual((out["failed"], out["failures"]), (0, []))
        self.assertEqual(out["total"], out["success"] + out["failed"] + out["skipped"])

    def test_download_all_stops_asking_lidarr_after_one_row_got_no_answer(self):
        """QA N4: after one row's check fails, the rest of that pass is held
        without asking Lidarr again; every row stays held and retryable."""
        self.answers(ProviderResult("lidarr", O.UNAVAILABLE, message="unreachable: refused"))
        self.block.set()
        entries = [dict(self.entry(), key=f"room{n}") for n in range(3)]
        with mock.patch.object(self.acq, "LIDARR_HOLD_WAIT_SECONDS", 0.05):
            out = self.acq.run_download_batch(entries, method="slskd", skipped=0, label="t", job_metadata={},
                                              job_ref={"job_id": "f" * 32}, log=[])
        rows = out["batch"]["items"]
        self.assertEqual([(r["outcome"], r["reason_code"]) for r in rows], [("skipped", "lidarr_check_failed")] * 3)
        self.assertEqual([bool(r["child_job_id"]) for r in rows], [True, False, False])  # only the first asked
        self.assertEqual(self.runs, [])
        self.assertEqual(out["total"], out["success"] + out["failed"] + out["skipped"])
        self.assertEqual((out["failed"], out["skipped"]), (1, 2))

    def test_download_all_never_downloads_a_row_lidarr_never_answers(self):
        self.answers(ProviderResult("lidarr", O.UNAVAILABLE, message="unreachable: refused"))
        out = self.batch()
        row = out["batch"]["items"][0]
        self.assertEqual((row["outcome"], row["reason_code"], self.runs), ("skipped", "lidarr_check_failed", []))
        self.assertTrue(self.acq.acquisition_batch.retry_eligible(row["outcome"], row["reason_code"],
                                                                  "retry_failed"))
        self.assertEqual(out["total"], out["success"] + out["failed"] + out["skipped"])
