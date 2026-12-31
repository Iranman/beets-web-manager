"""Lidarr coordination reads (backend/lidarr_service.py, ACQ-COORD PR1).

urllib.request.urlopen is faked: no test reaches a real Lidarr or needs a key.
Every helper must answer success, timeout, unavailable, authentication
failure, rate limiting and malformed data with a ProviderResult, never raise,
and never put the API key into what it returns.
"""

import io
import json
import socket
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.app_runtime as rt
import backend.lidarr_service as ls
import backend.provider_boundary as pb
from backend.provider_boundary import ProviderOutcome as O

RG = "11111111-1111-1111-1111-111111111111"
OTHER_RG = "33333333-3333-3333-3333-333333333333"
KEY = "k" * 32


class _Resp(io.BytesIO):
    status = 200

    def __init__(self, body):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.headers = {"Content-Type": "application/json"}


def http_error(code, headers=None):
    return urllib.error.HTTPError("http://lidarr.test/x", code, "err", headers or {}, io.BytesIO(b""))


def album(**over):
    rec = {"id": 7, "foreignAlbumId": RG, "title": "Forever", "monitored": True, "anyReleaseOk": True,
           "artistId": 3, "artist": {"path": "/data/media/music/112 (x)"},
           "statistics": {"trackFileCount": 7, "trackCount": 9},
           "releases": [{"id": 70, "foreignReleaseId": "R1", "monitored": True}]}
    rec.update(over)
    return rec


class _Case(unittest.TestCase):
    def setUp(self):
        pb.reset_provider_health()
        self.addCleanup(pb.reset_provider_health)
        for patcher in (
            mock.patch.dict("os.environ", {"PROVIDER_MAX_ATTEMPTS": ""}),
            mock.patch.dict(pb.POLICIES, {n: pb.ProviderPolicy(p.max_attempts, 0.0) for n, p in pb.POLICIES.items()}),
            mock.patch.object(rt, "LIDARR_URL", "http://lidarr.test"),
            mock.patch.object(rt, "LIDARR_KEY", KEY),
            mock.patch.dict(ls._album_ids, clear=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def urlopen(self, *effects):
        effects = [(_Resp(e) if not isinstance(e, BaseException) else e) for e in effects]
        patcher = mock.patch.object(urllib.request, "urlopen", side_effect=effects)
        fake = patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def assertNoKey(self, result):
        self.assertNotIn(KEY, json.dumps(result.to_dict()) + repr(result.data))


class AlbumForReleaseGroupTests(_Case):
    def test_success_shapes_the_album_and_sends_a_keyed_get(self):
        fake = self.urlopen([album()])
        res = ls.album_for_release_group(RG.upper())
        self.assertIs(res.outcome, O.CONFIRMED)
        self.assertEqual(res.data["id"], 7)
        self.assertTrue(res.data["monitored"])
        self.assertTrue(res.data["any_release_ok"])
        self.assertEqual(res.data["releases"], [{"id": 70, "foreign_release_id": "r1", "monitored": True}])
        self.assertEqual((res.data["track_file_count"], res.data["track_count"]), (7, 9))
        req = fake.call_args.args[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.get_header("X-api-key"), KEY)
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)["foreignAlbumId"], [RG])
        self.assertNoKey(res)

    def test_none_is_no_result(self):
        self.urlopen([])
        self.assertIs(ls.album_for_release_group(RG).outcome, O.NO_RESULT)

    def test_several_albums_are_ambiguous(self):
        self.urlopen([album(), album(id=8)])
        res = ls.album_for_release_group(RG)
        # AMBIGUOUS is in provider_boundary.ANSWERS, so `.answered` is True;
        # a gate must test `outcome is CONFIRMED`, never `answered`.
        self.assertIs(res.outcome, O.AMBIGUOUS)
        self.assertIsNot(res.outcome, O.CONFIRMED)

    def test_another_release_group_is_malformed_not_an_answer(self):
        self.urlopen([album(foreignAlbumId=OTHER_RG)])
        res = ls.album_for_release_group(RG)
        self.assertIs(res.outcome, O.TRANSIENT_ERROR)
        self.assertFalse(res.answered)

    def test_a_bad_id_is_refused_without_a_request(self):
        fake = self.urlopen()
        self.assertIs(ls.album_for_release_group("not-a-uuid").outcome, O.REJECTED)
        fake.assert_not_called()

    def test_not_configured(self):
        with mock.patch.object(rt, "LIDARR_KEY", ""):
            fake = self.urlopen()
            self.assertIs(ls.album_for_release_group(RG).outcome, O.NOT_CONFIGURED)
            fake.assert_not_called()

    def test_timeout(self):
        self.urlopen(*[socket.timeout("slow")] * pb.POLICIES["lidarr"].max_attempts)
        res = ls.album_for_release_group(RG)
        self.assertIs(res.outcome, O.TRANSIENT_ERROR)
        self.assertFalse(res.answered)

    def test_unavailable_is_retried_by_policy_then_reported(self):
        fake = self.urlopen(*[http_error(503)] * pb.POLICIES["lidarr"].max_attempts)
        res = ls.album_for_release_group(RG)
        self.assertIs(res.outcome, O.UNAVAILABLE)
        self.assertEqual(fake.call_count, pb.POLICIES["lidarr"].max_attempts)

    def test_unreachable(self):
        self.urlopen(*[urllib.error.URLError("refused")] * pb.POLICIES["lidarr"].max_attempts)
        self.assertIs(ls.album_for_release_group(RG).outcome, O.UNAVAILABLE)

    def test_authentication_failure_is_not_retried(self):
        fake = self.urlopen(http_error(401))
        res = ls.album_for_release_group(RG)
        self.assertIs(res.outcome, O.AUTHENTICATION_ERROR)
        self.assertEqual(fake.call_count, 1)
        self.assertNoKey(res)

    def test_rate_limited(self):
        self.urlopen(*[http_error(429, {"Retry-After": "0"})] * pb.POLICIES["lidarr"].max_attempts)
        self.assertIs(ls.album_for_release_group(RG).outcome, O.RATE_LIMITED)

    def test_malformed_json(self):
        self.urlopen(b"<html>")
        self.assertIs(ls.album_for_release_group(RG).outcome, O.TRANSIENT_ERROR)

    def test_malformed_fields(self):
        for bad in (album(monitored="yes"), album(id=0), album(releases="none"), "album"):
            with self.subTest(bad=bad):
                self.urlopen([bad])
                res = ls.album_for_release_group(RG)
                self.assertIs(res.outcome, O.TRANSIENT_ERROR)
                self.assertIn("malformed", res.message)


