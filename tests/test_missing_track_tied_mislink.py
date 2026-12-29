"""A missing-track download whose fingerprint names the requested recording at
AcoustID's top score, tied with other recordings mislinked to the same
fingerprint (Al Green "I Can't Get Next to You", 2026-12-29: the AcoustID
track also links "Take Me to the River"). The download verifier accepted it;
the missing-track proof refused it (file_unverified).

The proof sets such ties aside only on positive corroboration (an allowlist,
backend.matching_service._tied_mislink_proof): the file's own independent
title names the target exactly, its measured length matches the target, and
no tie is a different version, a cover, a same-title recording that fails the
equivalence rule, or what the file itself names. Anything less is Review.
Synthetic data only; no provider is called."""
import unittest
from unittest import mock

import backend.matching_service as ms
import helpers_mb
import tests.test_missing_track_recording_proof as base
from backend.matching.models import AcoustIDStatus
from backend.matching.recording import acoustid_evidence_from_hits
from backend.matching.track_alignment import _acoustid_status_for_target
from backend.provider_boundary import ProviderResult
from tests.test_missing_track_recording_proof import OTHER_REC, RECS, _hit

OTHER_REC_2 = "d0000000-0000-0000-0000-00000000000e"
LENGTH_S = 228.0


def _titled(rec, title, score=97, artist="Synthetic Artist", **extra):
    return {**_hit(rec, score), "title": title, "artist": artist, **extra}


class _Corroborated(base._Fixture):
    """Every release track is 228 s and every file measures 228 s; track 2's
    file was downloaded as "02 - <TITLE2>.flac" (the slskd sidecar's original
    name) unless a test says otherwise."""
    TITLE2 = "Two"
    ORIGINAL2 = "02 - Two.flac"

    def setUp(self):
        super().setUp()
        self.original_names = {self.paths[2]: self.ORIGINAL2}
        self.file_length = LENGTH_S
        self.disambiguation = {}

    def _fetch(self, rid, log=None):
        res = super()._fetch(rid, log)
        for t in res.get("tracks") or []:
            t["duration_ms"] = int(LENGTH_S * 1000)
            if t.get("mb_trackid") == RECS[1]:
                t["title"] = self.TITLE2
        return res

    def _lookup(self, path):
        res = super()._lookup(path)
        if res.answered and self.file_length:
            return ProviderResult(res.provider, res.outcome, data=res.data, evidence={"duration": self.file_length})
        return res

    def _patches(self):
        return super()._patches() + [
            mock.patch.object(ms, "original_download_names_for_folder", side_effect=lambda f: dict(self.original_names)),
            mock.patch.object(helpers_mb, "mb_recording_disambiguation",
                              side_effect=lambda rid: self.disambiguation.get(rid)),
        ]

    def tie(self, *others):
        self.hits[self.paths[2]] = [_titled(RECS[1], self.TITLE2), *others]


