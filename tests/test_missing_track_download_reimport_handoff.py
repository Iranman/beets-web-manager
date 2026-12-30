"""The download -> reimport handoff of a missing-track fill, driven end to end
(Al Green "I Can't Get Next to You", 2026-12-29 production acceptance).

The download stage accepted a fingerprint-verified file; the import stage
then refused it. These tests do not call the proof directly: they run the
acquisition's own ``_run_import_job`` -> ``_start_reimport_disk_job_internal``
-> ``start_reimport_disk`` -> ``_resolve_album_release_for_import`` -> folder
preflight -> missing-track proof, with only the providers, Beets and the job
runner faked, and check that the album context, the file's AcoustID hits and
its measured length reach the proof, and that a refusal keeps them in the
job log and the Review row. Synthetic data only; no provider is called."""
import contextlib
import types
import unittest
from unittest import mock

import backend.acquisition_service as acq
import backend.import_service as isvc
import backend.library_service as ls
import tests.test_missing_track_tied_mislink as tied
from tests.test_missing_track_recording_proof import ALBUM_ID, OTHER_REC, RECS, REL, TRACKS
from tests.test_missing_track_tied_mislink import LENGTH_S, OTHER_REC_2, _titled

YTDLP_NAME = "01-02 Two - Synthetic Artist - Two (Official Audio).flac"


class _ReachedFill(Exception):
    """Raised where the job stages the proven file for the fill: the identity
    gate is behind it."""


