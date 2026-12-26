"""WB-01 review-queue truthfulness (Q1 D06, PD-08, PD-09, Q1b-D03/D04/D05).

- Q1 D06 / PD-08: review rows showed the folder name as the artist, 0 tracks
  and year 0 although the files carry tags; a "_beets_missing_import" staging
  parent became the artist "beets missing import".
- PD-09: every row said "Pending AI" while the AI provider answered HTTP 402
  (and on QA AI was not configured at all).
- Q1b-D04: "Auto-import eligible" stayed on a row whose Stage 2b import had
  already failed.
- Q1b-D05: the ranked candidate said "0/9 verified" while validation said 8 of
  9 matched; the card now gets the matched count too.
- Q1b-D03: "no candidates" with no metadata-source plugin loaded named the
  wrong cause.
Synthetic data only; no provider is called."""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests.test_import_batch_phase_b as pb


def setUpModule():
    pb.setUpModule()
    os.environ["BEETS_WEB_AUTH_DISABLED"] = "1"
    global APP, ai, irs, ls, pbnd
    import app as APP  # noqa: N811
    import backend.ai_service as ai
    import backend.import_review_service as irs
    import backend.library_service as ls
    import backend.provider_boundary as pbnd


RG = "37cb4a72-9766-4f32-96a9-33086b552356"
REL = "10000000-0000-0000-0000-000000000112"


class ReviewSuggestionFieldsTests(unittest.TestCase):
    def test_no_candidate_row_uses_the_folders_own_tags(self):
        ev = {"guessed_artist": "21 Savage", "guessed_album": "The Slaughter Tape", "guessed_year": "2015",
              "folder_track_count": 14, "nested_audio_count": 0, "total_audio_count": 14}
        with mock.patch.object(ai, "_build_folder_evidence", return_value=ev):
            s = ai._ai_batch_review_suggestion("/downloads/21 Savage - The Slaughter Tape (2015)", "", {})
        # Was: artist = album = the full folder name, no year, no track count.
        self.assertEqual((s["albumartist"], s["album"], s["year"], s["track_count"]),
                         ("21 Savage", "The Slaughter Tape", "2015", 14))
        self.assertEqual((s["mb_albumid"], s["mb_releasegroupid"]), ("", ""))

    def test_track_count_prefers_the_identification_count(self):
        ev = {"guessed_artist": "112", "guessed_album": "Forever", "guessed_year": "",
              "folder_track_count": 9, "nested_audio_count": 0}
        identity = {"candidates": [], "auto_import": {"reasons": ["no_candidates"]},
                    "evidence_capabilities": {"audio_files": 9}}
        with mock.patch.object(ai, "_build_folder_evidence", return_value=ev):
            s = ai._ai_batch_review_suggestion("/downloads/112 - Forever", "no_strong_match", identity)
        self.assertEqual((s["albumartist"], s["track_count"]), ("112", 9))

    def test_underscore_staging_parent_is_not_an_artist(self):
        tmp = Path(tempfile.mkdtemp(prefix="bwm_wb01_stage_", dir=os.getcwd())).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        folder = tmp / "_beets_missing_import" / "Part III"
        folder.mkdir(parents=True)
        (folder / "07 Song.flac").write_bytes(b"x")
        with mock.patch.object(ls, "_resolve_import_review_source_path", return_value=(folder, "")):
            ev = ls._build_folder_evidence(str(folder))
        self.assertNotIn("beets missing import", ev["guessed_artist"].lower())


def _cand(*, allowed=True, verified=0, matched=0, total=9):
    canonical = {"score": 0.58, "target_tracks_matched": matched, "track_alignment": {"assignments": []}}
    return {"release_group_id": RG, "representative_release_id": REL, "deterministic_rank": 1, "ai_rank": None,
            "matching_decision": {"evidence": {"canonical_match": canonical}},
            "evidence": {"action_allowed": allowed, "local_tracks_verified": verified, "local_tracks_total": total,
                         "conflicts": [], "review_reasons": [], "sources": ["musicbrainz_search"]}}


