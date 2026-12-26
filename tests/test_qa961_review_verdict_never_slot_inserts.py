"""QA #961: a requested-track file retained on a REVIEW verdict (AcoustID names a
different MusicBrainz recording of the same song) must never be auto-inserted by
the recovery advancer's matching contract, even when every metadata-slot
precondition (exact title, position, duration, embedded RG/artist) holds.

Production shape: Brookes Brothers "The Big Blue", wanted recording 8c2f0a71
(293 s) on single RG 967158ba; AcoustID 97% names recording 0e7cb5be (292.4 s)
on another release group.
"""
import unittest

from backend.matching import ActionScope, IdentityProof, MatchPolicy, evaluate_release_group_candidate
from backend.matching_contract import build_album_matching_decision

RG = "967158ba-9057-4520-9056-39d7866dd586"
REL = "c3c70b8e-7bfe-459d-8bbd-b18b8b305c05"
ART = "a1b2c3d4-4444-4444-4444-444444444444"
WANTED = "8c2f0a71-0000-0000-0000-000000000000"
OTHER = "0e7cb5be-36c2-40ae-916c-d72c10138cdc"


def _mb():
    return [
        {"title": "In Your Eyes", "artist": "Brookes Brothers", "disc": 1, "track": 1,
         "duration_ms": 300000, "recording_id": "rec-1", "track_id": "trk-1"},
        {"title": "The Big Blue", "artist": "Brookes Brothers", "disc": 1, "track": 2,
         "duration_ms": 293000, "recording_id": WANTED, "track_id": "trk-2"},
    ]


def _file(hits):
    return {"path": "/staged/02 The Big Blue.mp3", "title": "The Big Blue",
            "artist": "Brookes Brothers", "disc": 1, "track": 2, "length": 292.4,
            "recording_id": "", "acoustid_hits": hits,
            "original_name": "02 The Big Blue.mp3",
            "embedded_title": "The Big Blue", "embedded_release_group_id": RG,
            "embedded_artist_id": ART}


def _current():
    return {"album": "In Your Eyes / The Big Blue", "artist": "Brookes Brothers",
            "mb_releasegroupid": RG, "mb_albumartistid": ART}


def _cand():
    return {"mb_releasegroupid": RG, "mb_albumid": REL, "release_group_id": RG,
            "release_id": REL, "album": "In Your Eyes / The Big Blue",
            "artist": "Brookes Brothers", "mb_albumartistid": ART, "tracks": _mb()}


class ReviewVerdictNeverSlotInserts(unittest.TestCase):
    def _decision(self, hits):
        return build_album_matching_decision(current=_current(), candidate=_cand(),
                                             items=[_file(hits)], mb_tracks=_mb()).to_dict()

    def test_other_recording_same_song_is_not_authorized(self):
        hits = [{"recording_id": OTHER, "score": 0.97, "title": "The Big Blue",
                 "artist": "Brookes Brothers"}]
        d = self._decision(hits)
        self.assertFalse(d["action_allowed"])
        self.assertTrue(d["review_required"])
        res = evaluate_release_group_candidate(_current(), _cand(), local_tracks=[_file(hits)], trust_model="existing_library")
        self.assertNotEqual(res.identity_proof, IdentityProof.DETERMINISTIC_METADATA_SLOT)
        self.assertFalse(res.can_auto_accept(MatchPolicy(scope=ActionScope.VERIFIED_SUBSET)))

    def test_ambiguous_tier_is_not_authorized(self):
        hits = [{"recording_id": WANTED, "score": 0.95, "title": "The Big Blue", "artist": "Brookes Brothers"},
                {"recording_id": "ffffffff-0000-0000-0000-000000000000", "score": 0.96,
                 "title": "Something Else", "artist": "Other"}]
        d = self._decision(hits)
        self.assertFalse(d["action_allowed"])

    def test_below_floor_hit_is_not_authorized(self):
        # verifier: below the identity floor -> REVIEW ("ambiguous") -> retained.
        hits = [{"recording_id": OTHER, "score": 0.40, "title": "The Big Blue", "artist": "Brookes Brothers"}]
        d = self._decision(hits)
        self.assertFalse(d["action_allowed"])

    def test_control_no_result_is_authorized_for_subset(self):
        # Sanity: the same file with an answered-empty lookup IS slot-eligible, so
        # the assertions above fail because of the fingerprint, not the fixture.
        res = evaluate_release_group_candidate(_current(), _cand(), local_tracks=[_file([])], trust_model="existing_library")
        self.assertEqual(res.identity_proof, IdentityProof.DETERMINISTIC_METADATA_SLOT)


if __name__ == "__main__":
    unittest.main()
