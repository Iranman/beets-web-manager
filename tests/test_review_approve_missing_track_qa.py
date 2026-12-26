"""Independent QA for PR #965: approving a missing-track Review row.

Runs the real AcoustID verdict (verify_audio_against_request) instead of a
canned one, so a remix, a live version or an instrumental is judged by the
canonical version-marker rule, and checks what a refusal leaves behind.
"""
import types
import unittest
from unittest import mock

import backend.import_service as isvc
from backend.matching.recording import verify_audio_against_request as real_verify
from tests.test_review_approve_missing_track import IMPORTED, EXISTING, ConfirmImportTests, _Harness


def _hit(title, rec, score=95):
    return {"mb_trackid": rec, "title": title, "artist": "Brookes Brothers", "score": score}


class RealVerdictTests(_Harness):
    def setUp(self):
        super().setUp()
        self.hits = []
        for name, kw in (
            ("verify_audio_against_request", {"side_effect": real_verify}),
            ("_acoustid_lookup_cached_outcome", {"side_effect": lambda _p: types.SimpleNamespace(data=list(self.hits))}),
        ):
            patcher = mock.patch.object(isvc, name, **kw)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_other_version_is_refused_even_after_approval(self):
        for title in ("The Big Blue (Remix)", "The Big Blue (Live)", "The Big Blue (Instrumental)"):
            with self.subTest(title=title):
                self.items.pop(IMPORTED, None)
                self.reviews.clear(); self.removed.clear(); self.deleted.clear()
                self.hits = [_hit(title, "rec-version")]
                job = self._reimport()
                self.assertEqual(job["status"], "failed", job)
                self.assertNotIn(IMPORTED, self.items)  # refused before any import (B1)
                self.assertEqual(self.reviews, [])  # the stored row stays as it was
                self.assertEqual(self.deleted, [])
                self.assertNotIn(self.src, self.removed)
                self.assertEqual({r["mb_trackid"] for r in self.items[EXISTING]}, {"rec-1"})

    def test_same_song_other_recording_merges_on_approval(self):
        self.hits = [_hit("The Big Blue", "rec-dup")]
        self._assert_filled(self._reimport())

    def test_refusal_on_approve_imports_nothing(self):
        # B1: the verdict runs on the source before any import, so a REJECT
        # leaves no one-track album, and the file and its row stay.
        self.hits = [_hit("The Big Blue (Remix)", "rec-version")]
        job = self._reimport()
        self.assertEqual(job["status"], "failed", job)
        self.assertNotIn(IMPORTED, self.items)
        self.assertEqual(self.planned, {})
        self.assertIn("Nothing was imported", job.get("error", ""))
        self.assertNotIn(self.src, self.removed)

    def test_acoustid_outage_on_approve_imports_nothing(self):
        with mock.patch.object(isvc, "acoustid_failure_status", return_value="rate_limited"), \
                mock.patch.dict(isvc.ACOUSTID_FAILURE_MESSAGES, {"rate_limited": "AcoustID rate limited."}):
            job = self._reimport()
        self.assertEqual(job["status"], "failed", job)
        self.assertNotIn(IMPORTED, self.items)
        self.assertEqual(self.planned, {})


class ForgeTests(_Harness):
    def test_client_cannot_name_another_album(self):
        # The body names album 77; the stored row says 1810: no relaxation.
        job = self._reimport(existing_album_id=77)
        self.assertNotEqual(job["status"], "completed")
        self.assertNotEqual(self.planned.get("existing_album_id"), EXISTING)

    def test_review_flags_in_body_are_ignored(self):
        resp, code = isvc.start_reimport_disk(
            {"aldir": self.src, "mb_albumid": "11111111-1111-1111-1111-111111111111",
             "existing_album_id": EXISTING, "wanted_tracks": [{"disc": 1, "track": 2, "mb_trackid": "rec-2"}],
             "skip_import_lock": True, "review_confirmed_fill": True, "human_review": True,
             "human_confirmed": True})
        job = self.jobs[resp["job_id"]]
        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(self.deleted, [])


class AutoImportTests(ConfirmImportTests):
    def test_auto_import_payload_gets_no_fill(self):
        with mock.patch.object(isvc, "_start_reimport_disk_job_internal") as child:
            resp, code = isvc.start_folder_import_with_id({
                "path": self.src, "mb_albumid": "11111111-1111-1111-1111-111111111111",
                "mb_releasegroupid": "22222222-2222-2222-2222-222222222222",
                "selected_source_files": [self.file], "auto_import": True, "queue_review": True})
            self.assertEqual(code, 200, resp)
            self.assertIn(self.jobs[resp["job_id"]]["status"], ("completed", "failed"))
            for call in child.call_args_list:
                self.assertFalse(call.kwargs.get("review_confirmed_fill"))


if __name__ == "__main__":
    unittest.main()
