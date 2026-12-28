"""Lidarr/Plex reconciliation after consolidation moves (backend.library_reconcile).

Every provider answer is faked at urllib.request.urlopen, so the calls run
through provider_boundary.opened. No real Lidarr or Plex, no real keys.
Covers success, provider down, auth failure, rate limiting, bad data,
command timeout, and the Plex partial scan + read-back.
"""

import io
import json
import socket
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family / test env in order
import backend.app_runtime as app_runtime
import backend.plex_service as plex_service
import backend.library_reconcile as rec

A1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
A2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


class _Resp(io.BytesIO):
    status = 200

    def __init__(self, body):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.headers = {"Content-Type": "application/json"}


def http_error(code, url="http://127.0.0.1/x"):
    return urllib.error.HTTPError(url, code, "err", {}, io.BytesIO(b"{}"))


def artist(aid, mbid, files, tracks, path):
    return {"id": aid, "foreignArtistId": mbid, "artistName": f"Artist {aid}", "path": path,
            "statistics": {"trackFileCount": files, "trackCount": tracks, "sizeOnDisk": 10}}


class Router:
    """Fake urlopen: answers by (method, path); a callable answer gets the request."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        method = req.get_method()
        self.calls.append((method, u.path, urllib.parse.parse_qs(u.query), req.data))
        answer = self.routes.get((method, u.path))
        if answer is None:
            raise http_error(404, req.full_url)
        if callable(answer):
            answer = answer(req)
        if isinstance(answer, BaseException):
            raise answer
        return _Resp(answer)


class _Base(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.dict("os.environ", {"PROVIDER_MAX_ATTEMPTS": "1"}),
                  mock.patch.object(app_runtime, "LIDARR_URL", "http://127.0.0.1:8686"),
                  mock.patch.object(app_runtime, "LIDARR_KEY", "unit-test-key-not-real"),
                  mock.patch.object(app_runtime, "MUSIC_ROOT", "/music")):
            p.start()
            self.addCleanup(p.stop)

    def route(self, routes):
        router = Router(routes)
        p = mock.patch.object(urllib.request, "urlopen", side_effect=router)
        p.start()
        self.addCleanup(p.stop)
        return router


class PathTests(_Base):
    def test_rebase(self):
        self.assertEqual(rec.rebase("/music/X (m)/A/1.flac", "/music", "/data/media/music"),
                         "/data/media/music/X (m)/A/1.flac")
        self.assertEqual(rec.rebase("/musicx/a", "/music", "/d"), "")
        self.assertEqual(rec.rebase("/music", "/music/", "/d"), "/d")
        self.assertEqual(rec.rebase("", "/music", "/d"), "")
        # Linux names may hold backslashes and trailing spaces: kept as is.
        self.assertEqual(rec.rebase("/music/A\\B /x.flac", "/music", "/d"), "/d/A\\B /x.flac")

    def test_relative_lidarr_root_is_refused(self):
        with mock.patch.dict("os.environ", {"LIDARR_MUSIC_ROOT": "data/media/music"}):
            self.assertEqual(rec.lidarr_music_root(), ("", "LIDARR_MUSIC_ROOT must be an absolute path"))

    def test_lidarr_root_from_env_wins(self):
        with mock.patch.dict("os.environ", {"LIDARR_MUSIC_ROOT": "/data/media/music/"}):
            self.assertEqual(rec.lidarr_music_root(), ("/data/media/music", "LIDARR_MUSIC_ROOT"))
        self.assertEqual(rec.to_lidarr_path("/music/X/A", "/data/media/music"), "/data/media/music/X/A")
        self.assertEqual(rec.from_lidarr_path("/data/media/music/X", "/data/media/music"), "/music/X")

    def test_lidarr_root_from_single_root_folder_else_unknown(self):
        self.route({("GET", "/api/v1/rootfolder"): [{"path": "/data/media/music"}]})
        self.assertEqual(rec.lidarr_music_root(), ("/data/media/music", "lidarr_root_folder"))
        self.route({("GET", "/api/v1/rootfolder"): [{"path": "/a"}, {"path": "/b"}]})
        root, why = rec.lidarr_music_root()
        self.assertEqual(root, "")
        self.assertIn("LIDARR_MUSIC_ROOT", why)


class LidarrSnapshotTests(_Base):
    def test_success_by_mbid_and_id(self):
        self.route({("GET", "/api/v1/artist"): [artist(1, A1, 8, 10, "/data/media/music/One"),
                                                 artist(2, A2, 5, 5, "/data/media/music/Two"),
                                                 artist(3, "cccccccc-cccc-cccc-cccc-cccccccccccc", 0, 0, "/x")]})
        snap = rec.lidarr_snapshot([A1.upper(), 2, "dddddddd-dddd-dddd-dddd-dddddddddddd"])
        self.assertTrue(snap["ok"], snap)
        self.assertEqual(sorted(snap["artists"]), ["1", "2"])
        self.assertEqual(snap["artists"]["1"]["missing_count"], 2)
        self.assertEqual(snap["not_in_lidarr"], ["dddddddd-dddd-dddd-dddd-dddddddddddd"])

    def test_all_artists_returns_every_row_from_one_get(self):
        self.route({("GET", "/api/v1/artist"): [artist(1, A1, 8, 10, "/data/media/music/One"),
                                                 artist(3, "cccccccc-cccc-cccc-cccc-cccccccccccc", 0, 0, "/x")]})
        snap = rec.lidarr_snapshot([A1], all_artists=True)
        self.assertEqual(sorted(snap["artists"]), ["1", "3"])
        self.assertEqual(snap["not_in_lidarr"], [])

    def test_failures_are_classified_not_raised(self):
        cases = {
            "unavailable": urllib.error.URLError(ConnectionRefusedError()),
            "authentication_error": http_error(401),
            "rate_limited": http_error(429),
            "transient_error": socket.timeout("timed out"),
        }
        for outcome, exc in cases.items():
            with self.subTest(outcome):
                self.route({("GET", "/api/v1/artist"): exc})
                snap = rec.lidarr_snapshot([A1])
                self.assertFalse(snap["ok"])
                self.assertEqual(snap["outcome"], outcome)
                self.assertNotIn("unit-test-key", json.dumps(snap))

    def test_bad_data(self):
        for body in (b"<html>", {"not": "a list"}, [artist(1, A1, -1, 3, "/p")],
                     [{"id": 1, "foreignArtistId": A1, "statistics": None}], ["row"]):
            with self.subTest(body=body):
                self.route({("GET", "/api/v1/artist"): body})
                snap = rec.lidarr_snapshot([A1])
                self.assertFalse(snap["ok"])
                self.assertEqual(snap["outcome"], "transient_error")

    def test_not_configured(self):
        with mock.patch.object(app_runtime, "LIDARR_KEY", ""):
            snap = rec.lidarr_snapshot([A1])
        self.assertEqual(snap["outcome"], "not_configured")


class RescanTests(_Base):
    BEFORE = [artist(1, A1, 8, 10, "/data/media/music/One")]

    def lidarr(self, after, statuses=("started", "completed"), post=None):
        state = {"n": 0}
        status_iter = iter(statuses)

        def artists(_req):
            state["n"] += 1
            return self.BEFORE if state["n"] == 1 else after

        return self.route({
            ("GET", "/api/v1/artist"): artists,
            ("POST", "/api/v1/command"): post if post is not None else {"id": 77, "status": "queued"},
            ("GET", "/api/v1/command/77"): lambda _r: {"id": 77, "status": next(status_iter, "started")},
            ("GET", "/api/v1/rootfolder"): [{"path": "/data/media/music"}],
        })

    def run_rescan(self, **kw):
        return rec.rescan_artists([A1], sleep=lambda s: None, **kw)

    def test_success_counts_before_after(self):
        router = self.lidarr([artist(1, A1, 12, 12, "/data/media/music/One")])
        before = rec.lidarr_snapshot([A1])
        res = self.run_rescan(before=before, extra_folders=["/music/One feat. X (a)"])
        self.assertTrue(res["ok"], res)
        row = res["artists"][0]
        self.assertEqual((row["before"]["track_file_count"], row["after"]["track_file_count"]), (8, 12))
        self.assertEqual((row["track_file_delta"], row["missing_delta"], row["regressed"]), (4, -2, False))
        posts = [json.loads(c[3]) for c in router.calls if c[0] == "POST"]
        self.assertEqual(posts, [{"name": "RescanFolders", "artistIds": [1], "filter": "known",
                                  "addNewArtists": False,
                                  "folders": ["/data/media/music/One", "/data/media/music/One feat. X (a)"]}])

    def test_before_survives_a_json_checkpoint(self):
        self.lidarr([artist(1, A1, 12, 12, "/data/media/music/One")])
        before = json.loads(json.dumps(rec.lidarr_snapshot([A1])))
        res = self.run_rescan(before=before)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["regressions"], [])
        self.assertEqual(json.loads(json.dumps(res))["artists"][0]["track_file_delta"], 4)

    def test_int_keyed_before_still_works(self):
        self.lidarr([artist(1, A1, 12, 12, "/data/media/music/One")])
        snap = rec.lidarr_snapshot([A1])
        snap["artists"] = {int(k): v for k, v in snap["artists"].items()}
        self.assertTrue(self.run_rescan(before=snap)["ok"])

    def test_unusable_before_is_refused(self):
        self.route({})
        res = self.run_rescan(before={"ok": True, "artists": {"x": {}}})
        self.assertEqual(res["outcome"], "rejected")

    def test_regression_is_reported(self):
        self.lidarr([artist(1, A1, 7, 10, "/data/media/music/One")])
        res = self.run_rescan()
        self.assertFalse(res["ok"])
        self.assertEqual(res["outcome"], "conflict")
        self.assertEqual(res["regressions"], [1])

    def test_artist_vanished_is_a_regression(self):
        self.lidarr([])
        res = self.run_rescan()
        self.assertEqual(res["regressions"], [1])

    def test_command_timeout(self):
        self.lidarr([], statuses=())
        ticks = iter(range(0, 10000, 100))
        res = rec.rescan_artists([A1], sleep=lambda s: None, clock=lambda: next(ticks), timeout=250)
        self.assertFalse(res["ok"])
        self.assertEqual(res["command"]["status"], "timeout")
        self.assertEqual(res["outcome"], "transient_error")

    def test_completed_but_unsuccessful_is_a_failure(self):
        router = self.lidarr([artist(1, A1, 12, 12, "/data/media/music/One")])
        router.routes[("GET", "/api/v1/command/77")] = {"id": 77, "status": "completed", "result": "unsuccessful"}
        res = self.run_rescan()
        self.assertFalse(res["ok"])
        self.assertEqual(res["outcome"], "unavailable")
        self.assertIn("unsuccessful", res["error"])

    def test_command_failed(self):
        self.lidarr([], statuses=("failed",))
        res = self.run_rescan()
        self.assertEqual(res["outcome"], "unavailable")
        self.assertIn("failed", res["error"])

    def test_post_rate_limited_or_down_or_bad(self):
        for post, outcome in ((http_error(429), "rate_limited"), (http_error(503), "unavailable"),
                              ({"no": "id"}, "transient_error"), (http_error(401), "authentication_error")):
            with self.subTest(outcome):
                self.lidarr([], post=post)
                res = self.run_rescan()
                self.assertFalse(res["ok"])
                self.assertEqual(res["outcome"], outcome)
                self.assertNotIn("unit-test-key", json.dumps(res))

    def test_unknown_command_status_is_bad_data(self):
        self.lidarr([], statuses=("weird",))
        self.assertEqual(self.run_rescan()["outcome"], "transient_error")

    def test_no_artist_in_lidarr_is_a_no_op(self):
        router = self.route({("GET", "/api/v1/artist"): []})
        res = self.run_rescan()
        self.assertTrue(res["ok"])
        self.assertEqual(res["outcome"], "no_result")
        self.assertFalse([c for c in router.calls if c[0] == "POST"])

    def test_extra_folder_outside_root_is_reported(self):
        self.lidarr([artist(1, A1, 8, 10, "/data/media/music/One")])
        res = self.run_rescan(extra_folders=["/elsewhere/X"])
        self.assertEqual(res["unmapped_folders"], ["/elsewhere/X"])


def ptrack(key, path, rating=None, views=0):
    row = {"ratingKey": key, "viewCount": views, "Media": [{"Part": [{"file": path}]}]}
    if rating is not None:
        row["userRating"] = rating
    return row


class PlexTests(_Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(plex_service, "_plex_settings", return_value={
            "url": "http://127.0.0.1:32400", "token": "unit-test-token-not-real", "section": "",
            "plex_music_roots": "", "beets_music_root": "/music",
            "plex_scan_timeout": "90", "plex_index_timeout": "300"})
        p.start()
        self.addCleanup(p.stop)

    def plex(self, before_tracks, after_tracks, refreshing=(True, False)):
        state = {"scanned": False}
        flags = iter(refreshing)

        def sections(_r):
            flag = next(flags, False) if state["scanned"] else False
            return {"MediaContainer": {"Directory": [{"key": "5", "type": "artist", "title": "Music",
                                                      "refreshing": flag}]}}

        def refresh(_r):
            state["scanned"] = True
            return b""

        def tracks(_r):
            rows = after_tracks if state["scanned"] else before_tracks
            return {"MediaContainer": {"totalSize": len(rows), "Metadata": rows}}

        return self.route({
            ("GET", "/library/sections"): sections,
            ("GET", "/library/sections/5"): {"MediaContainer": {"Location": [{"path": "/data/music"}]}},
            ("GET", "/library/sections/5/all"): tracks,
            ("GET", "/library/sections/5/refresh"): refresh,
        })

    OLD = "/music/X feat. Y (m)/Album (2011) {r}/01.flac"
    NEW = "/music/X (m)/Album (2011) {r}/01.flac"

    def test_success_keeps_rating_key_and_history(self):
        router = self.plex([ptrack("10", "/data/music/X feat. Y (m)/Album (2011) {r}/01.flac", 8, 3),
                            ptrack("11", "/data/music/Other/a.flac")],
                           [ptrack("10", "/data/music/X (m)/Album (2011) {r}/01.flac", 8, 3)])
        before = rec.plex_snapshot(["/music/X feat. Y (m)"])
        self.assertTrue(before["ok"], before)
        self.assertEqual(list(before["tracks"]), [self.OLD])
        res = rec.plex_rescan_folders({self.OLD: self.NEW}, before=before, sleep=lambda s: None)
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["matched"], res["rating_key_kept"], res["user_data_checked"]), (1, 1, 1))
        scans = [c[2]["path"][0] for c in router.calls if c[1].endswith("/refresh")]
        self.assertEqual(scans, ["/data/music/X (m)/Album (2011) {r}",
                                 "/data/music/X feat. Y (m)/Album (2011) {r}"])  # destination first

    def test_lost_history_and_missing_are_conflicts(self):
        self.plex([ptrack("10", "/data/music/X feat. Y (m)/Album (2011) {r}/01.flac", 8, 3)],
                  [ptrack("99", "/data/music/X (m)/Album (2011) {r}/01.flac")])
        before = rec.plex_snapshot(["/music/X feat. Y (m)"])
        res = rec.plex_rescan_folders({self.OLD: self.NEW, self.OLD + "2": self.NEW + "2"},
                                      before=before, sleep=lambda s: None)
        self.assertFalse(res["ok"])
        self.assertEqual(res["outcome"], "conflict")
        self.assertEqual(res["missing"], [self.NEW + "2"])
        self.assertEqual(res["user_data_changed"][0]["before"]["rating_key"], "10")

    def test_scan_timeout(self):
        self.plex([], [], refreshing=(True,) * 100)
        before = rec.plex_snapshot(["/music/X feat. Y (m)"])
        ticks = iter(range(0, 100000, 10))
        res = rec.plex_rescan_folders({self.OLD: self.NEW}, before=before, timeout=30,
                                      sleep=lambda s: None, clock=lambda: next(ticks))
        self.assertEqual(res["outcome"], "transient_error")

    def test_provider_failures(self):
        for exc, outcome in ((http_error(401), "authentication_error"), (http_error(429), "rate_limited"),
                             (urllib.error.URLError(ConnectionRefusedError()), "unavailable"),
                             (b"not json", "transient_error")):
            with self.subTest(outcome):
                self.route({("GET", "/library/sections"): exc})
                snap = rec.plex_snapshot(["/music/X"])
                self.assertFalse(snap["ok"])
                self.assertEqual(snap["outcome"], outcome)
                self.assertNotIn("unit-test-token", json.dumps(snap))

    def test_before_survives_a_json_checkpoint(self):
        self.plex([ptrack("10", "/data/music/X feat. Y (m)/Album (2011) {r}/01.flac", 8, 3)],
                  [ptrack("10", "/data/music/X (m)/Album (2011) {r}/01.flac", 8, 3)])
        before = json.loads(json.dumps(rec.plex_snapshot(["/music/X feat. Y (m)"])))
        self.assertTrue(rec.plex_rescan_folders({self.OLD: self.NEW}, before=before, sleep=lambda s: None)["ok"])

    def test_snapshot_not_covering_sources_is_refused(self):
        router = self.plex([ptrack("10", "/data/music/X feat. Y (m)/Album (2011) {r}/01.flac", 8, 3)],
                           [ptrack("99", "/data/music/X (m)/Album (2011) {r}/01.flac")])
        before = rec.plex_snapshot(["/music/Somewhere else"])
        res = rec.plex_rescan_folders({self.OLD: self.NEW}, before=before, sleep=lambda s: None)
        self.assertFalse(res["ok"])
        self.assertEqual(res["outcome"], "rejected")
        self.assertFalse([c for c in router.calls if c[1].endswith("/refresh")])
        legacy = dict(rec.plex_snapshot(["/music/X feat. Y (m)"]))
        legacy.pop("folders")  # a snapshot without the folder list proves nothing
        self.assertEqual(rec.plex_rescan_folders({self.OLD: self.NEW}, before=legacy,
                                                 sleep=lambda s: None)["outcome"], "rejected")

    def test_non_numeric_section_key_is_refused(self):
        router = self.route({("GET", "/library/sections"): {"MediaContainer": {"Directory": [
            {"key": "../x", "type": "artist", "title": "Music"}]}}})
        plex_service._PLEX_SECTION_CACHE.update({"at": 0.0, "key": None, "value": None})
        self.addCleanup(plex_service._PLEX_SECTION_CACHE.update, {"at": 0.0, "key": None, "value": None})
        self.assertEqual(rec.plex_snapshot(["/music/X"])["outcome"], "rejected")
        before = {"ok": True, "section_key": "5/../1", "path_map": {"beets_root": "/music", "plex_root": "/m"},
                  "folders": ["/music"], "tracks": {}}
        res = rec.plex_rescan_folders({self.OLD: self.NEW}, before=before, sleep=lambda s: None)
        self.assertEqual(res["outcome"], "rejected")
        self.assertFalse([c for c in router.calls if "refresh" in c[1]])

    def test_endless_paging_stops(self):
        rows = [ptrack(str(i), f"/data/music/Z/{i}.flac") for i in range(100)]
        self.route({
            ("GET", "/library/sections"): {"MediaContainer": {"Directory": [{"key": "5", "type": "artist"}]}},
            ("GET", "/library/sections/5"): {"MediaContainer": {"Location": [{"path": "/data/music"}]}},
            ("GET", "/library/sections/5/all"): {"MediaContainer": {"Metadata": rows}},  # never ends
        })
        with mock.patch.object(app_runtime, "PLEX_INDEX_PAGE_SIZE", 100), \
                mock.patch.object(rec, "PLEX_MAX_PAGES", 5):
            snap = rec.plex_snapshot(["/music/Z"])
        self.assertFalse(snap["ok"])
        self.assertEqual(snap["outcome"], "transient_error")

    def test_not_configured_and_no_snapshot(self):
        with mock.patch.object(plex_service, "_plex_configured", return_value=False):
            self.assertEqual(rec.plex_snapshot(["/music/X"])["outcome"], "not_configured")
        self.assertFalse(rec.plex_rescan_folders({self.OLD: self.NEW}, before={})["ok"])


if __name__ == "__main__":
    unittest.main()
