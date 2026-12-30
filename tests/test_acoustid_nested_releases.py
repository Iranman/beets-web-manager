"""AcoustID nests releases inside release groups.

The lookup asks for ``meta=recordings releases releasegroups sources``. With
``releasegroups`` in meta, acoustid-server (acoustid/api/v2/__init__.py,
``inject_recordings``) puts each release inside its release group and never
sets ``recordings[].releases``; the top-level ``releases`` list appears only
for ``meta=releases`` without ``releasegroups``. Before this fix every
``mb_albumids`` was empty, so ``acoustid_release_hits`` was always ``{}``.

Synthetic data in the server's real output shape; no network.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.matching.folder_identity import rank_folder_candidates
from backend.provider_boundary import ProviderOutcome, ProviderResult
from helpers_mb import _acoustid_parse_candidates

acs = None


def setUpModule():
    # Imported at run time, not collection: backend.acoustid_service loads
    # app_runtime, whose module-level stores read env vars that later test
    # modules (test_ai_batch_retry_race) set while they are collected.
    global acs
    import backend.acoustid_service as acs

REC = "5fbba1d8-824f-4975-869d-d32f87fcf17b"
RG_ALBUM = "b1c9f375-77c4-353b-827e-3dea0cd048f6"
RG_HITS = "0a0a0a0a-1111-4111-8111-111111111111"
REL_US = "1646f235-d548-3388-81ed-418e3d177f60"
REL_UK = "2b2b2b2b-2222-4222-8222-222222222222"
REL_HITS = "3c3c3c3c-3333-4333-8333-333333333333"

# One /v2/lookup result as acoustid-server returns it for
# meta=recordings+releases+releasegroups+sources (no "compress").
NESTED_RESPONSE = {
    "status": "ok",
    "results": [{
        "id": "9ff43b6a-4f16-427c-93c2-92307ca505e0",
        "score": 0.97,
        "recordings": [{
            "id": REC,
            "title": "I Can't Get Next to You",
            "duration": 223,
            "sources": 41,
            "artists": [{"id": "fb7272ba-f130-4f0a-934d-6eeea4c18c9a", "name": "Al Green"}],
            "releasegroups": [
                {"id": RG_ALBUM, "type": "Album", "title": "Al Green Gets Next to You",
                 "artists": [{"id": "fb7272ba-f130-4f0a-934d-6eeea4c18c9a", "name": "Al Green"}],
                 "releases": [
                     {"id": REL_US, "title": "Al Green Gets Next to You", "country": "US",
                      "date": {"year": 1971, "month": 8}, "track_count": 10, "medium_count": 1},
                     {"id": REL_UK, "title": "Al Green Gets Next to You", "country": "GB",
                      "date": {"year": 1971}, "track_count": 10, "medium_count": 1},
                 ]},
                {"id": RG_HITS, "type": "Album", "secondarytypes": ["Compilation"],
                 "title": "Greatest Hits",
                 "releases": [{"id": REL_HITS, "title": "Greatest Hits", "country": "US",
                               "date": {"year": 1975}, "track_count": 10}]},
            ],
        }],
    }],
}


class NestedShapeParseTests(unittest.TestCase):

    def test_release_ids_come_from_nested_release_groups(self):
        (cand,) = _acoustid_parse_candidates(NESTED_RESPONSE)
        self.assertEqual(cand["mb_albumids"], [REL_US, REL_UK, REL_HITS])
        self.assertEqual(cand["mb_releasegroupids"], [RG_ALBUM, RG_HITS])
        self.assertTrue(cand["release_group_ambiguous"])
        self.assertEqual(cand["album"], "Al Green Gets Next to You")
        self.assertEqual(cand["year"], "1971")
        self.assertEqual(cand["release_group_secondary_types"], ["Compilation"])

    def test_top_level_releases_shape_still_parses(self):
        """meta=releases without releasegroups: releases sit on the recording."""
        data = {"results": [{"id": "aid", "score": 0.95, "recordings": [{
            "id": REC, "title": "Song",
            "releases": [{"id": REL_US, "title": "Album", "date": {"year": 1971},
                          "releasegroup": {"id": RG_ALBUM, "title": "Album"}}],
        }]}]}
        (cand,) = _acoustid_parse_candidates(data)
        self.assertEqual(cand["mb_albumids"], [REL_US])
        self.assertEqual(cand["mb_releasegroupid"], RG_ALBUM)

    def test_release_listed_twice_is_counted_once(self):
        rec = dict(NESTED_RESPONSE["results"][0]["recordings"][0])
        rec["releases"] = [{"id": REL_US, "title": "Al Green Gets Next to You"}]
        (cand,) = _acoustid_parse_candidates({"results": [{"id": "a", "score": 0.9, "recordings": [rec]}]})
        self.assertEqual(cand["mb_albumids"].count(REL_US), 1)


def _hit(rec, score, releases):
    return {"mb_trackid": rec, "score": score, "mb_albumids": releases, "sources": 10, "weak_sources": False}


class MultiFileReleaseHitsTests(unittest.TestCase):
    """acoustid_release_hits counts files whose CONFIRMED recording is on a release."""

    def _hits(self, per_file):
        with mock.patch.object(acs, "_acoustid_lookup_cached", side_effect=lambda p: per_file[p]), \
                mock.patch.object(acs, "_read_file_media_tags", return_value={"title": "t", "artist": "a"}):
            return acs._acoustid_multi_file(list(per_file))

    def test_real_parse_feeds_release_hits(self):
        parsed = _acoustid_parse_candidates(NESTED_RESPONSE)
        self.assertEqual(self._hits({"a.flac": parsed, "b.flac": parsed}),
                         {REL_US: 2, REL_UK: 2, REL_HITS: 2})

    def test_unconfirmed_file_adds_no_hits(self):
        """A low score, or two recordings within the ambiguity window, is no proof."""
        other = "9d9d9d9d-9999-4999-8999-999999999999"
        self.assertEqual(self._hits({
            "low.flac": [_hit(REC, 40, [REL_HITS])],
            "tied.flac": [_hit(REC, 95, [REL_US]), _hit(other, 94, [REL_HITS])],
        }), {})

    def test_one_file_counts_once_per_release(self):
        """Two rows of one file never make one file look like two."""
        hits = [_hit(REC, 95, [REL_US, REL_US])]
        self.assertEqual(self._hits({"a.flac": hits}), {REL_US: 1})


class ParsedCacheVersionTests(unittest.TestCase):
    """Matches parsed before ACOUSTID_PARSE_VERSION are looked up again, lazily."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.audio = Path(tmp.name) / "a.flac"
        self.audio.write_bytes(b"x")
        self.cache = Path(tmp.name) / "cache"
        _, key = acs._audio_cache_file_identity(str(self.audio))
        self.entry = self.cache / key[:2] / f"{key}.json"
        self.entry.parent.mkdir(parents=True)
        patcher = mock.patch.object(acs, "_ACOUSTID_FILE_CACHE_DIR", self.cache)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, payload):
        self.entry.write_text(json.dumps(payload), encoding="utf-8")

    def _lookup(self, answer):
        with mock.patch.object(acs, "acoustid_lookup_outcome", return_value=answer) as call:
            result = acs._acoustid_lookup_cached_outcome(str(self.audio))
        return result, call.call_count

    def test_old_match_is_looked_up_again_and_rewritten(self):
        self._write({"data": [_hit(REC, 95, [])], "duration": 223})
        fresh = ProviderResult("acoustid", ProviderOutcome.CONFIRMED, data=[_hit(REC, 95, [REL_US])])
        result, calls = self._lookup(fresh)
        self.assertEqual((calls, result.data[0]["mb_albumids"]), (1, [REL_US]))
        stored = json.loads(self.entry.read_text(encoding="utf-8"))
        self.assertEqual(stored["parse"], acs.ACOUSTID_PARSE_VERSION)
        _, calls = self._lookup(fresh)
        self.assertEqual(calls, 0)  # the rewritten entry is current

    def test_legacy_list_match_is_looked_up_again(self):
        self._write([_hit(REC, 95, [])])
        _, calls = self._lookup(ProviderResult("acoustid", ProviderOutcome.CONFIRMED, data=[_hit(REC, 95, [REL_US])]))
        self.assertEqual(calls, 1)

    def test_old_no_match_is_still_trusted(self):
        """The parser change cannot turn a no-match into a match: no request."""
        self._write({"data": [], "duration": 223})
        result, calls = self._lookup(None)
        self.assertEqual((calls, result.outcome), (0, ProviderOutcome.NO_RESULT))

    def test_failed_re_lookup_keeps_the_old_answer(self):
        """An outage during the re-lookup never discards the cached recording."""
        self._write({"data": [_hit(REC, 95, [])]})
        result, calls = self._lookup(ProviderResult("acoustid", ProviderOutcome.RATE_LIMITED, data=[]))
        self.assertEqual((calls, result.outcome, result.from_cache), (1, ProviderOutcome.CONFIRMED, True))
        self.assertNotIn("parse", json.loads(self.entry.read_text(encoding="utf-8")))

    def test_cache_only_reads_still_see_old_entries(self):
        self._write({"data": [_hit(REC, 95, [])]})
        self.assertEqual(acs._acoustid_cached_fingerprint_ids(str(self.audio)), [REC])


class SiblingEditionTests(unittest.TestCase):
    """Within one Release Group, the edition the fingerprints point away from is
    not the representative when a sibling edition passes the same gates."""

    @staticmethod
    def _release(rid, mismatch):
        return {"release_id": rid, "release_group_id": RG_ALBUM, "track_count": 10,
                "preflight": {"acoustid_mismatch": mismatch},
                "matching_decision": {"action_allowed": True,
                                      "evidence": {"canonical_match": {"score": 0.9}}}}

    def test_mismatched_edition_loses_the_representative_slot(self):
        (row,) = rank_folder_candidates([self._release(REL_US, True), self._release(REL_UK, False)], 10)
        self.assertEqual(row["representative_release_id"], REL_UK)
        self.assertNotIn("acoustid_mismatch", row["evidence"]["conflicts"])

    def test_mismatch_alone_still_blocks_automation(self):
        (row,) = rank_folder_candidates([self._release(REL_US, True)], 10)
        self.assertIn("acoustid_mismatch", row["evidence"]["conflicts"])
        self.assertFalse(row["evidence"]["action_allowed"])


if __name__ == "__main__":
    unittest.main()
