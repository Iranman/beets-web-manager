"""QA #961 B1: a per-row Get on an existing album has no recovery carrier
(the payload names no tracks; the missing ones are resolved server-side). A
requested-track file retained on a REVIEW verdict must land in Review, survive
the orphan staging sweep, and never import.

Production shape: job bd0e9532, "The Big Blue" (wanted recording 8c2f0a71) on
album 1810, AcoustID 97% naming the album recording 0e7cb5be. Synthetic data;
no network, no Beets.
"""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.test_requested_track_review_retained import ALBUM_TWIN, WANTED, _hit, _real_identity

acq = pending_review_store = recovery_service = None

RGID = "967158ba-9057-4520-9056-39d7866dd586"
RELEASE = "c3c70b8e-7bfe-459d-8bbd-b18b8b305c05"


def setUpModule():
    global acq, pending_review_store, recovery_service
    import app  # noqa: F401  -- loads the module family in order
    import backend.acquisition_service as acq
    import backend.pending_review_store as pending_review_store
    import backend.recovery_service as recovery_service
    import tests.test_requested_track_review_retained as shared
    shared.setUpModule()


def _no_delete(path):
    raise AssertionError(f"retained file must not be deleted: {path}")


class NoCarrierGetEndsInReview(unittest.TestCase):
    PAYLOAD = {"artist": "The Brookes Brothers", "album": "In Your Eyes / The Big Blue", "year": "2011",
               "method": "ytdlp", "auto_import": True, "existing_album_id": 1810, "mb_releasegroupid": RGID}

    def _run_job(self, *, queue_ok=True):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        downloads = Path(tmp.name, "downloads").resolve()
        downloads.mkdir(parents=True)

        def _fake_ytdlp(artist, album, year, yt_dir, log, tracks=None, *a, **k):
            Path(yt_dir).mkdir(parents=True, exist_ok=True)
            (Path(yt_dir) / "02 The Big Blue.mp3").write_bytes(b"x")
            return 1

        reimport = mock.Mock(return_value="imp-1")
        patches = [
            mock.patch.dict("os.environ", {"RECOVERY_CARRIER_STATE_DIR": str(Path(tmp.name, "carriers"))}),
            mock.patch.object(acq, "jobs"),
            mock.patch.object(acq.beets_adapter, "find_albums_by_releasegroupid_strict", return_value=[]),
            mock.patch.object(acq.beets_adapter, "get_album_strict",
                              side_effect=lambda aid: {"id": aid, "mb_releasegroupid": RGID}),
            mock.patch.object(acq, "acq_retry_library_state",
                              return_value={"action": "queue", "reason": "", "album_id": 1810}),
            mock.patch.object(acq, "validated_downloads_root", return_value=downloads),
            mock.patch.object(acq, "slskd_configured", return_value=False),
            mock.patch.object(acq, "_resolve_album_release_for_import", return_value=RELEASE),
            mock.patch.object(acq, "_fetch_mb_release_tracklist",
                              return_value={"ok": True, "tracks": [1, 2], "release_group": RGID}),
            mock.patch.object(acq, "_wanted_tracks_not_in_album",
                              return_value=[{"disc": 1, "track": 2, "title": "The Big Blue",
                                             "mb_trackid": WANTED, "duration_ms": 293000}]),
            mock.patch.object(acq, "_album_folder_for_album_id", return_value="/music/BB/Single"),
            mock.patch.object(acq, "_ytdlp_missing_tracks_download", side_effect=_fake_ytdlp),
            mock.patch.object(acq, "_ytdlp_album_download", side_effect=_fake_ytdlp),
            mock.patch.object(acq, "_playlist_download_match",
                              side_effect=_real_identity([_hit(ALBUM_TWIN, "The Big Blue")])),
            mock.patch.object(acq, "_playlist_download_audio_allowed", return_value=True),
            mock.patch.object(acq, "_playlist_stamp_download_tags"),
            mock.patch.object(acq, "_validate_import_source_audio"),
            mock.patch.object(acq, "_start_reimport_disk_job_internal", reimport),
            mock.patch.object(acq, "acquisition_queue_mark_done"),
            mock.patch.object(acq.composite_workflows, "delete_file", side_effect=_no_delete),
            mock.patch.object(pending_review_store, "_AI_PENDING_FILE", Path(tmp.name, "pending.json")),
            mock.patch.object(pending_review_store, "_library_album_ids_for_folder",
                              return_value=[] if queue_ok else None,
                              side_effect=None if queue_ok else RuntimeError("engine down")),
        ]
        started = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])
        jobs = started[1]
        jobs.start_python.return_value.job_id = "job-get"
        body, status = acq.start_album_download(self.PAYLOAD)
        self.assertEqual(status, 200, body)
        self.assertEqual(jobs.start_python.call_args.kwargs["metadata"].get("recovery_carrier_id", ""), "")
        log = []
        result = jobs.start_python.call_args[0][0](log, threading.Event())
        reimport.assert_not_called()
        return result, list(downloads.rglob("02 The Big Blue.mp3")), log

    def test_candidate_verdict_waits_in_review_and_survives_sweep(self):
        result, survivors, log = self._run_job()
        self.assertEqual(result.get("outcome"), "review", result)
        self.assertEqual(result.get("reason_code"), "queued_for_review")
        self.assertIn("waiting in Review", acq.acquisition_batch.failure_reason("queued_for_review"))
        self.assertEqual(len(survivors), 1, log)
        folder = str(survivors[0].parent)
        rows = pending_review_store._load_pending_reviews(prune_resolved=False)
        row = next(r for r in rows if os.path.realpath(r.get("path", "")) == os.path.realpath(folder))
        sug = row.get("suggestion") or {}
        self.assertFalse(sug.get("mb_valid"), "the Review row must not be importable as-is")
        self.assertEqual(sug.get("mb_albumid"), "", "the release is a hint only, never an accepted match")
        # N1: an approved import must add the track to album 1810, not make a new album.
        self.assertEqual(sug.get("existing_album_ids"), [1810])
        from backend.import_review_service import _import_review_payload_from_pending_item
        self.assertEqual(_import_review_payload_from_pending_item(row)["existing_album_id"], 1810)
        # Album 1810 being healthy must not prune the row: the folder holds the track it lacks.
        with mock.patch.object(pending_review_store, "_review_album_is_resolved", return_value=True):
            self.assertFalse(pending_review_store._pending_review_item_is_resolved(row))

        root = os.path.realpath(str(survivors[0].parent.parent))
        old = time.time() - recovery_service.ORPHAN_MIN_AGE_S - 3600
        os.utime(folder, (old, old))
        with mock.patch.object(recovery_service, "_staging_root", return_value=root), \
                mock.patch.object(recovery_service, "_live_carrier_prefixes", return_value={}), \
                mock.patch("backend.slskd.app_download_marker_valid", return_value=True), \
                mock.patch("backend.composite_workflows.delete_file", side_effect=_no_delete):
            summary = recovery_service.reconcile_orphan_staging_folders(log=[])
        self.assertGreaterEqual(summary["kept_in_review"], 1, summary)
        self.assertTrue(survivors[0].exists())

    def test_review_queue_failure_is_reported_not_staged(self):
        result, survivors, _log = self._run_job(queue_ok=False)
        self.assertEqual(result.get("outcome"), "failed", result)
        self.assertEqual(result.get("reason_code"), "review_unavailable_kept")
        self.assertNotIn("nothing was downloaded", acq.acquisition_batch.failure_reason("review_unavailable_kept"))
        self.assertEqual(len(survivors), 1, "the file is still never deleted by the download gate")


if __name__ == "__main__":
    unittest.main()
