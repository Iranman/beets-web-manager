"""QA #1037 regression (fails on 7a6c03af): a full-album local file whose own
title is the tied off-release recording's title ("Take Me to the River"),
fingerprint linked to the target "Two" AND that song at the same score.
The local evidence corroborates the competitor, so this is conflicting
evidence and must not become an auto-attachable confirmed match."""
import unittest

from backend.matching.track_alignment import align_tracks_global
from backend.matching_contract import build_album_matching_decision

R = ["a0000000-0000-0000-0000-00000000000%d" % i for i in range(1, 4)]
X = "e0000000-0000-0000-0000-000000000001"
RG = "f0000000-0000-0000-0000-000000000001"
REL = "f0000000-0000-0000-0000-000000000002"
T = ["One", "Two", "Three"]


def _hit(rec, title, score=97):
    return dict(recording_id=rec, score=score, title=title, artist="A")


class TiedMislinkLocalTitleConflict(unittest.TestCase):
    def test_local_title_matching_the_tie_is_not_auto_allowed(self):
        mb = [dict(title=T[i], mb_trackid=R[i], track=i + 1, disc=1, length=200) for i in range(3)]
        loc = [dict(title=T[i], track=i + 1, disc=1, length=200, acoustid_hits=[_hit(R[i], T[i])]) for i in range(3)]
        loc[1] = dict(title="Take Me to the River", track=2, disc=1, length=200,
                      acoustid_hits=[_hit(R[1], "Two"), _hit(X, "Take Me to the River")])
        decision = build_album_matching_decision(
            current=dict(album="Alb", albumartist="A", mb_releasegroupid=RG, mb_albumid=REL),
            candidate=dict(mb_releasegroupid=RG, mb_albumid=REL, album="Alb", artist="A"),
            items=loc, mb_tracks=mb).to_dict()
        self.assertFalse(decision["action_allowed"], decision["reason_code"])


if __name__ == "__main__":
    unittest.main()
