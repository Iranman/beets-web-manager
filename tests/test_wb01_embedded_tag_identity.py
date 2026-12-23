"""WB-01 Q1b-D14 / Q1b-D05 / PD-08: a folder's own embedded MusicBrainz tags
reach the canonical evaluator on the local-scan path.

Real-media finding: 21 Savage "The Slaughter Tape" (14/14 files carrying
embedded Recording, Release and Release Group IDs) and 112 "Forever" were
ranked "60% / 0 of 14 tracks verified" with AcoustID unconfigured, so Stage 2b
never ran and every album needed a manual Release Group entry. The local walk
in ``_folder_release_preflight`` built each track from its filename only.

Synthetic MusicBrainz/AcoustID data only; no provider is called and no real
media is read (``embedded_identity_map_for_folder`` is patched to return the
tags a fully tagged rip carries)."""
import unittest
from unittest import mock

import backend.matching_service as ms
from backend.provider_boundary import ProviderOutcome, ProviderResult
from tests.test_import_folder_identity import RECS, RG_A, RG_B, REL_A, _FolderFixture

ARTIST = "e0000000-0000-0000-0000-00000000000e"


class EmbeddedTagIdentityTests(_FolderFixture):
    def setUp(self):
        super().setUp()
        # AcoustID not configured (the QA setup): no fingerprint answers at all.
        self.outcome = ProviderResult("acoustid", ProviderOutcome.NOT_CONFIGURED, data=None)
        self.tags = {}

    def _tag_all(self, rg=RG_A, recs=RECS):
        self.tags = {p: {"title": t, "mb_releasegroupid": rg, "mb_albumartistid": ARTIST,
                         "mb_artistid": ARTIST, "mb_recording_id": recs[i], "track": str(i + 1), "disc": "1"}
                     for i, (p, t) in enumerate(zip(self.paths, ["One", "Two", "Three"]))}
        self.embedded = {p: {"mb_trackid": recs[i], "mb_albumid": REL_A, "mb_releasegroupid": rg}
                         for i, p in enumerate(self.paths)}

    def _patches(self):
        return super()._patches() + [
            mock.patch.object(ms, "embedded_identity_map_for_folder", side_effect=lambda folder: dict(self.tags)),
        ]

    def test_fully_tagged_folder_is_proven_without_acoustid(self):
        self._tag_all()
        result = self.identify()
        top = result["candidates"][0]
        self.assertEqual(top["release_group_id"], RG_A)
        # Was 0/3 before the fix: the evaluator never saw the embedded IDs.
        self.assertEqual(top["evidence"]["local_tracks_verified"], 3)
        auto = result["auto_import"]
        # docs/ARCHITECTURE.md (Stage 2b): every file proven by a confirmed
        # fingerprint OR a matching embedded Recording ID; Beets' strong match
        # on the pinned re-import stays a post-condition.
        self.assertTrue(auto["eligible"], auto)
        self.assertEqual((auto["release_group_id"], auto["release_id"]), (RG_A, REL_A))
        self.assertIn("beets_strong_match", auto["post_conditions"])

    def test_no_key_warning_matches_a_fully_tagged_folder_being_proven(self):
        # #894 review item 5: the batch warning said nothing could be proven
        # without an AcoustID key, but complete embedded Recording IDs are proof.
        import backend.ai_service as ai
        self._tag_all()
        self.assertTrue(self.identify()["auto_import"]["eligible"])
        warning = " ".join(ai._ai_batch_capability_warnings(
            {"acoustid_key": False, "beets_fingerprinting": True, "beets_metadata_source": True}))
        self.assertIn("No AcoustID API key", warning)
        self.assertIn("MusicBrainz Recording ID", warning)
        self.assertNotIn("never re-imported automatically", warning)

    def test_embedded_release_group_contradicting_the_candidate_is_a_conflict(self):
        # The files say RG_B, but RG_B cannot be resolved and only RG_A is a
        # candidate: identity evidence conflicts, so nothing auto-imports.
        self._tag_all(rg=RG_B)
        self.rg_to_release = {RG_B: ""}
        result = self.identify()
        self.assertFalse(result["auto_import"]["eligible"], result["auto_import"])
        top = result["candidates"][0]
        self.assertIn("file_release_group_conflict", top["evidence"]["conflicts"])
        self.assertFalse(top["evidence"]["action_allowed"])

    def test_partly_tagged_folder_stays_in_review(self):
        # Only one file carries its Recording ID: never auto-imported.
        self._tag_all()
        first = self.paths[0]
        self.tags = {first: self.tags[first]}
        self.embedded = {first: self.embedded[first]}
        result = self.identify()
        self.assertFalse(result["auto_import"]["eligible"])
        self.assertEqual(result["candidates"][0]["evidence"]["local_tracks_verified"], 1)

    def test_untagged_folder_is_unchanged(self):
        result = self.identify()
        self.assertFalse(result["auto_import"]["eligible"])
        self.assertEqual(result["candidates"][0]["evidence"]["local_tracks_verified"], 0)


