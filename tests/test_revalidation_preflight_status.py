"""D04: revalidation mirrors the album preflight; it never reports "passed"
on a refused preflight because the track comparison found tracks.

Variant B: tracklist passed (8/9), identity refused (no track-level proof),
manual confirm allowed. Synthetic data only.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.import_review_service as irs
import backend.pending_review_store as prs
from backend.import_review_service import (
    _import_review_build_revalidated_match, _import_review_revalidation_preflight,
    _pending_item_is_ready_for_backend_auto_import, _review_blocked_metadata)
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


    def test_identity_refusal_reason_uses_the_review_queue_sentence(self):
        _, match = _revalidate(_album_preflight(False, True, False))
        self.assertIn("The folder tracklist matched 8/9 tracks of the selected MusicBrainz release, "
                      "but the identity was not verified: acoustid_no_track_proof.", match["preflight_reason"])
        self.assertNotIn("..", match["preflight_reason"])

    def test_crashed_preflight_reason_has_one_period(self):  # NB2
        crashed = dict(_album_preflight(False, False, True), error="Preflight failed to run.")
        _, match = _revalidate(crashed)
        self.assertEqual(match["preflight_status"], "failed")
        self.assertIn("Preflight failed to run.", match["preflight_reason"])
        self.assertNotIn("..", match["preflight_reason"])

    def test_identity_refusal_next_action_never_suggests_deleting(self):
        _, match = _revalidate(_album_preflight(False, True, False))
        meta = _review_blocked_metadata("not_importable", match["preflight_reason"])
        self.assertIn("confirm the match by hand", meta["next_action"])
        self.assertNotIn("delete", meta["next_action"])


class StoredRevalidationStatus(unittest.TestCase):  # NB4
    def _store(self, match):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pending = Path(tmp.name) / "pending.json"
        folder = str(Path(tmp.name) / "Album")
        pending.write_text(json.dumps([{"path": folder, "status": "ready_to_import", "suggestion": {}}]))
        with mock.patch.object(irs, "_AI_PENDING_FILE", pending), \
                mock.patch.object(prs, "_AI_PENDING_FILE", pending):
            self.assertTrue(irs._update_pending_review_revalidation(folder, match, {}, "note"))
        return json.loads(pending.read_text())[0]["status"]

    def test_refused_with_verified_tracks_is_not_importable(self):
        _, match = _revalidate(_album_preflight(False, True, False))
        self.assertEqual(self._store(match), "not_importable")

    def test_refused_without_verified_tracks_is_no_verified_tracks(self):
        _, match = _revalidate(_album_preflight(False, True, False))
        match["track_mapping"] = [{"status": "extra"}]
        self.assertEqual(self._store(match), "no_verified_tracks")

    def test_importable_is_ready(self):
        _, match = _revalidate(_album_preflight(True, True, True))
        self.assertEqual(self._store(match), "ready_to_import")


def _stored_row(preflight):
    # A row as stored before this fix: status and preflight.ok say ready.
    return {"path": "/downloads/Artist - Album", "status": "ready_to_import",
            "suggestion": {"mb_valid": True, "mb_releasegroupid": RG, "mb_albumid": REL},
            "evidence": {"preflight": preflight}}


class AutoEnqueueNeedsTheCanonicalDecision(unittest.TestCase):  # NB5
    def test_stale_row_without_decision_is_not_auto_ready(self):
        self.assertFalse(_pending_item_is_ready_for_backend_auto_import(_stored_row({"ok": True, "matches": 8})))

    def test_crashed_preflight_row_is_not_auto_ready(self):
        row = _stored_row({"ok": True, "matches": 8, "matching_decision": {}})
        self.assertFalse(_pending_item_is_ready_for_backend_auto_import(row))

    def test_refused_decision_is_not_auto_ready(self):
        row = _stored_row({"ok": True, "matching_decision": {"action_allowed": False}})
        self.assertFalse(_pending_item_is_ready_for_backend_auto_import(row))

    def test_allowed_decision_is_auto_ready(self):
        row = _stored_row({"ok": True, "matching_decision": {"action_allowed": True}})
        self.assertTrue(_pending_item_is_ready_for_backend_auto_import(row))


if __name__ == "__main__":
    unittest.main()