class AltCandidatesTests(unittest.TestCase):
    def test_coverage_reports_matched_beside_verified(self):
        evidence = {"deterministic_decision": {"candidates": [_cand(allowed=False, verified=0, matched=8)],
                                               "auto_import": {"eligible": False, "reasons": ["no_release_group_verified"]}}}
        out = irs.serialize_review_alt_candidates(evidence)
        self.assertEqual(out["candidates"][0]["coverage"],
                         {"local_tracks_verified": 0, "local_tracks_total": 9, "local_tracks_matched": 8})

    def test_failed_stage_2b_is_not_auto_import_eligible(self):
        evidence = {"deterministic_decision": {"candidates": [_cand(verified=9, matched=9)],
                                               "auto_import": {"eligible": True, "reasons": []}},
                    "stage2b_error": "Beets found no candidate for the pinned release"}
        verdict = irs.serialize_review_alt_candidates(evidence)["auto_import"]
        self.assertIs(verdict["eligible"], False)
        self.assertIn("automatic_import_failed", verdict["reasons"])
        self.assertIn("pinned release", verdict["automatic_import_error"])

    def test_eligible_verdict_without_a_failure_is_unchanged(self):
        evidence = {"deterministic_decision": {"candidates": [_cand(verified=9, matched=9)],
                                               "auto_import": {"eligible": True, "reasons": []}}}
        self.assertIs(irs.serialize_review_alt_candidates(evidence)["auto_import"]["eligible"], True)


class AiAvailabilityTests(unittest.TestCase):
    def setUp(self):
        pbnd.reset_provider_health()
        self.addCleanup(pbnd.reset_provider_health)

    def test_not_configured(self):
        with mock.patch.object(irs, "_ai_api_key", return_value=""):
            st = irs.review_ai_availability()
        self.assertEqual((st["available"], st["code"]), (False, "not_configured"))
        self.assertIn("no review item is waiting on AI", st["reason"])

    def test_provider_refused_with_402(self):
        pbnd._record("ai", pbnd.ProviderOutcome.REJECTED, attempts=1, status_code=402, message="payment required")
        with mock.patch.object(irs, "_ai_api_key", return_value="configured"):
            st = irs.review_ai_availability()
        self.assertEqual((st["available"], st["code"]), (False, "rejected"))
        self.assertIn("HTTP 402", st["reason"])
        self.assertIn("credit", st["next_step"])

    def test_outage(self):
        pbnd._record("ai", pbnd.ProviderOutcome.UNAVAILABLE, attempts=1)
        with mock.patch.object(irs, "_ai_api_key", return_value="configured"):
            self.assertEqual(irs.review_ai_availability()["code"], "unavailable")

    def test_working(self):
        pbnd._record("ai", pbnd.ProviderOutcome.CONFIRMED, attempts=1, status_code=200)
        with mock.patch.object(irs, "_ai_api_key", return_value="configured"):
            self.assertTrue(irs.review_ai_availability()["available"])


