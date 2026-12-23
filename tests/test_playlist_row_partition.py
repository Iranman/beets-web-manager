"""Playlist rows agree with the header: every entry appears once, in order, in one tab.

Regression for "Baby Makin" (60/60 matched, Available showed 35 rows, Failed/Review 3):
a matched track with a stale failed/staged pipeline state was dropped from Available,
and the Failed tab listed raw manifest states for tracks Beets already has.
"""
import unittest
from unittest import mock

import backend.playlist_service as ps


def _t(title, artist="Artist"):
    return {"artist": artist, "title": title}


# Playlist order with an intentional repeat ("Body Party" twice).
TRACKS = [_t("One"), _t("Two"), _t("Three"), _t("Body Party"), _t("Gone"),
          _t("Staged"), _t("Broken"), _t("Body Party")]
IN_LIBRARY = {"One", "Two", "Three", "Body Party"}
STATES = {
    # Stale history for tracks Beets now has.
    "s1": {**_t("Body Party"), "status": "failed", "failure_reason": "no source"},
    "s2": {**_t("Two"), "status": "downloaded", "staged_path": "/downloads/two.flac"},
    # Real states for tracks Beets lacks.
    "s3": {**_t("Staged"), "status": "downloaded", "staged_path": "/downloads/staged.flac"},
    "s4": {**_t("Broken"), "status": "failed", "failure_reason": "no source"},
    # A failed state for a track no longer in the playlist.
    "s5": {**_t("Dropped"), "status": "failed", "failure_reason": "old"},
}


def _match(track, _index, verify_acoustid=False):
    payload = {"artist": track["artist"], "title": track["title"]}
    if track["title"] in IN_LIBRARY:
        return payload, {"id": 1, "artist": track["artist"], "title": track["title"], "path": "/music/x.flac"}
    return payload, None


class PlaylistRowPartitionTests(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(ps, "_playlist_library_index", return_value={}),
            mock.patch.object(ps, "_playlist_desired_reference_tracks", return_value=(list(TRACKS), "manifest")),
            mock.patch.object(ps, "_playlist_manifest_track_states", return_value=dict(STATES)),
            mock.patch.object(ps, "_playlist_match_reference_track", side_effect=_match),
            mock.patch.object(ps, "_playlist_status_id", side_effect=lambda row: f"{row.get('artist')}|{row.get('title')}"),
            mock.patch.object(ps, "_playlist_manifest_match_keys",
                              side_effect=lambda row: {(row.get("artist"), row.get("title"))}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_every_entry_once_in_order_and_totals_add_up(self):
        groups = ps._playlist_partition_rows("Mix")
        titles = {name: [row["title"] for row in rows] for name, rows in groups.items()}
        self.assertEqual(titles, {
            "available": ["One", "Two", "Three", "Body Party", "Body Party"],
            "missing": ["Gone"],
            "waiting": ["Staged"],
            "failed": ["Broken"],
        })
        self.assertEqual(sum(len(rows) for rows in groups.values()), len(TRACKS))

    def test_available_rows_do_not_carry_stale_failure(self):
        available = ps._playlist_partition_rows("Mix")["available"]
        body = [row for row in available if row["title"] == "Body Party"]
        self.assertEqual([(row["pipeline_status"], row["failure_reason"]) for row in body],
                         [("available", ""), ("available", "")])

    def test_page_returns_exact_totals_and_pages_in_order(self):
        page, has_more, totals = ps._playlist_matched_rows_page("Mix", "available", 0, 3)
        self.assertEqual([row["title"] for row in page], ["One", "Two", "Three"])
        self.assertTrue(has_more)
        self.assertEqual(totals, {"available": 5, "missing": 1, "waiting": 1, "failed": 1})
        page, has_more, _ = ps._playlist_matched_rows_page("Mix", "available", 3, 3)
        self.assertEqual([row["title"] for row in page], ["Body Party", "Body Party"])
        self.assertFalse(has_more)
        page, _, _ = ps._playlist_matched_rows_page("Mix", "failed", 0, 100)
        self.assertEqual([row["title"] for row in page], ["Broken"])


class PlaylistSummaryStaleStateTests(unittest.TestCase):
    def test_fully_matched_summary_drops_stale_failed_and_waiting_counts(self):
        manifest = {
            "desired_tracks": [_t("One"), _t("Two")],
            "matched_count": 2, "missing_count": 0,
            "track_states": {"a": {**_t("One"), "status": "failed"},
                             "b": {**_t("Two"), "status": "downloaded"}},
        }
        with mock.patch.object(ps, "_playlist_read_manifest", return_value=manifest), \
                mock.patch.object(ps, "_playlist_latest_job_state_summary", return_value={}), \
                mock.patch.object(ps, "_playlist_existing_key", return_value=""):
            payload = ps._playlist_detail_summary_payload("Mix")
        self.assertEqual((payload["available"], payload["missing_count"], payload["total"]), (2, 0, 2))
        self.assertEqual((payload["counts"]["failed"], payload["counts"]["downloaded"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