def queue_page(total, *rows):
    return {"totalRecords": total, "records": list(rows)}


def qrow(qid, album_id):
    return {"id": qid, "albumId": album_id, "title": f"t{qid}", "status": "downloading",
            "trackedDownloadState": "downloading", "protocol": "torrent"}


class QueueForAlbumTests(_Case):
    def test_reads_every_page_and_keeps_only_the_album(self):
        with mock.patch.object(ls, "LIDARR_QUEUE_PAGE_SIZE", 2):
            fake = self.urlopen(queue_page(3, qrow(1, 7), qrow(2, 9)), queue_page(3, qrow(3, 7)))
            res = ls.queue_for_album(7, 3)
        self.assertIs(res.outcome, O.CONFIRMED)
        self.assertEqual([r["id"] for r in res.data], [1, 3])
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.call_args_list[1].args[0].full_url).query)
        self.assertEqual((query["page"], query["artistIds"]), (["2"], ["3"]))

    def test_empty_queue_is_an_answer(self):
        self.urlopen(queue_page(0))
        res = ls.queue_for_album(7, 3)
        self.assertIs(res.outcome, O.CONFIRMED)
        self.assertEqual(res.data, [])

    def test_queue_that_changes_between_pages_is_not_an_answer(self):
        with mock.patch.object(ls, "LIDARR_QUEUE_PAGE_SIZE", 1):
            self.urlopen(queue_page(2, qrow(1, 9)), queue_page(3, qrow(2, 9)))
            self.assertIs(ls.queue_for_album(7, 3).outcome, O.TRANSIENT_ERROR)

    def test_total_drop_between_pages_is_not_an_answer(self):
        # page 1 says 3 rows, page 2 says 2: rows moved onto the page already read
        with mock.patch.object(ls, "LIDARR_QUEUE_PAGE_SIZE", 1):
            self.urlopen(queue_page(3, qrow(1, 9)), queue_page(2, qrow(2, 7)))
            res = ls.queue_for_album(7, 3)
        self.assertIs(res.outcome, O.TRANSIENT_ERROR)
        self.assertIsNot(res.outcome, O.CONFIRMED)

    def test_queue_that_shrinks_is_not_an_answer(self):
        with mock.patch.object(ls, "LIDARR_QUEUE_PAGE_SIZE", 1):
            self.urlopen(queue_page(2, qrow(1, 9)), queue_page(2))
            self.assertIs(ls.queue_for_album(7, 3).outcome, O.TRANSIENT_ERROR)

    def test_queue_longer_than_the_budget_is_not_an_answer(self):
        with mock.patch.object(ls, "LIDARR_QUEUE_PAGE_SIZE", 1), mock.patch.object(ls, "LIDARR_QUEUE_MAX_PAGES", 2):
            self.urlopen(queue_page(5, qrow(1, 9)), queue_page(5, qrow(2, 9)))
            self.assertIs(ls.queue_for_album(7, 3).outcome, O.TRANSIENT_ERROR)

    def test_failures_pass_through(self):
        attempts = pb.POLICIES["lidarr"].max_attempts
        for effects, outcome in (([socket.timeout()] * attempts, O.TRANSIENT_ERROR),
                                 ([http_error(502)] * attempts, O.UNAVAILABLE),
                                 ([http_error(403)], O.AUTHENTICATION_ERROR),
                                 ([http_error(429)] * attempts, O.RATE_LIMITED),
                                 ([{"records": []}], O.TRANSIENT_ERROR),
                                 ([{"totalRecords": 1, "records": [{"id": "x"}]}], O.TRANSIENT_ERROR)):
            with self.subTest(outcome=outcome, effects=effects[:1]):
                self.urlopen(*effects)
                self.assertIs(ls.queue_for_album(7, 3).outcome, outcome)

    def test_bad_ids_are_refused_without_a_request(self):
        fake = self.urlopen()
        self.assertIs(ls.queue_for_album(0, 3).outcome, O.REJECTED)
        self.assertIs(ls.queue_for_album(7, True).outcome, O.REJECTED)
        fake.assert_not_called()


