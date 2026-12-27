"""PR #987 QA question: can Review revalidation (or the ready auto-import
batch) auto-enqueue an album import for a singleton Review row?

No: the row ``singleton_import_service._queue_review`` stores carries no
importable identity. ``_queue_folder_for_manual_review`` moves the album's
``mb_albumid`` to ``rejected_mb_albumid`` and sets ``mb_valid`` False, and the
release group is kept only as ``hint_mb_releasegroupid``, which neither path
reads. These tests build the row through the real queue code and pin that."""
import unittest
from unittest import mock

import app  # noqa: F401  (sets WEB_MANAGER_DATA_DIR and friends)
import backend.import_review_service as irs
import backend.pending_review_store as prs
import backend.singleton_import_service as sis

FILE = "/downloads/loose/01 Song.flac"
ALBUM = {"id": 42, "album": "Owned Album",
         "mb_albumid": "22222222-0000-4000-8000-000000000001",
         "mb_releasegroupid": "33333333-0000-4000-8000-000000000001"}
IDENT = {"artist": "Artist", "title": "Song", "mb_trackid": "44444444-0000-4000-8000-000000000001",
         "release_group_ids": [ALBUM["mb_releasegroupid"]],
         "decision": {"final_action": "review", "identity_status": "verified"}}


def _stored_row(album):
    captured = {}

    def add(path, suggestion, allow_existing=False, evidence=None, origin=None):
        captured.update(path=path, suggestion=suggestion, evidence=evidence)
        return True
    with mock.patch.object(prs, "_library_album_ids_for_folder", return_value=[]), \
         mock.patch.object(prs, "_add_to_pending", add):
        assert sis._queue_review(FILE, "needs a human", IDENT, album=album)
    return captured


class SingletonRowNeverAutoImports(unittest.TestCase):
    def _assert_no_import(self, row):
        self.assertTrue(row["suggestion"]["singleton"]["source_file"])
        no_compare = mock.Mock(side_effect=AssertionError("comparison ran on a singleton row"))
        no_import = mock.Mock(side_effect=AssertionError("auto-import queued for a singleton row"))
        with mock.patch.object(irs, "_load_pending_reviews", return_value=[row]), \
             mock.patch.object(irs, "_candidate_track_comparison_payload", no_compare), \
             mock.patch.object(irs, "_import_review_start_auto_import", no_import), \
             mock.patch.object(irs, "_trusted_stored_review_path", return_value=FILE):
            reval = irs._run_import_review_revalidation(set(), auto_enqueue=True)
            batch = irs._run_import_review_auto_enqueue_ready_batch(limit=5)
        self.assertEqual((reval["queued_count"], reval["failed_count"]), (0, 1))
        self.assertFalse(reval["items"][0]["ok"])
        self.assertIn("Release Group ID", reval["items"][0]["error"])
        self.assertEqual((batch["queued_count"], batch["skipped_count"]), (0, 1))
        no_compare.assert_not_called()
        no_import.assert_not_called()

    def test_attach_row_for_an_owned_album(self):
        row = _stored_row(ALBUM)
        sug = row["suggestion"]
        self.assertEqual(sug["mb_albumid"], "")
        self.assertEqual(sug["rejected_mb_albumid"], ALBUM["mb_albumid"])
        self.assertFalse(sug["mb_valid"])
        self.assertNotIn("mb_releasegroupid", sug)
        self.assertEqual(sug["singleton"]["attach"]["mb_albumid"], ALBUM["mb_albumid"])
        self._assert_no_import(row)

    def test_plain_singleton_row(self):
        self._assert_no_import(_stored_row(None))


if __name__ == "__main__":
    unittest.main()
