"""The stored review reason is shown in the Review Queue, so it never carries
exception or provider text (PR #891 FU-1)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.ai_service as ai_service
from backend import provider_boundary as pb

RAW = 'HTTP 503 <html>upstream body token=FAKE-CREDENTIAL-7d1e</html>'


class MusicBrainzLookupFailureReasonTests(unittest.TestCase):
    def _suggest_during_outage(self, discogs):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Artist - Album"
            folder.mkdir()
            evidence = {"audio_files": [], "folder_track_count": 0, "nested_audio_count": 0,
                        "guessed_artist": "Artist", "guessed_album": "Album", "guessed_year": "",
                        "track_lines": [], "filenames": []}
            outage = pb.ProviderError(pb.ProviderOutcome.UNAVAILABLE, RAW, provider="musicbrainz")
            with mock.patch.object(ai_service, "_ai_api_key", return_value=""), \
                    mock.patch.object(ai_service, "_build_folder_evidence", return_value=evidence), \
                    mock.patch.object(ai_service, "_resolve_import_review_source_path", return_value=(folder, None)), \
                    mock.patch.object(ai_service, "_acoustid_multi_file", return_value={}), \
                    mock.patch.object(ai_service, "_mb_release_search", side_effect=outage), \
                    mock.patch.object(ai_service, "_mb_release_search_by_folder_tracks", return_value=[]), \
                    mock.patch.object(ai_service, "_discogs_release_fallback_candidate", return_value=discogs), \
                    mock.patch.object(ai_service, "_ai_match_evidence_packet", return_value={}):
                return ai_service._ai_suggest_folder_internal(str(folder))

    def test_lookup_failure_offers_no_discogs_fallback(self):
        # PR #891 B2: "MusicBrainz has no match" is unproven during an outage.
        discogs = {"artist": "Artist", "album": "Album", "discogs_url": "https://www.discogs.com/release/1"}
        out = self._suggest_during_outage(discogs)
        self.assertIsNone(out["suggestion"]["discogs_candidate"])
        self.assertTrue(out["suggestion"]["reason"].startswith("MusicBrainz lookup failed"))

    def test_lookup_failure_reason_is_fixed_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Artist - Album"
            folder.mkdir()
            evidence = {"audio_files": [], "folder_track_count": 0, "nested_audio_count": 0,
                        "guessed_artist": "Artist", "guessed_album": "Album", "guessed_year": "",
                        "track_lines": [], "filenames": []}
            outage = pb.ProviderError(pb.ProviderOutcome.UNAVAILABLE, RAW, provider="musicbrainz")
            with mock.patch.object(ai_service, "_ai_api_key", return_value=""), \
                    mock.patch.object(ai_service, "_build_folder_evidence", return_value=evidence), \
                    mock.patch.object(ai_service, "_resolve_import_review_source_path", return_value=(folder, None)), \
                    mock.patch.object(ai_service, "_acoustid_multi_file", return_value={}), \
                    mock.patch.object(ai_service, "_mb_release_search", side_effect=outage), \
                    mock.patch.object(ai_service, "_mb_release_search_by_folder_tracks", return_value=[]), \
                    mock.patch.object(ai_service, "_discogs_release_fallback_candidate", return_value={}), \
                    mock.patch.object(ai_service, "_ai_match_evidence_packet", return_value={}):
                out = ai_service._ai_suggest_folder_internal(str(folder))
        reason = out["suggestion"]["reason"]
        self.assertTrue(reason.startswith("MusicBrainz lookup failed"), reason)
        for raw in ("HTTP 503", "upstream body", "FAKE-CREDENTIAL", "WARN:"):
            self.assertNotIn(raw, reason)


if __name__ == "__main__":
    unittest.main()
