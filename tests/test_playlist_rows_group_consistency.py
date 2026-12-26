"""The paged playlist rows agree with the tab badges and never hide a row.

Production "Baby Makin": the summary said Available 60 / Missing 0 from stored
manifest counts while only 35 of the 60 desired tracks are in Beets, so the
Available tab returned 35 rows and the other 25 appeared under no count.

The badges are computed the way frontend/src/views/Playlists.tsx does for a
partially loaded (rows mode) playlist:
  Available = available
  Waiting   = counts.downloaded + counts.waiting_import
  Failed    = counts.failed + counts.review_required
  Missing   = max(0, missing_count - Waiting - Failed)
"""
import unittest
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.playlist_service as ps
import routes_playlist

GROUPS = ("available", "missing", "waiting", "failed")


def _track(i):
    return {"artist": "Artist", "title": f"Song {i:02d}"}


def badges(summary):
    counts = summary.get("counts") or {}
    waiting = counts.get("downloaded", 0) + counts.get("waiting_import", 0)
    failed = counts.get("failed", 0) + counts.get("review_required", 0)
    return {
        "available": summary["available"],
        "missing": max(0, summary["missing_count"] - waiting - failed),
        "waiting": waiting,
        "failed": failed,
    }


class _World(unittest.TestCase):
    def build(self, desired, owned, states, matched_count, missing_count):
        self.desired = desired
        manifest = {"desired_tracks": desired, "track_states": states,
                    "matched_count": matched_count, "missing_count": missing_count}

        def match(track, _index, verify_acoustid=False):
            payload = {"artist": track.get("artist"), "title": track.get("title")}
            if track.get("title") in owned:
                return payload, {"id": hash(track["title"]) & 0xffff, **payload,
                                 "path": f"/music/{track['title']}.flac"}
            return payload, None

        patches = [
            mock.patch.object(ps, "_playlist_library_index", return_value={}),
            mock.patch.object(ps, "_playlist_match_reference_track", side_effect=match),
            mock.patch.object(ps, "_playlist_desired_reference_tracks", return_value=(desired, "manifest")),
            mock.patch.object(ps, "_playlist_read_manifest", return_value=manifest),
            mock.patch.object(ps, "_playlist_latest_job_state_summary", return_value={}),
            mock.patch.object(ps, "_playlist_existing_key", return_value=""),
            mock.patch.object(ps, "_playlist_manifest_exists_no_create", return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def page(self, group, offset=0, limit=20):
        url = f"/api/playlists/Mix/tracks?mode=rows&group={group}&offset={offset}&limit={limit}"
        with app_module.app.test_request_context(url):
            return routes_playlist._playlist_rows_page_payload("Mix")

    def all_rows(self, group):
        rows, offset = [], 0
        while True:
            payload = self.page(group, offset)
            rows += payload["rows"]
            offset += payload["limit"]
            if not payload["has_more"]:
                return rows, payload

    def assert_consistent(self, expected):
        seen = {}
        for group in GROUPS:
            rows, payload = self.all_rows(group)
            self.assertEqual(len(rows), expected[group], group)
            self.assertEqual(payload["known_total"], len(rows), group)
            # Every rows-mode response carries badges equal to every group's rows.
            self.assertEqual(badges(payload["summary"]), expected, f"badges from group={group}")
            for row in rows:
                seen.setdefault(row["title"], []).append(group)
        for track in self.desired:
            self.assertEqual(len(seen.get(track["title"], [])), 1,
                             f"{track['title']} in groups {seen.get(track['title'])}")
        return seen


class StaleOwnedStatesTests(_World):
    """60 owned (25 with stale failure/staged/download state), 1 waiting, 1 failed, 8 missing."""

    def setUp(self):
        owned = {f"Song {i:02d}" for i in range(60)}
        states = {}
        for i in range(25):
            states[f"o{i}"] = {"artist": "Artist", "title": f"Song {i:02d}",
                               "status": "failed" if i % 2 else "downloaded",
                               "failure_reason": "old timeout" if i % 2 else "",
                               "staged_path": "" if i % 2 else f"/downloads/{i}.flac"}
        states["w"] = {"artist": "Artist", "title": "Song 65", "status": "waiting_import",
                       "staged_path": "/downloads/65.flac"}
        states["f"] = {"artist": "Artist", "title": "Song 66", "status": "failed",
                       "failure_reason": "no source"}
        self.build([_track(i) for i in range(70)], owned, states, 70, 0)

    def test_available_pages_return_every_owned_row(self):
        rows, payload = self.all_rows("available")
        self.assertEqual(len(rows), 60)
        self.assertEqual(payload["known_total"], 60)

    def test_badges_equal_rows_and_no_row_is_lost(self):
        seen = self.assert_consistent({"available": 60, "missing": 8, "waiting": 1, "failed": 1})
        self.assertEqual(seen["Song 65"], ["waiting"])
        self.assertEqual(seen["Song 66"], ["failed"])


class FreshPipelineTests(_World):
    """10 owned, 3 waiting, 2 failed/review, 5 missing; stored counts are current."""

    def setUp(self):
        owned = {f"Song {i:02d}" for i in range(10)}
        states = {
            "w0": {"artist": "Artist", "title": "Song 10", "status": "downloaded", "staged_path": "/d/10"},
            "w1": {"artist": "Artist", "title": "Song 11", "status": "waiting_import", "staged_path": "/d/11"},
            "w2": {"artist": "Artist", "title": "Song 12", "status": "importing"},
            "f0": {"artist": "Artist", "title": "Song 13", "status": "failed", "failure_reason": "x"},
            "f1": {"artist": "Artist", "title": "Song 14", "status": "review_required"},
        }
        self.build([_track(i) for i in range(20)], owned, states, 10, 10)

    def test_badges_equal_rows(self):
        self.assert_consistent({"available": 10, "missing": 5, "waiting": 3, "failed": 2})


class StateLookupScalesTests(_World):
    """Only some tracks have states: lookups must not rescan every state per track."""

    def setUp(self):
        owned = {f"Song {i:04d}" for i in range(0, 1000, 2)}
        desired = [{"artist": "Artist", "title": f"Song {i:04d}"} for i in range(1000)]
        states = {f"s{i}": {"artist": "Artist", "title": f"Song {i:04d}", "status": "plex_synced"}
                  for i in range(0, 1000, 2)}
        self.build(desired, owned, states, 1000, 0)

    def test_match_keys_computed_linearly(self):
        real = ps._playlist_manifest_match_keys
        with mock.patch.object(ps, "_playlist_manifest_match_keys", side_effect=real) as keys:
            payload = self.page("missing")
        self.assertEqual(payload["known_total"], 500)
        # O(tracks + states); the old per-track scan made ~250,000 calls here.
        self.assertLess(keys.call_count, 5 * 1500)


if __name__ == "__main__":
    unittest.main()
