"""#520: Import All must not import a discovered match whose release
preflight failed, and the AcoustID fingerprint shortcut states its identity
decision explicitly instead of leaving ``identity_validated`` unset.

Synthetic identities only; no network, no OpenAI call.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.ai_service as ai_service
import backend.recovery_carrier as recovery_carrier
import routes_library
import tests.test_missing_track_recording_proof as mtp

REL = "083b9009-2222-2222-2222-222222222222"
RG = "37cb4a72-1111-1111-1111-111111111111"
_CAND = {"mb_albumid": REL, "mb_releasegroupid": RG, "album": "Forever",
         "artist": "Someone Else", "year": "1996", "tracks": 9, "country": "US",
         "score": 100, "label": "x", "formats": ["CD"]}

# Not "severe" (matches >= min_required), so confidence only drops high -> medium
# and the old Import All gate accepted it.
_FAILED_PF = {"ok": False, "matches": 7, "expected": 9, "audio_count": 9,
              "min_required": 6, "artist_ok": False, "artist_score": 0.1,
              "error": "", "examples": []}
_OK_PF = dict(_FAILED_PF, ok=True, matches=9, artist_ok=True, artist_score=1.0)
_WANTED = [{"mb_trackid": "c0000000-0000-0000-0000-000000000002", "title": "Two", "track": 2, "disc": 1}]


def _accepted(sug, ok=True):
    return routes_library._import_all_discovery_accepted({"ok": ok, "suggestion": sug})


class FingerprintShortcutThroughImportAllGate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.preflight_mock = mock.Mock()

    def _run(self, preflight, existing_album_id=0, fingerprint_hits=None, wanted_tracks=None, cand=_CAND):
        ev = {"audio_files": [str(self.folder / "01.flac")], "folder_track_count": 9,
              "nested_audio_count": 0, "guessed_artist": "Folder Artist",
              "guessed_artist_mbid": "", "guessed_album": "Forever",
              "guessed_year": "1996", "track_lines": [], "filenames": ["01.flac"]}
        patches = [
            mock.patch.object(ai_service, "_ai_api_key", return_value=""),
            mock.patch.object(ai_service, "_build_folder_evidence", return_value=ev),
            mock.patch.object(ai_service, "_resolve_import_review_source_path",
                              return_value=(self.folder, None)),
            mock.patch.object(ai_service, "_acoustid_multi_file",
                              return_value={REL: 3} if fingerprint_hits is None else fingerprint_hits),
            mock.patch.object(ai_service, "_acoustid_lookup_cached_outcome", return_value=None),
            mock.patch.object(ai_service, "_mb_release_search", return_value=[dict(cand)]),
            mock.patch.object(ai_service, "_mb_release_search_by_folder_tracks", return_value=[]),
            mock.patch.object(ai_service, "_fetch_mb_release_candidate", return_value={}),
            mock.patch.object(ai_service, "_score_mb_release_candidate",
                              side_effect=lambda ev, c: {"total": 0.9}),
            mock.patch.object(ai_service, "_run_ai_release_preflight", self.preflight_mock),
            mock.patch.object(ai_service, "_ai_match_evidence_packet", return_value={}),
            mock.patch.object(recovery_carrier, "load_for_folder", return_value=None),
        ]
        self.preflight_mock.return_value = dict(preflight)
        for p in patches:
            p.start()
        try:
            if existing_album_id:
                return ai_service._ai_suggest_folder_internal(
                    str(self.folder), existing_album_id=existing_album_id,
                    wanted_tracks=wanted_tracks)
            return ai_service._ai_suggest_folder_internal(str(self.folder))
        finally:
            for p in reversed(patches):
                p.stop()

    def test_repair_preflight_is_judged_against_the_existing_album(self):
        # QA N3: a partial repair folder must get the same existing-album
        # preflight the repair job uses, or Import All refuses it first.
        for hits in (None, {}):  # fingerprint shortcut, then the MusicBrainz path
            with self.subTest(fingerprint_hits=hits):
                self.preflight_mock.reset_mock()
                self._run(_OK_PF, existing_album_id=42, fingerprint_hits=hits, wanted_tracks=_WANTED)
                self.preflight_mock.assert_called_with(str(self.folder), REL, 42, _WANTED)

    def test_new_folder_preflight_has_no_existing_album(self):
        self._run(_OK_PF)
        self.preflight_mock.assert_called_with(str(self.folder), REL, 0, None)

    def test_shortcut_sets_identity_fields_explicitly(self):
        sug = self._run(_OK_PF, cand=dict(_CAND, artist="Folder Artist"))["suggestion"]
        self.assertIn("AcoustID", sug["reason"])
        self.assertIs(sug["identity_validated"], True)
        self.assertEqual(sug["candidate_identity_error"], "")

    def test_shortcut_applies_the_artist_gate(self):
        # Fingerprint hits do not outrank a wrong folder artist (#1041 QA).
        out = self._run(_OK_PF)
        self.assertIs(out["suggestion"]["identity_validated"], False)
        self.assertIn("artist mismatch", out["suggestion"]["candidate_identity_error"])
        self.assertFalse(routes_library._import_all_discovery_accepted(out))

    def test_failed_preflight_is_refused_by_import_all(self):
        out = self._run(_FAILED_PF, cand=dict(_CAND, artist="Folder Artist"))
        sug = out["suggestion"]
        self.assertEqual(sug["confidence"], "medium")  # was enough to pass before #520
        self.assertIs(sug["identity_validated"], True)
        self.assertIs(sug["preflight"]["ok"], False)
        self.assertFalse(routes_library._import_all_discovery_accepted(out))

    def test_passing_preflight_is_accepted(self):
        out = self._run(_OK_PF, cand=dict(_CAND, artist="Folder Artist"))
        self.assertEqual(out["suggestion"]["confidence"], "high")
        self.assertTrue(routes_library._import_all_discovery_accepted(out))

    def test_acoustid_mismatch_on_a_passing_preflight_is_refused(self):
        # Tracklist and artist pass, but the fingerprints name another release.
        mismatch = dict(_OK_PF, acoustid_mismatch=True)
        same_artist = dict(_CAND, artist="Folder Artist")
        for hits in (None, {}):  # fingerprint shortcut, then the MusicBrainz path
            with self.subTest(fingerprint_hits=hits):
                out = self._run(mismatch, fingerprint_hits=hits, cand=same_artist)
                sug = out["suggestion"]
                self.assertIs(sug["identity_validated"], True)
                self.assertEqual(sug["confidence"], "low")
                self.assertIn("AcoustID points to a different release", sug["reason"])
                self.assertFalse(routes_library._import_all_discovery_accepted(out))


class ImportAllRouteHonoursGate(unittest.TestCase):
    """Drives /api/library/import-all so the route's use of the gate is covered."""
    BASE = {"mb_albumid": REL, "mb_valid": True, "confidence": "medium", "album": "X",
            "albumartist": "A", "identity_validated": True, "candidate_identity_error": "",
            "reason": "Preflight failed for A - X: 7/9 release track(s) matched; artist check failed."}

    def _run(self, sug, **album):
        import app as app_module
        jobs = []
        self.suggest = mock.Mock(return_value={"ok": True, "suggestion": sug})

        def start_job(fn, **_kw):
            jobs.append(fn)
            return {"ok": True}, 200

        queue, reimport = mock.Mock(return_value=True), mock.Mock(return_value="child")
        with mock.patch.object(app_module, "_security_auth_disabled", return_value=True), \
                mock.patch.multiple(
                    routes_library,
                    _start_job=start_job,
                    _queue_folder_for_manual_review=queue,
                    _start_reimport_disk_job_internal=reimport,
                    _wait_for_child_job=mock.Mock(return_value={"status": "ok"}),
                    _invalidate_lib_cache=mock.Mock(),
                    _library_import_all_write_last=mock.Mock(),
                    _ai_suggest_folder_internal=self.suggest,
                ):
            app_module.app.test_client().post(
                "/api/library/import-all", headers={"X-Requested-With": "XMLHttpRequest"},
                json={"albums": [{"aldir": "/downloads/x", "artist": "A", **album}]})
            self.assertEqual(len(jobs), 1)
            jobs[0]([])
        return queue, reimport

    def test_failed_preflight_goes_to_review_with_detailed_reason(self):
        queue, reimport = self._run({**self.BASE, "preflight": {"ok": False, "error": ""}})
        reimport.assert_not_called()
        self.assertEqual(queue.call_args.args[2], self.BASE["reason"])

    def test_failed_preflight_error_is_named_without_reason(self):
        queue, reimport = self._run({**self.BASE, "reason": "",
                                     "preflight": {"ok": False, "error": "Folder has 12 files"}})
        reimport.assert_not_called()
        self.assertEqual(queue.call_args.args[2], "Preflight failed: Folder has 12 files")

    def test_identity_error_takes_precedence(self):
        queue, reimport = self._run({**self.BASE, "identity_validated": False,
                                     "candidate_identity_error": "Rejected: artist mismatch.",
                                     "preflight": {"ok": False}})
        reimport.assert_not_called()
        self.assertEqual(queue.call_args.args[2], "Rejected: artist mismatch.")

    def test_passing_preflight_reimports(self):
        queue, reimport = self._run({**self.BASE, "preflight": {"ok": True}})
        queue.assert_not_called()
        reimport.assert_called_once()
        self.suggest.assert_called_once_with("/downloads/x", existing_album_id=0, wanted_tracks=None)

    def test_repair_discovery_gets_the_existing_album(self):
        # QA N3: the same existing album and wanted tracks the repair job is given.
        _queue, reimport = self._run({**self.BASE, "preflight": {"ok": True}},
                                     existing_album_id=42, wanted_tracks=_WANTED)
        self.suggest.assert_called_once_with("/downloads/x", existing_album_id=42,
                                             wanted_tracks=reimport.call_args.kwargs["wanted_tracks"])
        self.assertEqual(reimport.call_args.kwargs["existing_album_id"], 42)
        self.assertEqual([t["mb_trackid"] for t in reimport.call_args.kwargs["wanted_tracks"]],
                         [_WANTED[0]["mb_trackid"]])