class TiedMislinkProofTests(_Corroborated):
    def setUp(self):
        super().setUp()
        self.tie(_titled(OTHER_REC, "Take Me to the River"), _titled(OTHER_REC_2, "Jesus Is Waiting"))

    def test_corroborated_target_with_off_release_mislinks_is_proven(self):
        # The album's own library items carry no fingerprints (UNAVAILABLE);
        # they must not mask the confirmed new file.
        self.assertTrue(all("acoustid_hits" not in i for i in self.items))
        pre = self.preflight()
        self.assertTrue(pre["ok"], pre.get("missing_track_proof"))
        proof = pre["missing_track_proof"]
        self.assertEqual(sorted(f["track"] for f in proof["files"]), [2, 4, 5])
        two = next(f for f in proof["files"] if f["track"] == 2)
        self.assertEqual(two["recording_id"], RECS[1])
        self.assertEqual(two["tied_mislinks"], sorted([OTHER_REC, OTHER_REC_2]))
        self.assertTrue(pre["matching_decision"]["action_allowed"])

    def test_single_requested_track_fill(self):
        for n in (4, 5):
            self.hits.pop(self.paths[n])
            __import__("os").remove(self.paths[n])
        self.assertTrue(self.preflight(wanted=(2,))["ok"])

    def test_no_independent_title_goes_to_review(self):
        # No sidecar and our own staging name "02 Two": nothing independent.
        self.original_names = {}
        self.assertRefused(self.preflight(), "file_unverified")

    def test_embedded_title_alone_never_corroborates(self):
        # The download stage stamps the requested title into the file.
        self.original_names = {}
        with mock.patch.object(ms, "embedded_identity_map_for_folder",
                               return_value={self.paths[2]: {"title": "Two"}}):
            self.assertRefused(self.preflight(), "file_unverified")

    def test_independent_title_naming_another_song_goes_to_review(self):
        self.original_names = {self.paths[2]: "02 - Something Else.flac"}
        self.assertRefused(self.preflight(), "file_unverified")

    def test_unknown_or_wrong_length_goes_to_review(self):
        for length in (0, LENGTH_S + 10):
            with self.subTest(length=length):
                self.file_length = length
                self.assertFalse(self.preflight()["ok"])

    def test_tie_with_another_track_of_the_release_goes_to_review(self):
        self.tie(_titled(RECS[3], "Four"))
        pre = self.preflight()
        self.assertFalse(pre["ok"])
        self.assertFalse(pre["matching_decision"]["action_allowed"])

    def test_tied_recording_without_a_title_goes_to_review(self):
        self.tie(_hit(OTHER_REC, 97))
        self.assertRefused(self.preflight(), "file_unverified")

    def test_mislink_outscoring_the_target_goes_to_review(self):
        self.hits[self.paths[2]] = [_titled(RECS[1], "Two", 95), _titled(OTHER_REC, "Take Me to the River", 97)]
        self.assertRefused(self.preflight(), "file_unverified")

    def test_weak_target_is_never_confirmed_by_the_tie(self):
        self.hits[self.paths[2]] = [{**_titled(RECS[1], "Two"), "weak_sources": True},
                                    _titled(OTHER_REC, "Take Me to the River")]
        self.assertFalse(self.preflight()["ok"])

    def test_no_fingerprint_still_goes_to_review(self):
        self.hits[self.paths[2]] = None
        self.assertRefused(self.preflight(), "acoustid_unavailable")
        self.hits[self.paths[2]] = []
        self.assertRefused(self.preflight(), "file_unverified")

    def test_refused_preflight_still_reports_the_reason(self):
        self.hits[self.paths[2]] = None
        self.assertIn("acoustid_unavailable", ms._preflight_rejection_reason(self.preflight()))


