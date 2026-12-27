"""The Playlists list counts library presence, exactly like the opened playlist.

Production F1 (v0.20.0): the list said "Baby Makin 60/60 in Beets · All good" and
"100% of playlist tracks in Beets" while the opened playlist said 35 matched / 25
missing. The list trusted the manifest's matched_count and its plex_synced/imported
states; Ciara "Body Party" was plex_synced but not in Beets.
"""
import unittest
from unittest import mock

import backend.playlist_service as ps


def _t(title, artist="Artist", **extra):
    return {"artist": artist, "title": title, **extra}


IN_LIBRARY = {"One", "Two", "Three"}


def _match(track, _index, verify_acoustid=False):
    payload = {"artist": track["artist"], "title": track["title"]}
    if track["title"] in IN_LIBRARY:
        return payload, {"id": 1, "artist": track["artist"], "title": track["title"], "path": "/music/x.flac"}
    return payload, None


BABY_MAKIN = {
    "desired_tracks": [_t("One"), _t("Two"), _t("Body Party", artist="Ciara"), _t("Three"), _t("Gone")],
    # Stale: the last run claimed everything matched.
    "matched_count": 5, "missing_count": 0,
    "track_states": {
        "a": _t("One", status="plex_synced"),
        "b": _t("Two", status="imported"),
        "c": _t("Body Party", artist="Ciara", status="plex_synced"),  # Beets lacks it
        "d": _t("Gone", status="imported"),                           # Beets lacks it
        # Orphans: states for tracks no longer in the playlist.
        "x": _t("Dropped", status="failed", failure_reason="no source"),
        "y": _t("Old", status="downloaded", staged_path="/downloads/old.flac"),
    },
}
WAITING = {
    "desired_tracks": [_t("One"), _t("Staged"), _t("Broken")],
    "matched_count": 3, "missing_count": 0,
    "track_states": {
        "s": _t("Staged", status="downloaded", staged_path="/downloads/s.flac"),
        "b": _t("Broken", status="failed", failure_reason="no source"),
    },
}
MANIFESTS = {"Baby Makin": BABY_MAKIN, "Waiting": WAITING}


class PlaylistListSummaryLiveTests(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(ps, "_playlist_library_index", return_value={}),
            mock.patch.object(ps, "_playlist_match_reference_track", side_effect=_match),
            mock.patch.object(ps, "_playlist_read_manifest", side_effect=lambda name, **_k: dict(MANIFESTS[name])),
            mock.patch.object(ps, "_playlist_write_manifest"),
            mock.patch.object(ps, "_playlist_apply_tombstones", side_effect=lambda _n, tracks, *_a: tracks),
            mock.patch.object(ps, "_playlist_latest_job_state_summary", return_value={}),
            mock.patch.object(ps, "_playlist_existing_key", return_value=""),
            mock.patch.object(ps, "_playlist_manifest_exists_no_create", return_value=False),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _list(self, name):
        # What GET /api/playlists computes for one row.
        return ps._playlist_m3u_summary(name, None, [], dict(MANIFESTS[name]))

    def test_plex_synced_track_beets_lacks_is_missing(self):
        summary = self._list("Baby Makin")
        self.assertEqual((summary["tracks"], summary["available"], summary["missing"]), (5, 3, 2))

    def test_stale_matched_count_is_ignored(self):
        summary = ps._playlist_manifest_list_summary("Waiting", dict(WAITING))
        self.assertEqual((summary["available"], summary["missing"]), (1, 2))
        self.assertEqual((summary["downloaded"], summary["failed"]), (1, 1))

    def test_orphan_states_are_not_counted(self):
        summary = self._list("Baby Makin")
        self.assertEqual((summary["failed"], summary["downloaded"]), (0, 0))
        # Only the tracks Beets has count as imported/plex_synced.
        self.assertEqual((summary["imported"], summary["plex_synced_count"]), (2, 1))

    def test_list_and_detail_agree_for_every_playlist(self):
        for name in MANIFESTS:
            with self.subTest(name):
                listed = self._list(name)
                detail = ps._playlist_detail_summary_payload(name)
                totals = detail["group_totals"]
                self.assertEqual(listed["available"], detail["available"])
                self.assertEqual(listed["missing"], detail["missing_count"])
                self.assertEqual(listed["tracks"], detail["total"])
                self.assertEqual(listed["available"], totals["available"])
                self.assertEqual(listed["missing"], totals["missing"] + totals["waiting"] + totals["failed"])

    def test_beets_unavailable_falls_back_to_manifest_record(self):
        with mock.patch.object(ps, "_playlist_library_index", side_effect=RuntimeError("beets down")):
            summary = ps._playlist_manifest_list_summary("Waiting", dict(WAITING))
        self.assertEqual((summary["available"], summary["missing"]), (3, 0))


if __name__ == "__main__":
    unittest.main()
