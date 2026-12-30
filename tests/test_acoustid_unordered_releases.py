"""#1041 QA F1: AcoustID lists a recording's releases in no particular order.

Since the parser reads the nested releases, an AcoustID candidate carries
``mb_albumids``. Its first entry must never be taken as the preferred release:
with no explicit release, MusicBrainz's own album-first, avoid-Various-Artists
choice in ``_fetch_mb_recording_details`` decides. Here AcoustID lists a VA
compilation's release group first and the artist's album second.

Synthetic data only; MusicBrainz HTTP is mocked at the provider boundary.
"""
import io
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import backend.provider_boundary as provider_boundary
from helpers_mb import _acoustid_parse_candidates

REC = "aaaaaaaa-1111-4111-8111-111111111111"
REL_VA = "bbbbbbbb-2222-4222-8222-222222222222"
RG_VA = "cccccccc-3333-4333-8333-333333333333"
REL_ALBUM = "dddddddd-4444-4444-8444-444444444444"
RG_ALBUM = "eeeeeeee-5555-4555-8555-555555555555"
ARTIST = [{"name": "Real Artist", "artist": {"id": "ffffffff-6666-4666-8666-666666666666"}}]
VA = [{"name": "Various Artists", "artist": {"id": "89ad4ac3-39f7-470e-963a-56509c546377"}}]

# AcoustID /v2/lookup: the VA compilation's release group first.
ACOUSTID_RESPONSE = {"status": "ok", "results": [{"id": "fp-1", "score": 0.97, "recordings": [{
    "id": REC, "title": "Song", "artists": [{"name": "Real Artist"}], "sources": 20,
    "releasegroups": [
        {"id": RG_VA, "title": "Now Hits 99", "type": "Album", "secondarytypes": ["Compilation"],
         "releases": [{"id": REL_VA, "title": "Now Hits 99"}]},
        {"id": RG_ALBUM, "title": "Real Album", "type": "Album",
         "releases": [{"id": REL_ALBUM, "title": "Real Album"}]},
    ]}]}]}

# MusicBrainz /recording/<id>?inc=releases+release-groups+...: same order.
MB_RECORDING = {"id": REC, "title": "Song", "length": 200000, "artist-credit": ARTIST, "releases": [
    {"id": REL_VA, "title": "Now Hits 99", "artist-credit": VA, "date": "1999", "country": "US",
     "release-group": {"id": RG_VA, "primary-type": "Album", "secondary-types": ["Compilation"]},
     "media": [{"position": 1, "track-count": 20, "tracks": [
         {"position": 7, "number": "7", "recording": {"id": REC}}]}]},
    {"id": REL_ALBUM, "title": "Real Album", "artist-credit": ARTIST, "date": "1998", "country": "US",
     "release-group": {"id": RG_ALBUM, "primary-type": "Album", "secondary-types": []},
     "media": [{"position": 1, "track-count": 10, "tracks": [
         {"position": 3, "number": "3", "recording": {"id": REC}}]}]},
]}


@contextmanager
def _mb_answers(_service, _req, timeout=None):
    yield io.BytesIO(json.dumps(MB_RECORDING).encode())


def _acoustid_candidate():
    (cand,) = _acoustid_parse_candidates(ACOUSTID_RESPONSE)
    assert cand["mb_albumids"] == [REL_VA, REL_ALBUM], cand["mb_albumids"]
    return cand


class AcoustidFirstReleaseIsNotPreferred(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(provider_boundary, "opened", side_effect=_mb_answers)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_item_suggestion_fills_the_artists_album(self):
        from backend.item_ai_suggest_service import _fill_from_musicbrainz
        from backend.matching_contract import AiState
        suggestions = {"mb_trackid": REC}
        _fill_from_musicbrainz(suggestions, _acoustid_candidate(), AiState())
        self.assertEqual(suggestions["mb_albumid"], REL_ALBUM)
        self.assertEqual(suggestions["mb_releasegroupid"], RG_ALBUM)
        self.assertEqual(suggestions["album"], "Real Album")

    def test_track_evidence_enrichment_uses_the_artists_album(self):
        import backend.ai_evidence_service as evidence
        import helpers_mb
        seen = []
        real = helpers_mb._fetch_mb_recording_details

        def spy(mb_trackid, preferred_albumid=""):
            seen.append(preferred_albumid)
            return real(mb_trackid, preferred_albumid)

        with mock.patch.object(evidence, "_fetch_mb_recording_details", side_effect=spy):
            evidence._enrich_track_ai_candidate(
                {"title": "Song", "artist": "Real Artist", "album": "", "length": 200}, _acoustid_candidate())
        self.assertEqual(seen, [""])

    def test_playlist_placement_picks_the_artists_album(self):
        import backend.playlist_service as ps
        fetched = []

        def tracklist(mb_albumid, log=None):
            fetched.append(mb_albumid)
            return {}  # stop here: the placement then skips this release

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        audio = Path(tmp.name) / "song.flac"
        audio.write_bytes(b"x")
        with mock.patch.object(ps, "_playlist_album_tag_release_placement", return_value={"ok": False}), \
                mock.patch.object(ps, "_playlist_resolve_item_path", return_value=audio), \
                mock.patch.object(ps, "_acoustid_hits_or_none", return_value=[_acoustid_candidate()]), \
                mock.patch.object(ps, "_playlist_recording_search_candidates", return_value=[]), \
                mock.patch.object(ps, "_fetch_mb_release_tracklist", side_effect=tracklist):
            ps._playlist_resolve_album_placement(
                {"query_title": "Song", "query_artist": "Real Artist", "path": str(audio), "length": 200},
                {"title": "Song", "artist": "Real Artist"}, [])
        self.assertEqual(fetched, [REL_ALBUM])


class CandidateReleaseProvenance(unittest.TestCase):
    def _sources(self, candidate):
        from backend.matching_contract import build_recording_matching_decision
        out = build_recording_matching_decision(
            current={"title": "Song", "artist": "Real Artist"}, candidate=candidate, details={})
        return out.to_dict()

    def test_an_unordered_release_list_names_no_release(self):
        found = json.dumps(self._sources(_acoustid_candidate()), default=str)
        self.assertNotIn(f'"candidate_release_id": "{REL_VA}"', found)
        self.assertIn('"candidate_release_id": ""', found)

    def test_a_single_listed_release_is_kept(self):
        cand = dict(_acoustid_candidate(), mb_albumids=[REL_ALBUM])
        found = json.dumps(self._sources(cand), default=str)
        self.assertIn(f'"candidate_release_id": "{REL_ALBUM}"', found)


if __name__ == "__main__":
    unittest.main()