class HandoffTests(tied._Corroborated):
    def setUp(self):
        super().setUp()
        self.original_names = {}  # yt-dlp: no slskd sidecar
        for n in (4, 5):
            self.hits.pop(self.paths[n])
            __import__("os").remove(self.paths[n])
        staged = self.folder / YTDLP_NAME
        __import__("pathlib").Path(self.paths[2]).rename(staged)
        self.hits.pop(self.paths[2])
        self.staged = str(staged)
        # The production shape: the requested recording at the top score, tied
        # with recordings mislinked to the same fingerprint.
        self.hits[self.staged] = [_titled(RECS[1], "Two"), _titled(OTHER_REC, "Take Me to the River"),
                                  _titled(OTHER_REC_2, "Jesus Is Waiting")]
        self.reviews = []
        self.proof_calls = []

    # -- harness -----------------------------------------------------------
    def _queue(self, folder, suggestion, reason, log=None, **kw):
        self.reviews.append({"folder": folder, "suggestion": dict(suggestion or {}), "reason": reason, **kw})
        if log is not None:
            log.append("  Queued folder for manual Review; no library files were changed.")
        return True

    def _job_patches(self):
        cw = isvc.composite_workflows
        real_proof = isvc._folder_release_preflight.__globals__["_missing_track_recording_proof"]

        def spy_proof(file_hits, **kw):
            self.proof_calls.append({"file_hits": file_hits, **kw})
            return real_proof(file_hits, **kw)

        def run_now(fn, label="", metadata=None):
            log = []
            try:
                self.job = {"status": "completed", "result": fn(log), "log": log}
            except Exception as ex:
                self.job = {"status": "failed", "error": str(ex), "log": log}
            return types.SimpleNamespace(job_id="job-1")

        ms_globals = isvc._folder_release_preflight.__globals__
        return [
            mock.patch.dict(ms_globals, {"_missing_track_recording_proof": spy_proof}),
            mock.patch.object(isvc.jobs, "start_python", side_effect=run_now),
            mock.patch.object(isvc.job_contract, "held", side_effect=lambda *a, **k: contextlib.nullcontext()),
            mock.patch.object(cw, "inspect_import_source", return_value={
                "ok": True, "path": str(self.folder), "audio_file_count": 1}),
            mock.patch.object(isvc, "_pending_review_is_quality_upgrade", return_value=False),
            mock.patch.object(isvc, "_queue_folder_for_manual_review", side_effect=self._queue),
            mock.patch.object(isvc, "_reimport_stage_missing_fill", side_effect=_ReachedFill("staging the fill")),
            mock.patch.object(ls, "_resolve_mb_release_id", side_effect=lambda mbid, log: mbid),
            mock.patch.object(ls, "_mb_release_has_tracks", return_value=True),
            mock.patch.object(ls, "_fetch_mb_release_tracklist", side_effect=self._fetch),
            mock.patch.object(ls, "_mb_release_group_candidates", return_value=[]),
            mock.patch.object(ls, "_folder_import_track_count", return_value=1),
        ]

    def _download_stage_import(self):
        """What the acquisition does after its download verifier accepted the
        file: the real _run_import_job with the run's own request."""
        wanted = [{**TRACKS[1], "duration_ms": int(LENGTH_S * 1000), "artist": "Synthetic Artist"}]
        run = types.SimpleNamespace(
            req=types.SimpleNamespace(forced_albumartist="", existing_album_id=ALBUM_ID,
                                      replace_existing_item_ids=[]),
            log=[], resolved_mbid=REL, cancel_event=None,
            report=lambda *a, **k: None, _recovery_note_import_job=lambda job_id: None)

        def wait(job_id, log, cancel_event, **kw):
            log.extend("  [import] " + line for line in self.job["log"])
            if self.job["status"] == "failed":
                raise RuntimeError(f"import job failed: {self.job['error']}")
            return self.job["result"]

        patches = self._patches() + self._job_patches() + [mock.patch.object(acq, "_wait_for_child_job", wait)]
        for p in patches:
            p.start()
        try:
            try:
                acq._AlbumDownloadRun._run_import_job(run, str(self.folder), wanted, [])
            except RuntimeError:
                pass
        finally:
            for p in reversed(patches):
                p.stop()
        return run.log

    # -- tests ---------------------------------------------------------------
    def test_album_context_hits_and_length_reach_the_proof(self):
        log = self._download_stage_import()
        self.assertTrue(self.proof_calls, log)
        call = self.proof_calls[0]
        self.assertEqual(int(call["album_row"]["id"]), ALBUM_ID)
        self.assertEqual(call["release_id"], REL)
        self.assertEqual([t["mb_trackid"] for t in call["wanted_tracks"]], [RECS[1]])
        self.assertEqual([(p, [h["mb_trackid"] for h in hits]) for p, hits in call["file_hits"]],
                         [(self.staged, [RECS[1], OTHER_REC, OTHER_REC_2])])
        self.assertEqual(call["file_durations"].get(self.staged), LENGTH_S)

    def test_a_proven_fill_passes_the_identity_gate(self):
        log = self._download_stage_import()
        self.assertIn("staging the fill", self.job.get("error", ""), log)
        self.assertTrue(any("Provided MusicBrainz release passed folder tracklist check" in line
                            for line in log), log)
        self.assertEqual(self.reviews, [])

    def test_a_refused_fill_keeps_its_album_and_says_why(self):
        # A different version tied with the target: never set aside.
        self.hits[self.staged].append(_titled("d0000000-0000-0000-0000-0000000000ff", "Two (Live)"))
        log = self._download_stage_import()
        self.assertEqual(self.job["status"], "failed", log)
        self.assertIn("[reason_code=file_unverified]", self.job["error"])
        rejection = next(line for line in log if "Provided MusicBrainz release rejected by" in line)
        self.assertIn("missing-track proof refused (file_unverified", rejection)
        self.assertIn(YTDLP_NAME, rejection)
        self.assertNotIn("acoustid_unavailable", rejection)
        self.assertEqual(len(self.reviews), 1)
        row = self.reviews[0]
        # Approving the row in Review fills album 7, it does not import a new album.
        self.assertEqual(row["existing_album_id"], ALBUM_ID)
        self.assertTrue(row["suggestion"].get("missing_track_review"))
        proof = row["evidence"]["preflight"]["missing_track_proof"]
        self.assertEqual(proof["reason_code"], "file_unverified")
        refused = proof["refused_file"]
        self.assertEqual(refused["file"], YTDLP_NAME)
        self.assertEqual(refused["measured_length_s"], LENGTH_S)
        self.assertIn("another version", refused["detail"])
        self.assertIn(RECS[1], [h["recording_id"] for h in refused["acoustid_hits"]])

    def test_weakly_sourced_target_is_refused_with_the_reason(self):
        # The strong links alone name another song: Review, and the row says so.
        self.hits[self.staged] = [_titled(RECS[1], "Two", sources=25, weak_sources=True),
                                  _titled(OTHER_REC, "Take Me to the River", sources=135)]
        self._download_stage_import()
        self.assertEqual(self.job["status"], "failed")
        refused = self.reviews[0]["evidence"]["preflight"]["missing_track_proof"]["refused_file"]
        self.assertIn("strongly sourced", refused["detail"])
        self.assertEqual([h["sources"] for h in refused["acoustid_hits"]], [25, 135])


if __name__ == "__main__":
    unittest.main()
