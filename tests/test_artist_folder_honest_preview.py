"""Artist-folder previews must not promise changes the planner refuses, and a
UUID in a folder name alone must not count as a duplicate."""
import unittest
from pathlib import Path
from unittest import mock

from backend import library_service as ls
from backend import maintenance_service as ms

UUID = "7b8e1188-9ca4-4aa5-8393-172de6fa04de"
ROOT = Path("/music")
A, B = ROOT / f"Celia Cruz ({UUID})", ROOT / f"Celia Kruz ({UUID})"


def _scan(album_sets, totals):
    with mock.patch.object(ls.composite_workflows, "get_artist_folder_inventory",
                           return_value=[{"name": p.name, "path": str(p)} for p in (A, B)]), \
            mock.patch.object(ls, "_stamp_artist_folder_album_mbid_counts", return_value=(album_sets, totals, "")), \
            mock.patch.object(ls, "_mb_artist_lookup_by_id", return_value={"name": "Celia Cruz"}):
        return ls._stamp_artist_folder_scan(ROOT)


class SameUuidCorroborationTests(unittest.TestCase):
    def test_folder_name_uuid_alone_is_not_a_duplicate_candidate(self):
        res = _scan({}, {})
        self.assertTrue(res["ok"])
        self.assertEqual(res["candidates"], [])
        self.assertEqual({s["name"] for s in res["skipped"]}, {A.name, B.name})

    def test_beets_albums_carrying_the_uuid_corroborate_the_pair(self):
        res = _scan({str(A): {UUID: {1}}, str(B): {UUID: {2}}}, {str(A): 1, str(B): 1})
        self.assertEqual([c["name"] for c in res["candidates"]], [B.name])

    def test_final_verification_does_not_count_uncorroborated_pairs(self):
        with mock.patch.object(ms, "_library_health_payload", return_value={}), \
                mock.patch.object(ms, "_scan_folder_name_placeholders", return_value=[]), \
                mock.patch.object(ms, "_maintenance_blank_identity_albums", return_value=[]), \
                mock.patch.object(ms, "_maintenance_artwork_collision_leftovers", return_value={"count": 0}), \
                mock.patch.object(ms, "_maintenance_duplicate_recording_mbid_groups", return_value=0), \
                mock.patch.object(ms, "_maintenance_save_last_report"), \
                mock.patch.object(ms, "MUSIC_ROOT", ROOT), \
                mock.patch.object(ls.composite_workflows, "get_artist_folder_inventory",
                                  return_value=[{"name": p.name, "path": str(p)} for p in (A, B)]), \
                mock.patch.object(ls, "_stamp_artist_folder_album_mbid_counts", return_value=({}, {}, "")), \
                mock.patch.object(ls, "_mb_artist_lookup_by_id", return_value={"name": "Celia Cruz"}):
            summary = ms._maintenance_final_verification([])["final_summary"]
        self.assertEqual(summary["duplicate_artist_mbid_groups_remaining"], 0)
        self.assertEqual(summary["manual_review_items"], 0)


class HonestDryRunTests(unittest.TestCase):
    candidate = {"path": str(B), "name": B.name, "new_name": A.name, "new_path": str(A),
                 "target_exists": True, "album_count": 1, "match_ratio": 1.0, "same_mbid_duplicate": True}

    def test_stamp_dry_run_does_not_promise_a_merge_and_reports_the_flag(self):
        import app as app_module
        with mock.patch("routes_cleanup._artist_folder_repair_root", return_value=(ROOT, "")), \
                mock.patch("routes_cleanup._stamp_artist_folder_scan",
                           return_value={"ok": True, "candidates": [self.candidate], "skipped": []}):
            with app_module.app.test_request_context(
                    "/api/clean/artist-folders/stamp-mbid", method="POST", json={"dry_run": True}):
                body = app_module.clean_artist_folders_stamp_mbid().get_json()
        joined = "\n".join(body["log"])
        self.assertNotIn("Would", joined)
        self.assertNotIn("would be renamed", joined)
        self.assertIn("Not applied", joined)
        self.assertIs(body["apply_supported"], False)
        self.assertIn("not available", body["apply_unsupported_reason"])

    def test_merge_dry_run_reports_the_flag(self):
        import app as app_module
        with mock.patch("routes_cleanup._artist_folder_repair_root", return_value=(ROOT, "")), \
                mock.patch("routes_cleanup._apply_artist_folder_groups", return_value={"groups": 0}):
            with app_module.app.test_request_context(
                    "/api/clean/artist-folders/merge", method="POST", json={"dry_run": True}):
                body = app_module.clean_artist_folders_merge().get_json()
        self.assertIs(body["apply_supported"], False)


if __name__ == "__main__":
    unittest.main()
