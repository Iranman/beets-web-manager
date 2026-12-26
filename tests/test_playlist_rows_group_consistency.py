"""The paged playlist rows agree with the summary counts and never hide a row.

Production "Baby Makin": the summary said Available 60 / Missing 0 from stored
manifest counts while only 35 of the 60 desired tracks are in Beets, so the
Available tab returned 35 rows and the other 25 appeared under no count.
"""
import unittest
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.playlist_service as ps
import routes_playlist

GROUPS = ("available", "missing", "waiting", "failed")


def _track(i):
    return {"artist": "Artist", "title": f"Song {i:02d}"}


class PlaylistRowsGroupConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.desired = [_track(i) for i in range(70)]
        owned = {f"Song {i:02d}" for i in range(60)}          # 60 in Beets
        states = {}
        for i in range(25):                                    # 25 owned, stale state
            states[f"o{i}"] = {"artist": "Artist", "title": f"Song {i:02d}",
                               "status": "failed" if i % 2 else "downloaded",
                               "failure_reason": "old timeout" if i % 2 else "",
                               "staged_path": "" if i % 2 else f"/downloads/{i}.flac"}
        states["w"] = {"artist": "Artist", "title": "Song 65", "status": "waiting_import",
                       "staged_path": "/downloads/65.flac"}
        states["f"] = {"artist": "Artist", "title": "Song 66", "status": "failed",
                       "failure_reason": "no source"}
        self.manifest = {"desired_tracks": self.desired, "track_states": states,
                         # stale snapshot, like production
                         "matched_count": 70, "missing_count": 0}

        def match(track, _index, verify_acoustid=False):
            payload = {"artist": track.get("artist"), "title": track.get("title")}
            if track.get("title") in owned:
                return payload, {"id": int(track["title"][-2:]) + 1, **payload,
                                 "path": f"/music/{track['title']}.flac"}
            return payload, None

        patches = [
            mock.patch.object(ps, "_playlist_library_index", return_value={}),
            mock.patch.object(ps, "_playlist_match_reference_track", side_effect=match),
            mock.patch.object(ps, "_playlist_desired_reference_tracks", return_value=(self.desired, "manifest")),
            mock.patch.object(ps, "_playlist_read_manifest", return_value=self.manifest),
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

    def test_available_pages_return_every_owned_row(self):
        rows, payload = self.all_rows("available")
        self.assertEqual(len(rows), 60)
        self.assertEqual(payload["known_total"], 60)
        self.assertEqual(payload["summary"]["available"], 60)

    def test_summary_counts_equal_group_rows_and_no_row_is_lost(self):
        seen = {}
        for group in GROUPS:
            rows, payload = self.all_rows(group)
            self.assertEqual(payload["known_total"], len(rows), group)
            for row in rows:
                seen.setdefault(row["title"], []).append(group)
        _rows, missing = self.all_rows("missing")
        self.assertEqual(missing["summary"]["available"], 60)
        self.assertEqual(missing["summary"]["missing_count"], 8)   # 70 - 60 - waiting - failed
        for track in self.desired:
            self.assertEqual(len(seen.get(track["title"], [])), 1,
                             f"{track['title']} in groups {seen.get(track['title'])}")
        self.assertEqual(seen["Song 65"], ["waiting"])
        self.assertEqual(seen["Song 66"], ["failed"])


if __name__ == "__main__":
    unittest.main()
