"""QA #1037 @ ee91f765 regression: a tied same-artist recording whose title is
close to the target's ("Love and Happiness Pt 2" vs "Love and Happiness") skips
the file's-own-title check, so a file whose embedded title names the tie is
still proven as the target. The file's own evidence names the competitor:
conflicting evidence, must go to Review."""
from unittest import mock

import backend.matching_service as ms
import tests.test_missing_track_recording_proof as base
from tests.test_missing_track_recording_proof import OTHER_REC, RECS, _hit

TARGET = "Love and Happiness"
TIE = "Love and Happiness Pt 2"


def _titled(rec, title, score=97):
    return {**_hit(rec, score), "title": title, "artist": "Synthetic Artist"}


class TiedSimilarTitleLocalNamesTie(base._Fixture):
    def _fetch(self, rid, log=None):
        res = super()._fetch(rid, log)
        for t in res.get("tracks") or []:
            if t.get("mb_trackid") == RECS[1]:
                t["title"] = TARGET
        return res

    def test_file_embedded_title_naming_a_similar_tie_goes_to_review(self):
        self.hits[self.paths[2]] = [_titled(RECS[1], TARGET), _titled(OTHER_REC, TIE)]
        with mock.patch.object(ms, "embedded_identity_map_for_folder",
                               return_value={self.paths[2]: {"title": TIE}}):
            pre = self.preflight()
        self.assertFalse(pre["ok"], pre.get("missing_track_proof"))

    def test_file_naming_the_target_with_similar_tie_is_proven(self):
        self.hits[self.paths[2]] = [_titled(RECS[1], TARGET), _titled(OTHER_REC, TIE)]
        with mock.patch.object(ms, "embedded_identity_map_for_folder",
                               return_value={self.paths[2]: {"title": TARGET}}):
            pre = self.preflight()
        self.assertTrue(pre["ok"], pre.get("missing_track_proof"))

    def test_similar_sibling_tie_without_a_file_title_goes_to_review(self):
        # No independent local title: "Pt 2" / "Again" / "Reprise" / "II" by the
        # same artist may be the audio actually held. Weak evidence -> Review.
        for tie in (TIE, "Love and Happiness (Reprise)", "Love and Happiness Again", "Love and Happiness II"):
            with self.subTest(tie=tie):
                self.hits[self.paths[2]] = [_titled(RECS[1], TARGET), _titled(OTHER_REC, tie)]
                pre = self.preflight()
                self.assertFalse(pre["ok"], pre.get("missing_track_proof"))
