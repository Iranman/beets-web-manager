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

    def test_page_slices_the_partition_in_order(self):
        groups = ps._playlist_partition_rows("Mix")
        page, has_more = ps._playlist_page_slice(groups["available"], 0, 3)
        self.assertEqual([row["title"] for row in page], ["One", "Two", "Three"])
        self.assertTrue(has_more)
        page, has_more = ps._playlist_page_slice(groups["available"], 3, 3)
        self.assertEqual([row["title"] for row in page], ["Body Party", "Body Party"])
        self.assertFalse(has_more)

    def test_partly_matched_summary_counts_agree_with_group_totals(self):
        # Stale states: "Body Party" (now in Beets, failed), "Two" (now in Beets, staged),
        # "Dropped" (no longer in the playlist, failed). Real: "Staged" waiting, "Broken" failed.
        manifest = {
            "desired_tracks": list(TRACKS), "matched_count": 3, "missing_count": 5,
            "track_states": dict(STATES), "removed_tracks": [_t("Dropped")],
        }
        with mock.patch.object(ps, "_playlist_read_manifest", return_value=manifest), \
                mock.patch.object(ps, "_playlist_latest_job_state_summary", return_value={}), \
                mock.patch.object(ps, "_playlist_existing_key", return_value=""), \
                mock.patch.object(ps, "_playlist_apply_tombstones", side_effect=lambda _n, tracks, *_a: tracks):
            payload = ps._playlist_detail_summary_payload("Mix")
        totals = payload["group_totals"]
        self.assertEqual(totals, {"available": 5, "missing": 1, "waiting": 1, "failed": 1})
        self.assertEqual(sum(totals.values()), payload["total"])
        self.assertEqual((payload["available"], payload["missing_count"]), (5, 3))
        counts = payload["counts"]
        # What the Workbench panel and Playlists header read: equal to the tabs.
        self.assertEqual(counts["failed"] + counts["review_required"], totals["failed"])
        self.assertEqual(counts["downloaded"] + counts["waiting_import"] + counts["importing"], totals["waiting"])
        self.assertEqual(counts["available"] + counts["imported"] + counts["plex_synced"], totals["available"])
        self.assertEqual(counts["removed"], 1)

    def test_list_summary_ignores_states_for_tracks_not_in_playlist(self):
        manifest = {"desired_tracks": [_t("Broken"), _t("One")], "matched_count": 1, "missing_count": 1,
                    "track_states": dict(STATES)}
        with mock.patch.object(ps, "_playlist_apply_tombstones", side_effect=lambda _n, tracks, *_a: tracks):
            counts = ps._playlist_manifest_state_counts(manifest, manifest["desired_tracks"])
        self.assertEqual((counts["failed"], counts["downloaded"]), (1, 0))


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
                mock.patch.object(ps, "_playlist_existing_key", return_value=""), \
                mock.patch.object(ps, "_playlist_partition_rows", return_value={
                    "available": [dict(_t("One"), pipeline_status="available"),
                                  dict(_t("Two"), pipeline_status="available")],
                    "missing": [], "waiting": [], "failed": []}):
            payload = ps._playlist_detail_summary_payload("Mix")
        self.assertEqual((payload["available"], payload["missing_count"], payload["total"]), (2, 0, 2))
        self.assertEqual((payload["counts"]["failed"], payload["counts"]["downloaded"]), (0, 0))


class PlaylistStateLookupCostTests(unittest.TestCase):
    """QA #912 B1: resolving each track's state must not rescan every state."""

    def test_partition_is_linear_in_tracks_plus_states(self):
        n = 1000
        tracks = [_t(f"Song {i}", artist=f"Artist {i}") for i in range(n)]
        # Stored under other keys, so every lookup takes the match-key fallback.
        states = {f"k{i}": {**_t(f"Song {i}", artist=f"Artist {i}"), "status": "failed"} for i in range(n)}
        real_keys = ps._playlist_manifest_match_keys
        calls = []

        def counting_keys(row):
            calls.append(1)
            return real_keys(row)

        with mock.patch.object(ps, "_playlist_library_index", return_value={}), \
                mock.patch.object(ps, "_playlist_desired_reference_tracks", return_value=(tracks, "manifest")), \
                mock.patch.object(ps, "_playlist_manifest_track_states", return_value=states), \
                mock.patch.object(ps, "_playlist_match_reference_track",
                                  side_effect=lambda t, _i, verify_acoustid=False: (dict(t), None)), \
                mock.patch.object(ps, "_playlist_manifest_match_keys", side_effect=counting_keys):
            groups = ps._playlist_partition_rows("Mix")
        self.assertEqual(len(groups["failed"]), n)
        self.assertLessEqual(len(calls), 2 * n)  # was n * n

    def test_resolver_matches_the_per_track_lookup(self):
        states = {
            "direct": {**_t("Direct"), "status": "failed"},
            "first": {**_t("Shared"), "status": "downloaded", "staged_path": "/dl/a.flac"},
            "second": {**_t("Shared"), "status": "failed"},
            "junk": "not a row",
        }
        resolve = ps._playlist_state_resolver(states)
        for track in (_t("Direct"), _t("shared"), {"artist": "artist", "title": "SHARED"}, _t("Nobody")):
            with self.subTest(track=track):
                self.assertEqual(resolve(track), ps._playlist_state_for_track("Mix", track, states))


if __name__ == "__main__":
    unittest.main()