class TrackFilesTests(_Case):
    def test_success(self):
        self.urlopen([{"id": 5, "path": "/data/media/music/a/01.flac", "quality": {"quality": {"name": "FLAC"}}}])
        res = ls.track_files_for_album(7)
        self.assertIs(res.outcome, O.CONFIRMED)
        self.assertEqual(res.data, [{"id": 5, "path": "/data/media/music/a/01.flac", "quality": "FLAC"}])

    def test_malformed(self):
        for bad in (None, [{"id": 5}], {"id": 5}):
            with self.subTest(bad=bad):
                self.urlopen(json.dumps(bad).encode())
                self.assertIs(ls.track_files_for_album(7).outcome, O.TRANSIENT_ERROR)

    def test_failures(self):
        attempts = pb.POLICIES["lidarr"].max_attempts
        for effects, outcome in (([socket.timeout()] * attempts, O.TRANSIENT_ERROR),
                                 ([http_error(503)] * attempts, O.UNAVAILABLE),
                                 ([http_error(401)], O.AUTHENTICATION_ERROR),
                                 ([http_error(429)] * attempts, O.RATE_LIMITED)):
            with self.subTest(outcome=outcome):
                self.urlopen(*effects)
                self.assertIs(ls.track_files_for_album(7).outcome, outcome)


class KnownAlbumIdTests(_Case):
    """Once found, an album is read through /album/{id}: Lidarr's list form
    computes statistics for every artist, a cache each Lidarr import clears."""

    def path(self, fake, n):
        return urllib.parse.urlsplit(fake.call_args_list[n].args[0].full_url).path

    def test_a_known_album_is_read_by_id(self):
        fake = self.urlopen([album()], album())
        self.assertIs(ls.album_for_release_group(RG).outcome, O.CONFIRMED)
        res = ls.album_for_release_group(RG)
        self.assertEqual((res.outcome, res.data["id"]), (O.CONFIRMED, 7))
        self.assertEqual([self.path(fake, 0), self.path(fake, 1)], ["/api/v1/album", "/api/v1/album/7"])

    def test_a_gone_or_reused_id_is_looked_up_again(self):
        for by_id in (http_error(404), album(foreignAlbumId=OTHER_RG)):
            with self.subTest(by_id=by_id):
                ls._album_ids[RG] = 7
                fake = self.urlopen(by_id, [album(id=9)])
                res = ls.album_for_release_group(RG)
                self.assertEqual((res.outcome, res.data["id"]), (O.CONFIRMED, 9))
                self.assertEqual(self.path(fake, 1), "/api/v1/album")
                self.assertEqual(ls._album_ids[RG], 9)

    def test_a_failed_read_by_id_is_reported_not_guessed(self):
        ls._album_ids[RG] = 7
        fake = self.urlopen(*[socket.timeout()] * pb.POLICIES["lidarr"].max_attempts)
        res = ls.album_for_release_group(RG)
        self.assertEqual((res.outcome, res.message), (O.TRANSIENT_ERROR, "timed out"))
        self.assertEqual(ls._album_ids[RG], 7)
        self.assertTrue(all(self.path(fake, n) == "/api/v1/album/7" for n in range(fake.call_count)))


