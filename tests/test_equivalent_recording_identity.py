"""Equivalent-recording rule (owner decision 2026-12-26, rule
``equivalent_recording/v1``).

AcoustID's top recording differs from the wanted MusicBrainz recording, but
the evidence says it is the same song and version: equal normalized artist
and title, MusicBrainz lengths within DURATION_MATCH_SECONDS (4 s), a score of
at least 90, no version qualifier on either recording or its release groups,
no embedded Recording ID naming a third recording, and a known MusicBrainz
disambiguation (looked up, since AcoustID omits it) without version words on
both recordings. Then the verdict is
ACCEPT with reason_code ``equivalent_recording``; one failing condition keeps
it REVIEW (or REJECT where the old rules already rejected).

Facts recorded from MusicBrainz/AcoustID for "The Big Blue" (The Brookes
Brothers): wanted 8c2f0a71 (single B-side, 293000 ms); AcoustID 97% for
0e7cb5be (album recording, 292402 ms, on RG 45c8abb7 and compilations).
Synthetic otherwise; no network.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.matching import verify_audio_against_request
from backend.matching.recording import EQUIVALENT_RECORDING_RULE
import helpers_mb
from helpers_mb import _acoustid_parse_candidates

WANTED = "8c2f0a71-a1c1-491f-8285-87af9d73f943"
ALBUM_TWIN = "0e7cb5be-36c2-40ae-916c-d72c10138cdc"
THIRD = "cccccccc-0000-0000-0000-000000000003"
ALBUM_RG = "45c8abb7-1efc-43ee-8642-39093a7c34b1"
ARTIST = "The Brookes Brothers"
TITLE = "The Big Blue"


#: recording id -> MB disambiguation served by the stubbed lookup (None = outage).
MB_DISAMBIGUATION = {}


def _stub_disambiguation(rid):
    return MB_DISAMBIGUATION.get(rid, "")


_patch = mock.patch.object(helpers_mb, "mb_recording_disambiguation", side_effect=_stub_disambiguation)


def setUpModule():
    _patch.start()  # no test here may reach MusicBrainz


def tearDownModule():
    _patch.stop()


def twin(**over):
    row = {"mb_trackid": ALBUM_TWIN, "title": TITLE, "artist": ARTIST, "score": 97,
           "mb_releasegroupid": ALBUM_RG, "acoustid_id": "aid", "sources": 10,
           "recording_duration": 292.402, "release_group_secondary_types": ["Compilation"]}
    row.update(over)
    return row


def verdict(hits, **over):
    kwargs = {"expected_title": TITLE, "expected_artist": ARTIST, "expected_recording_id": WANTED,
              "expected_duration_ms": 293000, "disambiguation_fn": _stub_disambiguation}
    kwargs.update(over)
    return verify_audio_against_request(hits, **kwargs)


class EquivalentRecordingVerdict(unittest.TestCase):
    def setUp(self):
        MB_DISAMBIGUATION.clear()

    def test_big_blue_is_accepted_as_equivalent(self):
        v = verdict([twin()], file_duration_s=293)
        self.assertEqual(v["decision"], "accept")
        self.assertEqual(v["reason_code"], "equivalent_recording")
        self.assertEqual(v["conflicts"], [])
        eq = v["equivalence"]
        self.assertTrue(eq["accepted"])
        self.assertEqual(eq["rule"], EQUIVALENT_RECORDING_RULE)
        self.assertEqual((eq["wanted_recording_id"], eq["matched_recording_id"]), (WANTED, ALBUM_TWIN))
        self.assertEqual((eq["wanted_duration_s"], eq["matched_duration_s"]), (293.0, 292.402))
        self.assertEqual(eq["score"], 0.97)
        self.assertEqual(eq["wanted_disambiguation"], "")
        self.assertEqual([(m["recording_id"], m["disambiguation"], m["failed"]) for m in eq["members"]],
                         [(ALBUM_TWIN, "", [])])
        self.assertEqual(eq["version_markers"], [])

    def _review(self, v, failed):
        self.assertEqual(v["decision"], "review", v["reason"])
        self.assertIn("acoustid_recording_id_differs", v["conflicts"])
        self.assertIn(failed, v["equivalence"]["failed"])
        self.assertNotIn("reason_code", v)

    def test_length_out_of_tolerance_is_review(self):
        self._review(verdict([twin(recording_duration=287.0)]), "duration_differs")

    def test_file_length_out_of_tolerance_is_review(self):
        self._review(verdict([twin()], file_duration_s=250), "duration_differs")

    def test_unknown_lengths_are_review(self):
        self._review(verdict([twin(recording_duration=None)]), "duration_unknown")
        self._review(verdict([twin()], expected_duration_ms=None), "duration_unknown")

    def test_low_score_is_review(self):
        self._review(verdict([twin(score=85)]), "score_below_equivalence_threshold")

    def test_artist_mismatch_is_not_accepted(self):
        v = verdict([twin(artist="Brookes Brothers")])
        self.assertNotEqual(v["decision"], "accept")
        if v["decision"] == "review":
            self.assertIn("artist_differs", v["equivalence"]["failed"])

    def test_conflicting_embedded_recording_id_is_review(self):
        self._review(verdict([twin()], embedded_recording_id=THIRD), "embedded_recording_id_conflicts")

    def test_embedded_id_of_either_recording_does_not_block(self):
        self.assertEqual(verdict([twin()], embedded_recording_id=ALBUM_TWIN)["decision"], "accept")
        self.assertEqual(verdict([twin()], embedded_recording_id=WANTED)["decision"], "accept")

    def test_version_marker_on_both_titles_is_review(self):
        for qualifier in ("(VIP Remix)", "(Live)", "(Instrumental)", "(Clean)", "(Radio Edit)",
                          "(A Cappella)", "(Extended Mix)", "(Acoustic)", "(Demo)"):
            title = f"{TITLE} {qualifier}"
            with self.subTest(qualifier=qualifier):
                self._review(verdict([twin(title=title)], expected_title=title), "version_marker")

    def test_marker_in_disambiguation_is_review(self):
        self._review(verdict([twin(disambiguation="instrumental")]), "version_marker")
        self._review(verdict([twin()], expected_disambiguation="live, 2011-05-01"), "version_marker")

    def test_live_or_remix_release_group_is_review(self):
        for rg_type in ("Live", "Remix", "DJ-mix"):
            with self.subTest(rg_type=rg_type):
                self._review(verdict([twin(release_group_secondary_types=["Compilation", rg_type])]),
                             "version_marker")

    def test_clean_explicit_swap_is_not_accepted(self):
        v = verdict([twin(title=f"{TITLE} (Clean)")], expected_title=f"{TITLE} (Explicit)")
        self.assertNotEqual(v["decision"], "accept")

    def test_remix_against_plain_title_is_still_rejected(self):
        self.assertEqual(verdict([twin(title=f"{TITLE} (VIP Remix)")])["decision"], "reject")

    def test_every_top_tier_recording_must_qualify(self):
        other = twin(mb_trackid=THIRD, score=96, recording_duration=None)
        self._review(verdict([twin(), other]), "duration_unknown")

    def test_weak_sourced_twin_alone_cannot_accept(self):
        strong = twin(mb_trackid=THIRD, score=60, sources=100)
        weak = twin(sources=2, weak_sources=True)
        self.assertNotEqual(verdict([weak, strong])["decision"], "accept")

    def test_no_expected_id_paths_unchanged(self):
        v = verdict([twin()], expected_recording_id="")
        self.assertEqual(v["decision"], "accept")
        self.assertNotIn("equivalence", v)

    def test_matched_disambiguation_marker_is_review(self):
        MB_DISAMBIGUATION[ALBUM_TWIN] = "clean"
        v = verdict([twin()])
        self._review(v, "version_marker")
        self.assertEqual(v["equivalence"]["members"][0]["disambiguation"], "clean")
        self.assertIn("clean", v["equivalence"]["version_markers"])

    def test_wanted_disambiguation_marker_is_review(self):
        MB_DISAMBIGUATION[WANTED] = "explicit"
        self._review(verdict([twin()]), "version_marker")

    def test_musicbrainz_outage_is_review(self):
        MB_DISAMBIGUATION[ALBUM_TWIN] = None
        v = verdict([twin()])
        self._review(v, "disambiguation_unknown")
        self.assertEqual(v["equivalence"]["members"][0]["failed"], ["disambiguation_unknown"])

    def test_no_lookup_available_is_review(self):
        self._review(verdict([twin()], disambiguation_fn=None), "disambiguation_unknown")

    def test_release_group_title_marker_is_review(self):
        self._review(verdict([twin(release_group_titles=["Some Album (clean)"])]), "version_marker")
        self.assertEqual(verdict([twin(release_group_titles=["Album (Deluxe Edition)"])])["decision"], "accept")

    def test_re_recorded_marker_is_review(self):
        title = f"{TITLE} (Re-Recorded)"
        self._review(verdict([twin(title=title)], expected_title=title), "version_marker")
        MB_DISAMBIGUATION[ALBUM_TWIN] = "2015 re-recording"
        self._review(verdict([twin()]), "version_marker")

    def test_failures_are_reported_per_tier_member(self):
        other = twin(mb_trackid=THIRD, score=95, title=TITLE, recording_duration=280.0)
        eq = verdict([twin(), other])["equivalence"]
        by_id = {m["recording_id"]: m for m in eq["members"]}
        self.assertEqual(by_id[ALBUM_TWIN]["failed"], [])
        self.assertEqual(by_id[THIRD]["failed"], ["duration_differs"])
        self.assertEqual(by_id[THIRD]["duration_s"], 280.0)
        self.assertEqual(eq["wanted_failed"], [])
        self.assertEqual(eq["failed"], ["duration_differs"])

    def _counted(self, values):
        calls = []

        def fn(rid):
            calls.append(rid)
            return values.get(rid, "")
        return calls, fn

    def test_one_member_tier_asks_musicbrainz_at_most_twice(self):
        calls, fn = self._counted({})
        self.assertEqual(verdict([twin()], disambiguation_fn=fn)["decision"], "accept")
        self.assertEqual(sorted(calls), sorted([WANTED, ALBUM_TWIN]))

    def test_outage_asks_musicbrainz_once_then_stops(self):
        calls, fn = self._counted({WANTED: None, ALBUM_TWIN: None})
        self._review(verdict([twin(), twin(mb_trackid=THIRD, score=96)], disambiguation_fn=fn),
                     "disambiguation_unknown")
        self.assertEqual(calls, [WANTED])

    def test_member_outage_stops_further_lookups(self):
        calls, fn = self._counted({ALBUM_TWIN: None})
        self._review(verdict([twin(), twin(mb_trackid=THIRD, score=96)], disambiguation_fn=fn),
                     "disambiguation_unknown")
        self.assertEqual(calls, [WANTED, ALBUM_TWIN])

    def test_weak_only_downgrade_does_not_claim_acceptance(self):
        strong = twin(mb_trackid=THIRD, score=60, sources=100)
        v = verdict([twin(sources=2, weak_sources=True), strong])
        self.assertEqual(v["decision"], "review")
        self.assertNotIn("reason_code", v)
        self.assertFalse(v["equivalence"]["accepted"])
        self.assertIn("weak_sources_only", v["equivalence"]["failed"])


class RealParserCleanTwin(unittest.TestCase):
    """QA B1 repro: candidates from the real AcoustID parser carry no
    disambiguation, so the rule must look it up before it accepts."""

    RAW = {"status": "ok", "results": [{"id": "aid1", "score": 0.97, "recordings": [{
        "id": ALBUM_TWIN, "title": TITLE, "duration": 292.402, "sources": 12,
        "artists": [{"name": ARTIST}],
        "releasegroups": [{"id": ALBUM_RG, "title": "Album", "type": "Album", "secondarytypes": []}],
        "releases": [{"id": "r1"}]}]}]}

    def _decide(self):
        import backend.acoustid_service as acs
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = Path(tmp.name) / "x.flac"
        f.write_bytes(b"x")
        return acs._audio_identity_decision(
            str(f), expected_artist=ARTIST, expected_title=TITLE, expected_mb_trackid=WANTED,
            acoustid_candidates=_acoustid_parse_candidates(self.RAW), expected_duration_ms=293000)

    def setUp(self):
        MB_DISAMBIGUATION.clear()

    def test_clean_twin_is_review(self):
        MB_DISAMBIGUATION[ALBUM_TWIN] = "clean"
        d = self._decide()
        self.assertEqual(d["final_action"], "review")
        self.assertIn("version_marker", d["equivalence"]["failed"])

    def test_outage_is_review(self):
        MB_DISAMBIGUATION[ALBUM_TWIN] = None
        d = self._decide()
        self.assertEqual(d["final_action"], "review")
        self.assertIn("disambiguation_unknown", d["equivalence"]["failed"])

    def test_plain_twin_is_accepted(self):
        d = self._decide()
        self.assertEqual((d["final_action"], d["reason_code"]), ("accept", "equivalent_recording"))


class MusicBrainzDisambiguationLookup(unittest.TestCase):
    """The real helper (unpatched): outage -> None, answer -> cached text."""

    def setUp(self):
        helpers_mb._MB_DISAMBIGUATION_CACHE.clear()
        self.addCleanup(helpers_mb._MB_DISAMBIGUATION_CACHE.clear)
        down = mock.patch.object(helpers_mb, "_MB_DISAMBIGUATION_DOWN_UNTIL", 0.0)
        down.start()
        self.addCleanup(down.stop)

    def _call(self, opened):
        real = _patch.temp_original
        with mock.patch.object(helpers_mb.provider_boundary, "opened", opened):
            return real(ALBUM_TWIN)

    def test_outage_returns_none_and_is_not_cached(self):
        def boom(*a, **k):
            raise OSError("down")
        self.assertIsNone(self._call(boom))
        self.assertNotIn(ALBUM_TWIN, helpers_mb._MB_DISAMBIGUATION_CACHE)

    def test_outage_pauses_lookups_for_a_while(self):
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise OSError("down")
        self.assertIsNone(self._call(boom))
        self.assertIsNone(self._call(boom))  # inside the pause: MusicBrainz not asked
        self.assertEqual(len(calls), 1)
        with mock.patch.object(helpers_mb.time, "monotonic",
                               return_value=helpers_mb._MB_DISAMBIGUATION_DOWN_UNTIL + 1):
            self.assertIsNone(self._call(boom))
        self.assertEqual(len(calls), 2)

    def test_answer_is_returned_and_cached(self):
        import contextlib
        import io as _io
        import json

        @contextlib.contextmanager
        def ok(*a, **k):
            yield _io.BytesIO(json.dumps({"id": ALBUM_TWIN, "disambiguation": "clean"}).encode())
        self.assertEqual(self._call(ok), "clean")
        self.assertEqual(helpers_mb._MB_DISAMBIGUATION_CACHE[ALBUM_TWIN], "clean")

    def test_other_id_in_answer_is_unknown(self):
        import contextlib
        import io as _io
        import json

        @contextlib.contextmanager
        def merged(*a, **k):
            yield _io.BytesIO(json.dumps({"id": THIRD, "disambiguation": ""}).encode())
        self.assertIsNone(self._call(merged))


class AcoustIDParserCarriesEquivalenceFields(unittest.TestCase):
    def test_recording_length_and_release_group_types(self):
        rows = _acoustid_parse_candidates({"results": [{"id": "aid", "score": 0.97, "recordings": [{
            "id": ALBUM_TWIN, "title": TITLE, "duration": 292, "artists": [{"name": ARTIST}],
            "releasegroups": [{"id": ALBUM_RG, "title": "Album", "type": "Album",
                               "secondarytypes": ["Compilation"]}],
        }]}]})
        self.assertEqual(rows[0]["recording_duration"], 292.0)
        self.assertEqual(rows[0]["release_group_secondary_types"], ["Compilation"])
        self.assertEqual(rows[0]["release_group_titles"], ["Album"])
        self.assertEqual(rows[0]["duration"], "")  # file length key unchanged


class RequestedTrackDownloadPath(unittest.TestCase):
    """acquisition_service: the download gate imports the equivalent file."""

    @classmethod
    def setUpClass(cls):
        import app  # noqa: F401  -- loads the module family in order
        import backend.acquisition_service as acq
        import backend.acoustid_service as acs
        cls.acq, cls.acs = acq, acs

    def _run(self, track, candidates):
        acq, acs = self.acq, self.acs

        def match(path_value, artist, title, mbid="", expected_duration_ms=None):
            identity = acs._audio_identity_decision(
                path_value, expected_artist=artist, expected_title=title, expected_mb_trackid=mbid,
                acoustid_candidates=candidates, expected_duration_ms=expected_duration_ms)
            return {"ok": identity["final_action"] == "accept", "title_score": 1.0, "artist_score": 1.0,
                    "identity": identity}

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = Path(tmp.name) / "02 The Big Blue.mp3"
        f.write_bytes(b"x")
        log = []
        with mock.patch.object(acq, "_playlist_download_match", side_effect=match), \
                mock.patch.object(acq, "_playlist_download_audio_allowed", return_value=True), \
                mock.patch.object(acq, "_playlist_stamp_download_tags"), \
                mock.patch.object(acq.composite_workflows, "delete_file") as delete:
            result = acq._validate_wanted_download_identity_before_import(tmp.name, [track], log,
                                                                       fallback_artist=ARTIST)
        delete.assert_not_called()
        return f, result, log

    def test_equivalent_recording_imports_with_evidence(self):
        track = {"title": TITLE, "artist": ARTIST, "track": 2, "mb_trackid": WANTED, "duration_ms": 293000}
        f, (verified, undelivered, deferred), log = self._run(track, [twin()])
        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0]["mb_trackid"], WANTED)
        self.assertEqual(verified[0]["identity_equivalence"]["matched_recording_id"], ALBUM_TWIN)
        self.assertEqual((undelivered, deferred), ([], []))
        self.assertTrue(any("equivalent to wanted recording" in line and EQUIVALENT_RECORDING_RULE in line
                            for line in log), log)

    def test_out_of_tolerance_stays_staged_for_review(self):
        track = {"title": TITLE, "artist": ARTIST, "track": 2, "mb_trackid": WANTED, "duration_ms": 293000}
        f, (verified, undelivered, deferred), _log = self._run(track, [twin(recording_duration=270)])
        self.assertEqual(verified, [])
        self.assertEqual(deferred, [str(f)])
        self.assertTrue(f.exists())
        # Review gets the side-by-side evidence and the failing condition.
        eq = undelivered[0]["identity_equivalence"]
        self.assertEqual((eq["wanted_duration_s"], eq["matched_duration_s"]), (293.0, 270.0))
        self.assertIn("duration_differs", eq["failed"])


class MissingTrackMergePath(unittest.TestCase):
    """import_service: the post-import fill validation applies the same rule."""

    def _validate(self, cands, *, length=293.0, item_mbid=WANTED):
        import backend.import_service as imp
        from backend.provider_boundary import ProviderOutcome, ProviderResult
        mb = {"ok": True, "tracks": [{"disc": 1, "track": 2, "mb_trackid": WANTED, "title": TITLE,
                                      "duration_ms": 293000, "disambiguation": ""}]}
        rows = [{"id": 7, "title": TITLE, "path": "/music/b.flac", "disc": 1, "track": 2,
                 "mb_trackid": item_mbid, "length": length}]
        answer = ProviderResult("acoustid", ProviderOutcome.CONFIRMED, data=cands)
        log = []
        with mock.patch.object(imp, "_fetch_mb_release_tracklist", return_value=mb), \
                mock.patch.object(imp.composite_workflows, "find_all_items_by_album_id", return_value=rows), \
                mock.patch.object(imp, "_album_item_abs_path", side_effect=lambda p: p), \
                mock.patch.object(imp, "_acoustid_lookup_cached_outcome", return_value=answer):
            res = imp._validate_wanted_album_items_with_acoustid(
                1, "rel-1", [{"disc": 1, "track": 2, "mb_trackid": WANTED, "title": TITLE}], log,
                expected_artist=ARTIST)
        return res, log

    def test_equivalent_recording_is_confirmed_and_logged(self):
        res, log = self._validate([twin()])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["confirmed"], 1)
        self.assertTrue(any("equivalent recording accepted" in line and ALBUM_TWIN in line for line in log), log)

    def test_file_length_off_is_unverified(self):
        res, _log = self._validate([twin()], length=240.0)
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["unverified"]), 1)


class CarrierRecordsEquivalenceForReview(unittest.TestCase):
    """The evidence written at STAGED reaches the Review packet."""

    def test_review_identity_carries_equivalence(self):
        import os
        import backend.recovery_carrier as rc
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: store keeps the DB open
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, {"RECOVERY_CARRIER_STATE_DIR": tmp.name}):
            cid = rc.create_carrier(existing_album_id=5, mb_releasegroupid="967158ba-0000-0000-0000-000000000000",
                                    wanted_tracks=[{"track": 2, "recording_id": WANTED}],
                                    state="downloaded")["carrier_id"]
            evidence = verdict([twin(recording_duration=270)])["equivalence"]
            rc.advance_state(cid, "downloaded", checkpoint="STAGED",
                             payload_extra={"identity_equivalence": [evidence]})
            packet = rc.review_identity(rc.get_carrier(cid))
        self.assertEqual(packet["identity_equivalence"][0]["matched_recording_id"], ALBUM_TWIN)
        self.assertIn("duration_differs", packet["identity_equivalence"][0]["failed"])

    def test_retry_without_evidence_clears_the_previous_attempt(self):
        import os
        import backend.acquisition_service as acq
        import backend.recovery_carrier as rc
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: store keeps the DB open
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, {"RECOVERY_CARRIER_STATE_DIR": tmp.name}):
            cid = rc.create_carrier(existing_album_id=5, mb_releasegroupid="967158ba-0000-0000-0000-000000000000",
                                    wanted_tracks=[{"track": 2, "recording_id": WANTED}],
                                    state="downloaded")["carrier_id"]
            run = mock.Mock(req=mock.Mock(recovery_carrier_id=cid), log=[])
            run._recovery_provenance_payload = lambda folder: {}
            advance = acq._AlbumDownloadRun._recovery_advance
            first = verdict([twin(recording_duration=270)])["equivalence"]
            # Attempt 1 stages with evidence; attempt 2 (the same calls the
            # stage makes) starts clean and stages with none.
            advance(run, "downloaded", "STAGED", extra={"identity_equivalence": [first]})
            advance(run, "downloaded", "DOWNLOADED", source_folder="/staging/a2",
                    extra={"identity_equivalence": []})
            self.assertEqual(rc.review_identity(rc.get_carrier(cid))["identity_equivalence"], [])
            advance(run, "downloaded", "STAGED", extra={"identity_equivalence": []})
            packet = rc.review_identity(rc.get_carrier(cid))
        self.assertEqual(packet["identity_equivalence"], [])


if __name__ == "__main__":
    unittest.main()