class RealPreflightForMissingTrackFill(mtp._Fixture):
    """Album 7 holds tracks 1 and 3; the folder has 2, 4 and 5 (fixture in
    test_missing_track_recording_proof). Runs the real release preflight."""

    def _discovery_preflight(self, wanted):
        return self._run(ai_service._run_ai_release_preflight, str(self.folder), mtp.REL,
                         mtp.ALBUM_ID, wanted)

    def test_wanted_tracks_let_a_proven_fill_pass_discovery(self):
        pre = self._discovery_preflight(mtp._wanted(2, 4, 5))
        self.assertTrue(pre["ok"], pre.get("missing_track_proof"))
        self.assertTrue(routes_library._import_all_discovery_accepted(
            {"ok": True, "suggestion": {"mb_albumid": mtp.REL, "mb_valid": True, "confidence": "high",
                                        "identity_validated": True, "preflight": pre}}))

    def test_without_wanted_tracks_the_same_fill_is_refused(self):
        # What discovery did before: Import All sent a valid fill to Review.
        for wanted in (None, []):
            with self.subTest(wanted=wanted):
                self.assertFalse(self._discovery_preflight(wanted)["ok"])

    def test_unproven_file_still_refused(self):
        self.hits[self.paths[2]] = []
        pre = self._discovery_preflight(mtp._wanted(2, 4, 5))
        self.assertFalse(pre["ok"])
        self.assertEqual(pre["missing_track_proof"]["reason_code"], "file_unverified")


