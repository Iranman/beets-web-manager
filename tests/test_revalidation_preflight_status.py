"""D04: revalidation mirrors the album preflight; it never reports "passed"
on a refused preflight because the track comparison found tracks.

Variant B: tracklist passed (8/9), identity refused (no track-level proof),
manual confirm allowed. Synthetic data only.
"""
import unittest

from backend.import_review_service import (
    _import_review_build_revalidated_match, _import_review_revalidation_preflight)
from backend.matching_service import _compact_preflight

RG = "3129a4a4-2c01-4376-ad01-8b10036a8663"
REL = "083b9009-8c9d-4741-8ed6-4f6de9d4f889"


def _comparison(matched=8, total=9):
    rows = [{"status": "matched"}] * matched + [{"status": "extra"}]
    # Shape of _candidate_track_comparison_payload: its own preflight is
    # tracklist-only (ok = any track matched).
    return {
        "selected_release_group_id": RG, "representative_release_id": REL,
        "identity_validated": True, "comparison": rows,
        "mb_track_count": total, "local_track_count": matched + 1,
        "matched_count": matched,
        "preflight": {"ok": matched > 0, "matches": matched, "expected": total,
                      "audio_count": matched + 1, "error": ""},
    }


def _album_preflight(ok, tracklist_ok, action_allowed, manual=True):
    return {
        "ok": ok, "tracklist_ok": tracklist_ok, "matches": 8, "expected": 9,
        "audio_count": 9, "min_required": 5, "error": "",
        "release_group_id": RG,
        "matching_decision": {"action_allowed": action_allowed,
                              "manual_import_allowed": manual,
                              "conflicts": [], "warnings": ["acoustid_no_track_proof"],
                              "reason_code": "review_required"},
    }


def _revalidate(album):
    comparison = _comparison()
    preflight = _import_review_revalidation_preflight(comparison, album)
    return preflight, _import_review_build_revalidated_match({"suggestion": {}}, comparison, preflight)


class VariantBRevalidation(unittest.TestCase):
    def test_refused_identity_is_failed_not_passed(self):
        preflight, match = _revalidate(_album_preflight(False, True, False))
        self.assertIs(preflight["ok"], False)
        self.assertIs(preflight["tracklist_ok"], True)
        self.assertEqual(match["preflight_status"], "failed")
        self.assertFalse(match["is_importable"])
        self.assertFalse(match["auto_fix_eligible"])
        self.assertTrue(match["manual_import_allowed"])

    def test_tracklist_gate_refusal_is_failed_even_if_decision_allows(self):
        preflight, match = _revalidate(_album_preflight(False, False, True))
        self.assertIs(preflight["ok"], False)
        self.assertEqual(match["preflight_status"], "failed")
        self.assertFalse(match["is_importable"])
        self.assertNotIn("can import", match["preflight_reason"])
        self.assertIn("Confirm the match by hand", match["preflight_reason"])

    def test_passing_album_preflight_still_passes(self):
        preflight, match = _revalidate(_album_preflight(True, True, True))
        self.assertIs(preflight["ok"], True)
        self.assertEqual(match["preflight_status"], "passed")
        self.assertTrue(match["is_importable"])

    def test_compact_preflight_carries_tracklist_ok(self):
        self.assertIs(_compact_preflight({"ok": False, "tracklist_ok": True})["tracklist_ok"], True)
        self.assertIs(_compact_preflight({"ok": False})["tracklist_ok"], False)


if __name__ == "__main__":
    unittest.main()