class TiedVersionCoverAndSiblingTests(_Corroborated):
    def test_tied_different_version_goes_to_review(self):
        for tie in ("Two (Remix)", "Two (Explicit)", "Two (Clean)", "Two (Dirty)", "Two (Censored)", "Two (Live)"):
            with self.subTest(tie=tie):
                self.tie(_titled(OTHER_REC, tie))
                self.assertRefused(self.preflight(), "file_unverified")

    def test_explicit_target_tied_with_plain_title_goes_to_review(self):
        self.TITLE2, self.original_names = "Two (Explicit)", {self.paths[2]: "02 - Two (Explicit).flac"}
        self.tie(_titled(OTHER_REC, "Two"))
        self.assertFalse(self.preflight()["ok"])

    def test_cover_or_feat_variant_by_another_artist_goes_to_review(self):
        for tie in ("Two", "Two (feat. Y)"):
            with self.subTest(tie=tie):
                self.tie(_titled(OTHER_REC, tie, artist="Other Band"))
                self.assertRefused(self.preflight(), "file_unverified")

    def test_file_naming_the_tie_goes_to_review(self):
        self.tie(_titled(OTHER_REC, "Take Me to the River"))
        with mock.patch.object(ms, "embedded_identity_map_for_folder",
                               return_value={self.paths[2]: {"title": "Take Me to the River"}}):
            self.assertRefused(self.preflight(), "file_unverified")

    def test_sibling_song_is_set_aside_only_when_the_file_names_the_target(self):
        self.tie(_titled(OTHER_REC, "Two Pt 2"))
        self.assertTrue(self.preflight()["ok"])
        self.original_names = {self.paths[2]: "02 - Two Pt 2.flac"}
        self.assertRefused(self.preflight(), "file_unverified")

    def test_identical_title_needs_the_equivalence_rule(self):
        same = _titled(OTHER_REC, "Two", recording_duration=LENGTH_S)
        self.tie(same)
        self.disambiguation = {RECS[1]: "", OTHER_REC: ""}
        self.assertTrue(self.preflight()["ok"], "duplicate MB recording of the same song")
        for case, disamb in (("live twin", {RECS[1]: "", OTHER_REC: "live"}),
                             ("disambiguation unknown", {})):
            with self.subTest(case=case):
                self.disambiguation = disamb
                self.assertRefused(self.preflight(), "file_unverified")
        self.disambiguation = {RECS[1]: "", OTHER_REC: ""}
        self.tie(_titled(OTHER_REC, "Two"))  # MusicBrainz length unknown
        self.assertRefused(self.preflight(), "file_unverified")


class AlGreenAcceptanceTests(_Corroborated):
    """The production case, with its real file names: no sidecar, yt-dlp and
    SoundCloud names "01-01 <requested> - <source title>"; the tie set from
    AcoustID track 062ba677 (Take Me to the River x3, Jesus Is Waiting)."""
    TITLE2 = "I Can't Get Next to You"

    def setUp(self):
        super().setUp()
        self.original_names = {}
        self.album["albumartist"] = "Al Green"

    def _staged(self, name):
        import os
        for n in (4, 5):
            self.hits.pop(self.paths[n])
            os.remove(self.paths[n])
        new = self.folder / name
        __import__("pathlib").Path(self.paths[2]).rename(new)
        self.hits.pop(self.paths[2])
        self.hits[str(new)] = [
            _titled(RECS[1], "I Can't Get Next to You", artist="Al Green"),
            _titled(OTHER_REC, "Take Me to the River", artist="Al Green"),
            _titled(OTHER_REC_2, "Take Me to the River", artist="The Commitments"),
            _titled("d0000000-0000-0000-0000-00000000000f", "Jesus Is Waiting", artist="Al Green"),
        ]

    def _fetch(self, rid, log=None):
        res = super()._fetch(rid, log)
        res["release_artist"] = "Al Green"
        return res

    def test_youtube_and_soundcloud_downloads_are_proven(self):
        for name in ("01-02 I Can't Get Next to You - Al Green - I Can't Get Next to You (Official Audio).flac",
                     "01-02 I Can't Get Next to You - Al Green - I Can't Get Next To You.mp3"):
            with self.subTest(name=name):
                self.setUp()
                self._staged(name)
                pre = self.preflight(wanted=(2,))
                self.assertTrue(pre["ok"], pre.get("missing_track_proof"))

    def test_source_title_naming_another_song_goes_to_review(self):
        self._staged("01-02 I Can't Get Next to You - Al Green - Take Me to the River.flac")
        self.assertFalse(self.preflight(wanted=(2,))["ok"])


class FullAlbumAlignmentUnchangedTests(unittest.TestCase):
    HITS = [_titled(RECS[1], "Two"), _titled(OTHER_REC, "Take Me to the River")]

    def test_alignment_classifier_stays_strict(self):
        status, _p, _c = _acoustid_status_for_target({"acoustid_hits": self.HITS}, RECS[1])
        self.assertEqual(status, AcoustIDStatus.AMBIGUOUS)
        self.assertEqual(acoustid_evidence_from_hits(self.HITS, RECS[1]).status, AcoustIDStatus.AMBIGUOUS)


if __name__ == "__main__":
    unittest.main()