class TracksForAlbumTests(_Case):
    REC = "22222222-2222-2222-2222-222222222222"

    def test_success_keys_by_recording_id(self):
        fake = self.urlopen([{"foreignRecordingId": self.REC.upper(), "hasFile": True, "title": "Peaches & Cream",
                              "duration": 245000},
                             {"foreignRecordingId": "", "hasFile": True, "title": "No id", "duration": "245"}])
        res = ls.tracks_for_album(7)
        self.assertIs(res.outcome, O.CONFIRMED)
        self.assertEqual(res.data, [{"recording_id": self.REC, "has_file": True, "title": "Peaches & Cream",
                                     "duration_ms": 245000},
                                    {"recording_id": "", "has_file": True, "title": "No id", "duration_ms": 0}])
        req = fake.call_args.args[0]
        self.assertEqual(urllib.parse.urlsplit(req.full_url).path, "/api/v1/track")
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)["albumId"], ["7"])
        self.assertNoKey(res)

    def test_malformed(self):
        for bad in (None, {"id": 5}, [{"foreignRecordingId": self.REC}], [{"hasFile": "yes"}]):
            with self.subTest(bad=bad):
                self.urlopen(json.dumps(bad).encode())
                self.assertIs(ls.tracks_for_album(7).outcome, O.TRANSIENT_ERROR)

    def test_failures(self):
        attempts = pb.POLICIES["lidarr"].max_attempts
        for effects, outcome in (([socket.timeout()] * attempts, O.TRANSIENT_ERROR),
                                 ([http_error(503)] * attempts, O.UNAVAILABLE),
                                 ([http_error(401)], O.AUTHENTICATION_ERROR),
                                 ([http_error(429)] * attempts, O.RATE_LIMITED)):
            with self.subTest(outcome=outcome):
                self.urlopen(*effects)
                self.assertIs(ls.tracks_for_album(7).outcome, outcome)
        self.assertIs(ls.tracks_for_album(0).outcome, O.REJECTED)


class CommandStatusTests(_Case):
    def test_success(self):
        self.urlopen({"id": 12, "name": "RescanFolders", "status": "Completed", "message": "done"})
        res = ls.command_status(12)
        self.assertIs(res.outcome, O.CONFIRMED)
        self.assertEqual(res.data["status"], "completed")

    def test_gone_command_is_no_result(self):
        self.urlopen(http_error(404))
        self.assertIs(ls.command_status(12).outcome, O.NO_RESULT)

    def test_failures(self):
        attempts = pb.POLICIES["lidarr"].max_attempts
        for effects, outcome in (([socket.timeout()] * attempts, O.TRANSIENT_ERROR),
                                 ([http_error(500)] * attempts, O.UNAVAILABLE),
                                 ([http_error(401)], O.AUTHENTICATION_ERROR),
                                 ([http_error(429)] * attempts, O.RATE_LIMITED),
                                 ([{"id": 12}], O.TRANSIENT_ERROR)):
            with self.subTest(outcome=outcome):
                self.urlopen(*effects)
                self.assertIs(ls.command_status(12).outcome, outcome)


def release(**over):
    rec = {"guid": "g1", "indexerId": 4, "title": "Album FLAC", "quality": {"quality": {"name": "FLAC"}},
           "size": 300, "protocol": "torrent", "approved": True, "rejections": [], "customFormatScore": 10}
    rec.update(over)
    return rec


class ReleaseCandidatesTests(_Case):
    def test_success_is_a_search_without_a_grab(self):
        fake = self.urlopen([release(), release(guid="g2", approved=False, rejections=["Not an upgrade"])])
        res = ls.release_candidates(7)
        self.assertIs(res.outcome, O.CONFIRMED)
        self.assertEqual([r["guid"] for r in res.data], ["g1", "g2"])
        self.assertEqual(res.data[1]["rejections"], ["Not an upgrade"])
        req = fake.call_args.args[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertTrue(urllib.parse.urlsplit(req.full_url).path.endswith("/api/v1/release"))
        self.assertEqual(fake.call_args.kwargs["timeout"], ls.LIDARR_RELEASE_SEARCH_TIMEOUT)

    def test_one_attempt_only(self):
        fake = self.urlopen(http_error(503))
        self.assertIs(ls.release_candidates(7).outcome, O.UNAVAILABLE)
        self.assertEqual(fake.call_count, 1)

    def test_failures(self):
        for effect, outcome in ((socket.timeout(), O.TRANSIENT_ERROR), (http_error(401), O.AUTHENTICATION_ERROR),
                                (http_error(429), O.RATE_LIMITED), (b"null", O.TRANSIENT_ERROR),
                                ([release(guid="")], O.TRANSIENT_ERROR), ([release(approved=1)], O.TRANSIENT_ERROR)):
            with self.subTest(outcome=outcome, effect=effect):
                self.urlopen(effect)
                self.assertIs(ls.release_candidates(7).outcome, outcome)


if __name__ == "__main__":
    unittest.main()