class ImportAllDiscoveryGate(unittest.TestCase):
    BASE = {"mb_albumid": REL, "mb_valid": True, "confidence": "high",
            "identity_validated": True, "preflight": {"ok": True}}

    def test_accepts_clean_match(self):
        self.assertTrue(_accepted(dict(self.BASE)))

    def test_missing_preflight_left_to_job(self):
        sug = dict(self.BASE)
        sug.pop("preflight")
        self.assertTrue(_accepted(sug))

    def test_preflight_note_reports_a_mismatch_as_failed(self):
        note = ai_service._ai_preflight_note(dict(_OK_PF, acoustid_mismatch=True))
        self.assertTrue(note.startswith("Preflight failed"), note)
        self.assertTrue(ai_service._ai_preflight_note(_OK_PF).startswith("Preflight passed"))

    def test_refusals(self):
        for change in ({"preflight": {"ok": False}}, {"identity_validated": False},
                       {"preflight": {"ok": True, "acoustid_mismatch": True}},
                       {"mb_valid": False}, {"confidence": "low"}, {"mb_albumid": " "}):
            with self.subTest(change=change):
                self.assertFalse(_accepted({**self.BASE, **change}))
        self.assertFalse(_accepted(dict(self.BASE), ok=False))
        self.assertFalse(routes_library._import_all_discovery_accepted({"ok": True}))
        self.assertFalse(routes_library._import_all_discovery_accepted(None))


class ReimportDiskRoutesAcoustidMismatchToReview(unittest.TestCase):
    """The repair job itself never imports a folder whose fingerprints name
    another release, even when its tracklist passed."""

    def test_passing_preflight_with_mismatch_goes_to_review(self):
        import tests.test_import_jobs_characterization as chz
        spec = dict(payload=chz._existing(), overrides={
            "_folder_release_preflight": dict(chz.FULL, acoustid_mismatch=True)})
        out = chz._run("reimport", spec)
        self.assertIn("queued for Review", out["error"][1])
        calls = [t[1] for t in out["trace"] if t[0] == "call"]
        self.assertIn("_queue_folder_for_manual_review", calls)
        self.assertFalse([c for c in calls if c.startswith("cw.") and c not in (
            "cw.inspect_import_source", "cw.get_album")], calls)
        review = next(t for t in out["trace"] if t[1] == "_queue_folder_for_manual_review")
        self.assertIn("AcoustID fingerprints point to a different release", review[2][2])


if __name__ == "__main__":
    unittest.main()
