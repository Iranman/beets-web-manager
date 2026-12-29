"""QA #1037 r3 regressions (FAIL @ 6a719b7a). Drop into tests/ to run.
B1: a short target title ("Love", "Two") defeats the 0.78 similarity gate, so
the same-artist sibling rule ("Pt 2", "Again", "II") and the cover rule
(another artist's "X (feat. Y)") are skipped and the tie is set aside.
B2: an identical-title same-artist tie whose MusicBrainz disambiguation marks a
different version (live) is set aside as a "duplicate recording"; AcoustID hits
never carry disambiguation, and the proof does not look it up."""
import tests.test_missing_track_recording_proof as base
from tests.test_missing_track_recording_proof import OTHER_REC, RECS, _hit


def _titled(rec, title, artist="Synthetic Artist", **k):
    return {**_hit(rec, 97), "title": title, "artist": artist, **k}


class ShortTitle(base._Fixture):
    TARGET = "Love"

    def _fetch(self, rid, log=None):
        res = super()._fetch(rid, log)
        for t in res.get("tracks") or []:
            if t.get("mb_trackid") == RECS[1]:
                t["title"] = self.TARGET
        return res

    def test_short_title_sibling_without_file_title_goes_to_review(self):
        for tie in ("Love Pt 2", "Love Again", "Love II", "Love (Interlude)", "Love (Skit)"):
            with self.subTest(tie=tie):
                self.hits[self.paths[2]] = [_titled(RECS[1], "Love"), _titled(OTHER_REC, tie)]
                self.assertFalse(self.preflight()["ok"])

    def test_short_title_other_artist_variant_goes_to_review(self):
        self.hits[self.paths[2]] = [_titled(RECS[1], "Love"), _titled(OTHER_REC, "Love (feat. Y)", artist="Other Band")]
        self.assertFalse(self.preflight()["ok"])


class IdenticalTitleDifferentVersion(base._Fixture):
    def test_identical_title_live_disambiguation_goes_to_review(self):
        self.hits[self.paths[2]] = [_titled(RECS[1], "Two"), _titled(OTHER_REC, "Two", disambiguation="live")]
        self.assertFalse(self.preflight()["ok"])
