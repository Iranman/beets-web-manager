"""QA #961: the production path is slskd, not a direct source. After the
deferred file is queued for Review, the job must still report the Review hand-off
(not fail, not import), whatever the direct-source fill for the still-missing
track does."""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import tests.test_requested_track_review_no_carrier as nc
from tests.test_requested_track_review_retained import ALBUM_TWIN, WANTED, _hit, _real_identity


def setUpModule():
    nc.setUpModule()


class SlskdNoCarrierReview(unittest.TestCase):
    def _run(self, *, fallback, direct_ok):
        acq, prs = nc.acq, nc.pending_review_store
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        downloads = Path(tmp.name, "downloads").resolve()
        downloads.mkdir(parents=True)
        direct_calls = []

        def _fake_dl(run_self, wanted, expected):
            src = downloads / "peer-folder"
            src.mkdir(parents=True, exist_ok=True)
            f = src / "02 The Big Blue.mp3"
            f.write_bytes(b"x")
            return {"aldir": str(src), "files": [str(f)], "wanted_tracks": wanted,
                    "username": "u", "remote_dir": "r", "queued": []}

        def _direct(run_self, err, tracks=None, fallback_from=""):
            direct_calls.append(str(err))
            if direct_ok:
                return {"aldir": "", "method": "ytdlp", "files": 0, "undelivered_tracks": list(tracks or [])}
            raise RuntimeError("yt-dlp: Requested format is not available")

        payload = dict(nc.NoCarrierGetEndsInReview.PAYLOAD, method="slskd")
        if fallback:
            payload["try_source_fallback"] = True
        reimport = mock.Mock(return_value="imp-1")

        def _stage(aldir, afiles, artist, album, log, target_tracks=None, stage_prefix=None):
            stage = downloads / "_beets_missing_import" / "3df02eba63-BB"
            stage.mkdir(parents=True, exist_ok=True)
            for f in afiles:
                (stage / Path(f).name).write_bytes(Path(f).read_bytes())
            return str(stage)

        patches = [
            mock.patch.object(acq, "_stage_selected_audio_files", side_effect=_stage),
            mock.patch.object(acq.recovery_carrier, "get_by_identity", return_value=None),
            mock.patch.object(acq, "jobs"),
            mock.patch.object(acq.beets_adapter, "find_albums_by_releasegroupid_strict", return_value=[]),
            mock.patch.object(acq.beets_adapter, "get_album_strict",
                              side_effect=lambda aid: {"id": aid, "mb_releasegroupid": nc.RGID}),
            mock.patch.object(acq, "acq_retry_library_state",
                              return_value={"action": "queue", "reason": "", "album_id": 1810}),
            mock.patch.object(acq, "validated_downloads_root", return_value=downloads),
            mock.patch.object(acq, "slskd_configured", return_value=True),
            mock.patch.object(acq._AlbumDownloadRun, "_download_slskd_selection", _fake_dl),
            mock.patch.object(acq._AlbumDownloadRun, "_try_direct_sources_after_slskd", _direct),
            mock.patch.object(acq, "_resolve_album_release_for_import", return_value=nc.RELEASE),
            mock.patch.object(acq, "_fetch_mb_release_tracklist",
                              return_value={"ok": True, "tracks": [1, 2], "release_group": nc.RGID}),
            mock.patch.object(acq, "_wanted_tracks_not_in_album",
                              return_value=[{"disc": 1, "track": 2, "title": "The Big Blue",
                                             "mb_trackid": WANTED, "duration_ms": 293000}]),
            mock.patch.object(acq, "_album_folder_for_album_id", return_value="/music/BB/Single"),
            mock.patch.object(acq, "_playlist_download_match",
                              side_effect=_real_identity([_hit(ALBUM_TWIN, "The Big Blue")])),
            mock.patch.object(acq, "_playlist_download_audio_allowed", return_value=True),
            mock.patch.object(acq, "_playlist_stamp_download_tags"),
            mock.patch.object(acq, "_validate_import_source_audio"),
            mock.patch.object(acq, "_start_reimport_disk_job_internal", reimport),
            mock.patch.object(acq, "acquisition_queue_mark_done"),
            mock.patch.object(acq.composite_workflows, "delete_file", side_effect=nc._no_delete),
            mock.patch.object(prs, "_AI_PENDING_FILE", Path(tmp.name, "pending.json")),
            mock.patch.object(prs, "_library_album_ids_for_folder", return_value=[]),
        ]
        started = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])
        jobs = started[2]
        jobs.start_python.return_value.job_id = "job-get"
        body, status = acq.start_album_download(payload)
        self.assertEqual(status, 200, body)
        log = []
        try:
            result = jobs.start_python.call_args[0][0](log, threading.Event())
        except Exception as ex:
            result = ex
        reimport.assert_not_called()
        rows = prs._load_pending_reviews(prune_resolved=False)
        return result, rows, direct_calls, log

    def test_no_fallback(self):
        result, rows, direct, log = self._run(fallback=False, direct_ok=False)
        self.assertTrue(rows, "Review row written")
        self.assertIsInstance(result, dict, f"job raised after queueing Review: {result!r}")
        self.assertEqual(result.get("reason_code"), "queued_for_review", result)

    def test_fallback_direct_fails(self):
        result, rows, direct, log = self._run(fallback=True, direct_ok=False)
        self.assertTrue(rows, "Review row written")
        self.assertIsInstance(result, dict, f"job raised after queueing Review: {result!r} direct={direct}")
        self.assertEqual(result.get("reason_code"), "queued_for_review", result)


if __name__ == "__main__":
    unittest.main()
