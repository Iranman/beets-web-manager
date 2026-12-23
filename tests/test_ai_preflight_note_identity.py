"""The AI preflight note states the identity refusal when the tracklist passed.

A preflight with tracklist_ok true but ok false was refused by the identity
decision, not by the track count. The note (shown as the suggestion/candidate
reason and SelectedMatch.auto_fix_reason) must say that, and must not present
"needs at least N" (already met) as the blocker. It uses the same sentence as
the review queue. Synthetic data only.
"""
import unittest

from backend.ai_service import _ai_preflight_note, _apply_ai_preflight_to_suggestion
from backend.matching_service import _preflight_review_reason

_REFUSED = {
    "ok": False, "tracklist_ok": True, "matches": 8, "expected": 9,
    "audio_count": 8, "min_required": 5, "artist_ok": True, "error": "",
    "release_artist": "Artist", "release_title": "Album",
    "matching_decision": {"conflicts": ["artist_conflict"], "warnings": [],
                          "reason_code": "review_required"},
}


class IdentityRefusedNote(unittest.TestCase):
    def test_states_refusal_not_min_required(self):
        note = _ai_preflight_note(_REFUSED)
        self.assertIn("Artist - Album", note)
        self.assertIn("identity was not verified", note)
        self.assertIn("artist_conflict", note)
        self.assertIn("8/9", note)
        self.assertNotIn("needs at least", note)

    def test_count_and_identity_appear_once(self):  # NB1
        note = _ai_preflight_note(_REFUSED)
        self.assertEqual(note.count("8/9"), 1, note)
        self.assertEqual(note.count("identity"), 1, note)

    def test_note_matches_review_queue_sentence(self):  # NB1
        note = _ai_preflight_note(_REFUSED)
        review = _preflight_review_reason(_REFUSED, "default")
        self.assertTrue(note.startswith("Preflight failed. "), note)
        self.assertTrue(review.startswith(note[len("Preflight failed. "):]), (note, review))

    def test_acoustid_mismatch_is_named_in_note_and_review(self):  # NB2
        pre = dict(_REFUSED, acoustid_mismatch=True)
        for text in (_ai_preflight_note(pre), _preflight_review_reason(pre, "default")):
            self.assertIn("AcoustID points to a different release", text)

    def test_suggestion_reason_carries_refusal(self):
        sug = {"confidence": "high", "reason": "AI picked it."}
        _apply_ai_preflight_to_suggestion(sug, _REFUSED)
        self.assertIn("identity was not verified", sug["reason"])
        self.assertNotIn("needs at least", sug["reason"])

    def test_tracklist_failure_keeps_count_wording(self):
        note = _ai_preflight_note(dict(_REFUSED, tracklist_ok=False, matches=3))
        self.assertIn("needs at least 5", note)
        self.assertNotIn("identity was not verified", note)

    def test_explicit_error_keeps_generic_wording(self):
        note = _ai_preflight_note(dict(_REFUSED, error="Preflight failed to run."))
        self.assertIn("Preflight failed to run.", note)
        self.assertNotIn("identity was not verified", note)


if __name__ == "__main__":
    unittest.main()
