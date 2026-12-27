"""The paged playlist rows agree with the tab counts and with live pipeline state.

Ported from #959 onto #912's partition (``_playlist_partition_rows``): every
playlist entry sits in exactly one of available/missing/waiting/failed, the
tabs (``group_totals``, which the UI reads) add up to the header total, and
the summary in every rows response is cut from the same pass.

Production "Baby Makin": the summary said Available 60 / Missing 0 from stored
manifest counts while only 35 of the 60 desired tracks are in Beets.
"""
import unittest
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.playlist_service as ps
import routes_playlist

GROUPS = ("available", "missing", "waiting", "failed")


def _track(i):
    return {"artist": "Artist", "title": f"Song {i:02d}"}


class _World(unittest.TestCase):
    def build(self, desired, owned, states, matched_count, missing_count):
        self.desired = desired
        self.states = states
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
        self.mocks = {}
        for p in patches:
            self.mocks[p.attribute] = p.start()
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
            # Every rows response carries the same totals, and its summary agrees with them.
            summary = payload["summary"]
            self.assertEqual(payload["group_totals"], expected, group)
            self.assertEqual(summary["group_totals"], expected, group)
            self.assertEqual(summary["available"], expected["available"], group)
            self.assertEqual(summary["missing_count"],
                             expected["missing"] + expected["waiting"] + expected["failed"], group)
            self.assertEqual(summary["total"], sum(expected.values()), group)
            counts = summary["counts"]
            self.assertEqual(counts["downloaded"] + counts["waiting_import"] + counts["importing"],
                             expected["waiting"], group)
            self.assertEqual(counts["failed"] + counts["review_required"], expected["failed"], group)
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

    def test_tabs_equal_rows_and_no_row_is_lost(self):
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

    def test_tabs_equal_rows(self):
        self.assert_consistent({"available": 10, "missing": 5, "waiting": 3, "failed": 2})


class LiveStateMovesEntriesTests(_World):
    """The group of an entry Beets lacks follows its current pipeline state."""

    def setUp(self):
        self.build([_track(i) for i in range(6)], {"Song 00", "Song 01"}, {}, 2, 4)

    def test_waiting_and_failed_states_move_entries(self):
        self.assert_consistent({"available": 2, "missing": 4, "waiting": 0, "failed": 0})
        self.states["a"] = {"artist": "Artist", "title": "Song 02", "status": "waiting_import",
                            "staged_path": "/d/02"}
        self.states["b"] = {"artist": "Artist", "title": "Song 03", "status": "failed",
                            "failure_reason": "no source"}
        # A failed state for a track Beets has does not move it out of Available.
        self.states["c"] = {"artist": "Artist", "title": "Song 00", "status": "failed",
                            "failure_reason": "old"}
        seen = self.assert_consistent({"available": 2, "missing": 2, "waiting": 1, "failed": 1})
        self.assertEqual((seen["Song 02"], seen["Song 03"], seen["Song 00"]),
                         (["waiting"], ["failed"], ["available"]))
        self.states["a"].update(status="failed", staged_path="", failure_reason="import failed")
        seen = self.assert_consistent({"available": 2, "missing": 2, "waiting": 0, "failed": 2})
        self.assertEqual(seen["Song 02"], ["failed"])


class OrphanStatesTests(_World):
    """States for tracks not in the playlist are not playlist entries (#959 QA finding)."""

    def setUp(self):
        states = {
            "o1": {"artist": "Other", "title": "Gone Waiting", "status": "waiting_import",
                   "staged_path": "/d/gone"},
            "o2": {"artist": "Other", "title": "Gone Failed", "status": "failed", "failure_reason": "x"},
            "o3": {"artist": "Other", "title": "Gone Review", "status": "review_required"},
            "w": {"artist": "Artist", "title": "Song 03", "status": "downloaded", "staged_path": "/d/03"},
        }
        self.build([_track(i) for i in range(5)], {"Song 00", "Song 01"}, states, 2, 3)

    def test_orphans_do_not_inflate_counts_or_rows(self):
        seen = self.assert_consistent({"available": 2, "missing": 2, "waiting": 1, "failed": 0})
        self.assertFalse({"Gone Waiting", "Gone Failed", "Gone Review"} & set(seen))
        self.assertEqual(self.page("failed")["summary"]["missing_count"], 3)


class DuplicateStatesTests(_World):
    """Two states resolving to one desired entry still list that entry once (#959 QA finding)."""

    def setUp(self):
        track = _track(1)
        states = {
            ps._playlist_status_id(track): {**track, "status": "waiting_import", "staged_path": "/d/a"},
            "by-key": {"artist": "artist", "title": "SONG 01", "status": "failed", "failure_reason": "x"},
        }
        self.build([_track(0), track], {"Song 00"}, states, 1, 1)

    def test_entry_listed_once_by_its_direct_state(self):
        seen = self.assert_consistent({"available": 1, "missing": 0, "waiting": 1, "failed": 0})
        self.assertEqual(seen["Song 01"], ["waiting"])


class OnePassPerRequestTests(_World):
    """Perf guard: one rows request builds the library index, state map and partition once."""

    def setUp(self):
        self.build([_track(i) for i in range(10)], {"Song 00"},
                   {"w": {"artist": "Artist", "title": "Song 02", "status": "downloaded"}}, 1, 9)

    def test_state_map_built_once_per_request(self):
        for group in GROUPS + ("removed", "pending_plex"):
            with self.subTest(group=group), \
                    mock.patch.object(ps, "_playlist_state_resolver", wraps=ps._playlist_state_resolver) as resolver, \
                    mock.patch.object(ps, "_playlist_partition_rows", wraps=ps._playlist_partition_rows) as partition, \
                    mock.patch.object(ps, "_playlist_manifest_track_states",
                                      wraps=ps._playlist_manifest_track_states) as states:
                self.mocks["_playlist_library_index"].reset_mock()
                routes_patch = mock.patch.object(routes_playlist, "_playlist_partition_rows", partition)
                with routes_patch:
                    self.page(group)
                self.assertEqual(resolver.call_count, 1)
                self.assertEqual(partition.call_count, 1)
                self.assertEqual(states.call_count, 1)
                self.assertEqual(self.mocks["_playlist_library_index"].call_count, 1)

    def test_raw_state_groups_are_not_served_from_track_states(self):
        with self.assertRaises(ValueError):
            ps._playlist_state_rows_page("Mix", "failed", 0, 10)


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
