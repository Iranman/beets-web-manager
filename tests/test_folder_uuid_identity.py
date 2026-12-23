"""A braced UUID in a folder name is not release-group identity.

"Album (2020) {uuid}" may carry a release ID, a release-group ID, a recording
ID, another tool's ID or a random UUID; the name alone cannot tell them apart.
Only Beets' own album row or embedded MusicBrainz tags may make it a release
group. Without that the folder goes to review, never a "Safe" merge/rename.
"""

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

try:
    from test_album_folder_cleanup import _load_album_cleanup_helpers
except ImportError:  # pragma: no cover
    from tests.test_album_folder_cleanup import _load_album_cleanup_helpers

import backend.cleanup_service as cleanup_service

# Synthetic ids. Which one is "really" a release group is unknowable from the
# folder name; every position must behave the same without corroboration.
RELEASE_GROUP_ID = "e7cf6b26-44f9-3b52-b8f8-bf140d8e85be"
RELEASE_ID = "4a4b4c4d-1111-4222-8333-944455556666"
RANDOM_UUID = "0f0e0d0c-0b0a-4909-8807-060504030201"
STAMPS = {"release_group": RELEASE_GROUP_ID, "release": RELEASE_ID, "random": RANDOM_UUID}


class _NoTagMediaFile:
    """An audio file with no MusicBrainz tags."""

    def __init__(self, path):
        self.album = ""
        self.year = 0
        self.mb_albumid = ""
        self.mb_releasegroupid = ""


class AlbumCleanupFolderStampTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = _load_album_cleanup_helpers()

    def setUp(self):
        mediafile = types.ModuleType("beets.mediafile")
        mediafile.MediaFile = _NoTagMediaFile
        patcher = mock.patch.dict(sys.modules, {"beets.mediafile": mediafile})
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.artist = Path(tmp.name) / "Artist"

    def _folder(self, name, track):
        path = self.artist / name
        path.mkdir(parents=True)
        (path / track).write_bytes(track.encode())
        return path

    def test_uncorroborated_stamp_is_not_identity_in_any_position(self):
        for kind, stamp in STAMPS.items():
            with self.subTest(kind=kind):
                plain = self._folder(f"{kind} Album (2020)", "02 Song.flac")
                stamped = self._folder(f"{kind} Album (2020) {{{stamp}}}", "01 Intro.flac")
                recs = [self.h["_album_cleanup_folder_record"](p, {"folders": {}}) for p in (plain, stamped)]
                self.assertEqual(recs[1]["folder_uuid"], stamp)
                self.assertEqual(recs[1]["effective_rgid"], "")
                self.assertFalse(recs[1]["folder_uuid_verified"])
                issue = self.h["_album_cleanup_build_issue"](self.artist, recs, ["duplicate_album_folders"])
                self.assertFalse(issue["safe"])
                self.assertNotEqual(issue["release_group_id"], stamp)
                self.assertIn("Release Group ID cannot be inferred", issue["blocking_reasons"])

    def test_shared_random_stamp_does_not_join_different_albums(self):
        a = self._folder(f"First Album (2019) {{{RANDOM_UUID}}}", "01 A.flac")
        b = self._folder(f"Second Album (2021) {{{RANDOM_UUID}}}", "01 B.flac")
        recs = [self.h["_album_cleanup_folder_record"](p, {"folders": {}}) for p in (a, b)]
        self.assertEqual({r["effective_rgid"] for r in recs}, {""})
        issue = self.h["_album_cleanup_build_issue"](self.artist, recs, ["same_release_group_id"])
        self.assertFalse(issue["safe"])
        self.assertEqual(issue["release_group_id"], "")

    def test_stamp_corroborated_by_beets_is_identity(self):
        stamped = self._folder(f"Album (2020) {{{RELEASE_GROUP_ID}}}", "01 Intro.flac")
        db_index = {"folders": {str(stamped.resolve(strict=False)): {"albums": [
            {"mb_releasegroupid": RELEASE_GROUP_ID, "mb_albumid": RELEASE_ID, "album": "Album", "year": 2020},
        ]}}}
        rec = self.h["_album_cleanup_folder_record"](stamped, db_index)
        self.assertEqual(rec["effective_rgid"], RELEASE_GROUP_ID)
        self.assertTrue(rec["folder_uuid_verified"])
        plain = self._folder("Album (2020)", "02 Song.flac")
        other = self.h["_album_cleanup_folder_record"](plain, {"folders": {}})
        issue = self.h["_album_cleanup_build_issue"](self.artist, [other, rec], ["duplicate_album_folders"])
        self.assertEqual(issue["release_group_id"], RELEASE_GROUP_ID)
        self.assertTrue(issue["safe"])

    def test_release_id_stamp_known_to_beets_is_not_identity(self):
        stamped = self._folder(f"Album (2020) {{{RELEASE_ID}}}", "01 Intro.flac")
        db_index = {"folders": {str(stamped.resolve(strict=False)): {"albums": [
            {"mb_releasegroupid": "", "mb_albumid": RELEASE_ID, "album": "Album", "year": 2020},
        ]}}}
        rec = self.h["_album_cleanup_folder_record"](stamped, db_index)
        self.assertEqual(rec["effective_rgid"], "")
        self.assertTrue(rec["release_id_stamp"])


class FolderPlaceholderReviewStampTests(unittest.TestCase):
    def _review(self, source_name, target_name, known_rgid=""):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / source_name
            source.mkdir()
            target = Path(tmp) / target_name
            with mock.patch.object(cleanup_service, "_folder_cleanup_db_items", return_value=[]), \
                    mock.patch.object(cleanup_service, "_folder_cleanup_known_release_group_id",
                                      return_value=known_rgid):
                return cleanup_service._folder_cleanup_review_for(source, target)

    def test_folder_name_uuid_is_not_reported_as_release_group(self):
        for kind, stamp in STAMPS.items():
            with self.subTest(kind=kind):
                review = self._review(f"Album {{Album MbId}} {{{stamp}}}", f"Album {{{stamp}}}")
                self.assertEqual(review["release_group_id"], "")
                self.assertIsNone(review["source_folder_rgid"])
                self.assertIsNone(review["target_folder_rgid"])
                self.assertEqual(review["source_release_group_id"], "")
                self.assertEqual(review["target_folder_uuid"], stamp)

    def test_folder_name_uuid_matching_beets_rgid_is_reported(self):
        review = self._review("Album {Album MbId}", f"Album {{{RELEASE_GROUP_ID}}}", RELEASE_GROUP_ID)
        self.assertEqual(review["release_group_id"], RELEASE_GROUP_ID)
        self.assertEqual(review["target_folder_rgid"], RELEASE_GROUP_ID)

    def test_folder_name_uuid_disagreeing_with_beets_is_not_reported(self):
        review = self._review("Album {Album MbId}", f"Album {{{RANDOM_UUID}}}", RELEASE_GROUP_ID)
        self.assertEqual(review["release_group_id"], RELEASE_GROUP_ID)
        self.assertIsNone(review["target_folder_rgid"])
        self.assertEqual(review["target_folder_uuid"], RANDOM_UUID)


if __name__ == "__main__":
    unittest.main()