class ReviewQueueRowTests(unittest.TestCase):
    def test_row_status_tracks_year_and_ai_status(self):
        item = {"path": "/downloads/112 - Forever", "folder_name": "112 - Forever", "added_at": 1,
                "suggestion": {"albumartist": "112", "album": "Forever", "year": "1999", "track_count": 9},
                "evidence": {}}
        client = APP.app.test_client()
        with mock.patch("routes_import._load_pending_reviews", return_value=[item]), \
                mock.patch("routes_import._import_skipped_items", return_value=[]), \
                mock.patch("routes_import._review_rows_for_stuck_recovery_carriers", return_value=([], False)), \
                mock.patch.object(irs, "_ai_api_key", return_value=""):
            body = client.get("/api/import/review-queue").get_json()
        row = body["items"][0]
        # Was: status "Pending AI", tracks 0, year as stored (often 0).
        self.assertEqual((row["status"], row["status_key"]), ("Needs match", "pending_ai"))
        self.assertEqual((row["artist"], row["tracks"], row["year"]), ("112", 9, 1999))
        self.assertEqual(body["counts"]["pending_ai"], 1)
        self.assertEqual(body["ai_status"]["code"], "not_configured")

    def test_cover_art_url_only_when_the_release_art_cache_holds_it(self):
        # Submissions asked /api/release-art-cache/<rgid> for every row and got
        # ~22 404s per view; the row now carries a URL only for cached art.
        cached_rg = "47cb4a72-9766-4f32-96a9-33086b552356"
        items = [{"path": f"/downloads/{rg}", "folder_name": rg, "added_at": n,
                  "suggestion": {"album": rg, "mb_releasegroupid": rg}, "evidence": {}}
                 for n, rg in enumerate((RG, cached_rg))]
        cache = {cached_rg: {"url": f"/api/release-art-cache/{cached_rg}?v=1"}}
        client = APP.app.test_client()
        with mock.patch("routes_import._load_pending_reviews", return_value=items), \
                mock.patch("routes_import._import_skipped_items", return_value=[]), \
                mock.patch("routes_import._review_rows_for_stuck_recovery_carriers", return_value=([], False)), \
                mock.patch("routes_import._release_art_cache_info", side_effect=lambda m: cache.get(m, {})), \
                mock.patch.object(irs, "_ai_api_key", return_value=""):
            rows = {r["mb_releasegroupid"]: r for r in client.get("/api/import/review-queue").get_json()["items"]}
        self.assertEqual(rows[cached_rg]["cover_art_url"], f"/api/release-art-cache/{cached_rg}?v=1")
        self.assertNotIn("cover_art_url", rows[RG])


    def test_row_shows_the_files_tags_and_the_candidate_separately(self):
        # #894 review item 4: tags, folder name and candidate all disagree; the
        # row shows the files' own tags, the candidate's names beside them.
        tmp = Path(tempfile.mkdtemp(prefix="bwm_wb01_tags_", dir=os.getcwd())).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        folder = tmp / "Some Uploader" / "Totally Different Folder Name"
        folder.mkdir(parents=True)
        for i in range(3):
            (folder / f"0{i + 1} Song.flac").write_bytes(b"x")
        tags = {"albumartist": "112", "artist": "112 feat. Someone", "album": "Part III", "year": "2001",
                "title": "Song", "track": "1"}
        identity = {"auto_import": {"eligible": False, "reasons": ["no_release_group_verified"]},
                    "candidates": [{"release_group_id": RG, "representative_release_id": REL,
                                    "evidence": {"preflight": {"release_artist": "Someone Else",
                                                               "release_title": "Other Album"}}}]}
        with mock.patch.object(ls, "_resolve_import_review_source_path", return_value=(folder, "")), \
                mock.patch.object(ls, "_read_file_media_tags", return_value=tags):
            suggestion = ai._ai_batch_review_suggestion(str(folder), "no_strong_match", identity)
        item = {"path": str(folder), "folder_name": folder.name, "added_at": 1, "suggestion": suggestion,
                "evidence": {}}
        client = APP.app.test_client()
        with mock.patch("routes_import._load_pending_reviews", return_value=[item]), \
                mock.patch("routes_import._import_skipped_items", return_value=[]), \
                mock.patch("routes_import._review_rows_for_stuck_recovery_carriers", return_value=([], False)), \
                mock.patch.object(irs, "_ai_api_key", return_value=""):
            row = client.get("/api/import/review-queue").get_json()["items"][0]
        self.assertEqual((row["artist"], row["album"]), ("112", "Part III"))
        self.assertEqual((row["candidate_artist"], row["candidate_album"]), ("Someone Else", "Other Album"))
        self.assertEqual(row["mb_releasegroupid"], RG)

    def test_disagreeing_tags_fall_back_to_the_folder_guess(self):
        self.assertEqual(ls._tag_consensus(["112", "Blackstreet"], 2), "")  # a tie is no majority
        self.assertEqual(ls._tag_consensus([], 3), "")

    def test_tag_majority_wins_over_the_folder_name(self):  # #894 N5
        # One featured-artist file no longer hides the album's artist.
        self.assertEqual(ls._tag_consensus(["112", "112", "112 feat. Mase"], 3), "112")
        self.assertEqual(ls._tag_consensus(["112", "112"], 6), "112")  # untagged files do not vote
        self.assertEqual(ls._tag_consensus(["Part III", "part iii", "Part III"], 3), "Part III")


class MetadataSourceTests(unittest.TestCase):
    def test_metadata_source_reading(self):
        self.assertIs(ai.beets_metadata_source_loaded({"loaded_plugins": ["web", "webmanager", "chroma"]}), False)
        self.assertIs(ai.beets_metadata_source_loaded({"loaded_plugins": ["musicbrainz", "chroma"]}), True)
        # An older plugin that does not list its plugins is "unknown", never "missing".
        self.assertIsNone(ai.beets_metadata_source_loaded({"capabilities": ["import"]}))

    def test_batch_warning_names_the_missing_plugin(self):
        warnings = ai._ai_batch_capability_warnings(
            {"beets_fingerprinting": True, "acoustid_key": True, "beets_metadata_source": False})
        self.assertEqual(len(warnings), 1)
        self.assertIn("musicbrainz plugin is not enabled", warnings[0])
        self.assertFalse(any("chroma" in w for w in warnings))


if __name__ == "__main__":
    unittest.main()
