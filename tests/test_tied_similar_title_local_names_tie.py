"""QA #1037 @ ee91f765 regression: a tied same-artist recording whose title is
close to the target's ("Love and Happiness Pt 2" vs "Love and Happiness") skips
the file's-own-title check, so a file whose embedded title names the tie is
still proven as the target. The file's own evidence names the competitor:
conflicting evidence, must go to Review.

Rev 4 (allowlist): an embedded title is stamped from the requested title at
download, so it can refuse but never corroborate. The fixture therefore gives
track 2 its independent corroboration (the slskd sidecar's original name and
a matching measured length) via _Corroborated; QA's assertions are unchanged."""
from unittest import mock

import backend.matching_service as ms
from tests.test_missing_track_tied_mislink import _Corroborated
from tests.test_missing_track_recording_proof import OTHER_REC, RECS, _hit

TARGET = "Love and Happiness"
TIE = "Love and Happiness Pt 2"


def _titled(rec, title, score=97):
    return {**_hit(rec, score), "title": title, "artist": "Synthetic Artist"}


class TiedSimilarTitleLocalNamesTie(_Corroborated):
    TITLE2 = TARGET
    ORIGINAL2 = f"02 - {TARGET}.flac"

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
        self.original_names = {}
        for tie in (TIE, "Love and Happiness (Reprise)", "Love and Happiness Again", "Love and Happiness II"):
            with self.subTest(tie=tie):
                self.hits[self.paths[2]] = [_titled(RECS[1], TARGET), _titled(OTHER_REC, tie)]
                pre = self.preflight()
                self.assertFalse(pre["ok"], pre.get("missing_track_proof"))
