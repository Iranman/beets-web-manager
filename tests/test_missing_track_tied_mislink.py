"""A missing-track download whose fingerprint confirms the requested recording
at AcoustID's top score, with other recordings mislinked to the same
fingerprint at the same score (Al Green "I Can't Get Next to You", 2026-12-29:
the AcoustID track also links "Take Me to the River"). The download verifier
accepted it; the missing-track proof read the tie as ambiguous and refused it
(file_unverified). Synthetic data only; no provider is called."""
import unittest

import backend.matching_service as ms
import tests.test_missing_track_recording_proof as base
from backend.matching.models import AcoustIDStatus
from backend.matching.recording import acoustid_evidence_from_hits
from backend.matching.track_alignment import _acoustid_status_for_target
from tests.test_missing_track_recording_proof import ALBUM_ID, OTHER_REC, RECS, REL, _hit

OTHER_REC_2 = "d0000000-0000-0000-0000-00000000000e"


def _titled(rec, title, score=97):
    return {**_hit(rec, score), "title": title, "artist": "Synthetic Artist"}


class TiedMislinkProofTests(base._Fixture):
    def setUp(self):
        super().setUp()
        # Track 2's file: the requested recording plus two off-release
        # recordings AcoustID links to the same fingerprint at the same score.
        self.hits[self.paths[2]] = [_titled(RECS[1], "Two"), _titled(OTHER_REC, "Take Me to the River"),
                                    _titled(OTHER_REC_2, "Jesus Is Waiting")]

    def test_top_score_target_with_off_release_mislinks_is_proven(self):
        # The album's own library items carry no fingerprints (UNAVAILABLE);
        # they must not mask the confirmed new file.
        self.assertTrue(all("acoustid_hits" not in i for i in self.items))
        pre = self.preflight()
        self.assertTrue(pre["ok"], pre.get("missing_track_proof"))
        proof = pre["missing_track_proof"]
        self.assertEqual(sorted(f["track"] for f in proof["files"]), [2, 4, 5])
        self.assertEqual(next(f for f in proof["files"] if f["track"] == 2)["recording_id"], RECS[1])
        self.assertTrue(pre["matching_decision"]["action_allowed"])

    def test_single_requested_track_fill(self):
        for n in (4, 5):
            self.hits.pop(self.paths[n])
            __import__("os").remove(self.paths[n])
        pre = self.preflight(wanted=(2,))
        self.assertTrue(pre["ok"], pre.get("missing_track_proof"))

    def test_tied_different_version_still_goes_to_review(self):
        self.hits[self.paths[2]] = [_titled(RECS[1], "Two"), _titled(OTHER_REC, "Two (Remix)")]
        self.assertRefused(self.preflight(), "file_unverified")

    def test_tie_with_another_track_of_the_release_goes_to_review(self):
        self.hits[self.paths[2]] = [_titled(RECS[1], "Two"), _titled(RECS[3], "Four")]
        pre = self.preflight()
        self.assertFalse(pre["ok"])
        self.assertFalse(pre["matching_decision"]["action_allowed"])

    def test_tied_recording_without_a_title_goes_to_review(self):
        self.hits[self.paths[2]] = [_titled(RECS[1], "Two"), _hit(OTHER_REC, 97)]
        self.assertRefused(self.preflight(), "file_unverified")

    def test_mislink_outscoring_the_target_goes_to_review(self):
        self.hits[self.paths[2]] = [_titled(RECS[1], "Two", 95), _titled(OTHER_REC, "Take Me to the River", 97)]
        self.assertRefused(self.preflight(), "file_unverified")

    def test_no_fingerprint_still_goes_to_review(self):
        self.hits[self.paths[2]] = None
        self.assertRefused(self.preflight(), "acoustid_unavailable")
        self.hits[self.paths[2]] = []
        self.assertRefused(self.preflight(), "file_unverified")

    def test_refused_preflight_still_reports_the_reason(self):
        self.hits[self.paths[2]] = None
        pre = self.preflight()
        self.assertIn("acoustid_unavailable", ms._preflight_rejection_reason(pre))


class ClassifierContextTests(unittest.TestCase):
    HITS = [_titled(RECS[1], "Two"), _titled(OTHER_REC, "Take Me to the River")]

    def test_without_release_context_a_tie_stays_ambiguous(self):
        status, _p, _c = _acoustid_status_for_target({"acoustid_hits": self.HITS}, RECS[1])
        self.assertEqual(status, AcoustIDStatus.AMBIGUOUS)
        self.assertEqual(acoustid_evidence_from_hits(self.HITS, RECS[1]).status, AcoustIDStatus.AMBIGUOUS)

    def test_with_release_context_the_top_target_is_confirmed(self):
        ev = acoustid_evidence_from_hits(self.HITS, RECS[1], release_recording_ids=RECS, candidate_title="Two")
        self.assertTrue(ev.confirmed)

    def test_weak_target_is_never_confirmed_by_the_tie_rule(self):
        hits = [{**self.HITS[0], "weak_sources": True}, self.HITS[1]]
        ev = acoustid_evidence_from_hits(hits, RECS[1], release_recording_ids=RECS, candidate_title="Two")
        self.assertFalse(ev.confirmed)


if __name__ == "__main__":
    unittest.main()