class FolderMatchRatioTests(unittest.TestCase):
    """PD-08: "Folder match 1200%" -- one folder file next to an existing
    12-track album counted the album's own matches against the folder."""

    def test_existing_album_items_do_not_count_as_folder_matches(self):
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name) / "4906d851f5-112 - Part III"
        folder.mkdir()
        (folder / "07 Unrelated.flac").write_bytes(b"synthetic")
        titles = [f"Song {i}" for i in range(1, 13)]
        mb_tracks = [{"title": t, "track": i + 1, "disc": 1, "recording_id": f"r{i}"} for i, t in enumerate(titles)]
        album_items = [{"id": i + 1, "title": t, "track": i + 1, "disc": 1, "path": f"/music/112/Part III/{i + 1:02d}.flac",
                        "mb_trackid": "", "length": 0} for i, t in enumerate(titles)]
        with mock.patch.object(ms, "DOWNLOADS_ROOT", Path(tmp.name)), \
                mock.patch.object(ms, "_fetch_mb_release_tracklist", return_value={
                    "ok": True, "tracks": mb_tracks, "release_title": "Part III", "release_artist": "112",
                    "release_group": RG_A}), \
                mock.patch.object(ms, "_acoustid_multi_file", return_value={}), \
                mock.patch.object(ms, "embedded_identity_map_for_folder", return_value={}), \
                mock.patch.object(ms.composite_workflows, "find_all_items_by_album_id", return_value=album_items), \
                mock.patch.object(ms.composite_workflows, "get_album", return_value={"album": "Part III"}):
            pre = ms._folder_release_preflight(str(folder), REL_A, existing_album_id=7)
        self.assertEqual(pre["audio_count"], 1)
        self.assertLessEqual(pre["source_match_ratio"], 1.0)
        self.assertEqual(pre["source_match_ratio"], 0.0)

    def test_engine_inspection_path_counts_only_folder_files(self):
        # F6: no local mount, so the engine inspects the folder (1 unrelated
        # file); the existing album's 12 matching items must not count.
        titles = [f"Song {i}" for i in range(1, 13)]
        mb_tracks = [{"title": t, "track": i + 1, "disc": 1, "recording_id": f"r{i}"} for i, t in enumerate(titles)]
        album_items = [{"id": i + 1, "title": t, "track": i + 1, "disc": 1, "path": f"/music/112/Part III/{i + 1:02d}.flac",
                        "mb_trackid": "", "length": 0} for i, t in enumerate(titles)]
        inspected = {"ok": True, "audio_files": [
            {"relative_path": "07 Unrelated.flac", "properties": {"title": "Unrelated", "track": 7}}]}
        with mock.patch.object(ms.composite_workflows, "inspect_import_source", return_value=inspected), \
                mock.patch.object(ms, "_fetch_mb_release_tracklist", return_value={
                    "ok": True, "tracks": mb_tracks, "release_title": "Part III", "release_artist": "112",
                    "release_group": RG_A}), \
                mock.patch.object(ms, "_acoustid_multi_file", return_value={}), \
                mock.patch.object(ms.composite_workflows, "find_all_items_by_album_id", return_value=album_items), \
                mock.patch.object(ms.composite_workflows, "get_album", return_value={"album": "Part III"}):
            pre = ms._folder_release_preflight("/not/mounted/112 - Part III", REL_A, existing_album_id=7)
        self.assertEqual(pre["audio_count"], 1)
        self.assertEqual(pre["source_match_ratio"], 0.0)


if __name__ == "__main__":
    unittest.main()
