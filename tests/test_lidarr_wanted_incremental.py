"""Find Music with a very large Lidarr wanted list (production: ~68,000
wanted albums, 4-34 s per wanted/missing request): the list is read in
large pages without includeArtist, persisted as it arrives, resumed from
its cursor (also after a restart) and shown partial until it is whole."""
import json
import os
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

from tests._lidarr_walk import isolate_lidarr_walk
from tests.test_integrations_reliability import _BoundaryCase, _Resp, http_error
import tests.test_acquisition_queue_cache as tqc

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.acquisition_service as acq
import routes_lidarr

LIDARR = "http://lidarr.test:8686"
ARTISTS = 3000


def _rg(i):
    return f"{i:08x}-0000-4000-8000-000000000000"


class FakeLidarr:
    """Lidarr's wanted/missing and artist endpoints over an in-memory list.
    Records carry artistId only (no includeArtist); every request advances
    a virtual clock by ``seconds_per_request``."""

    def __init__(self, n, seconds_per_request=8.0):
        self.records = [{"id": i, "title": f"Album {i}", "artistId": i % ARTISTS + 1, "foreignAlbumId": _rg(i),
                         "releaseDate": "2001-01-01T00:00:00Z", "albumType": "Album", "monitored": True}
                        for i in range(1, n + 1)]
        self.unmonitored = []  # served for monitored=false
        self.clock = 0.0
        self.seconds = seconds_per_request
        self.pages, self.artist_reads, self.urls = [], 0, []
        self.fail = {}  # page number -> exception raised on its next read
        self.before_page = None  # callable(page) run before a page is served

    def monotonic(self):
        return self.clock

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.urls.append(url)
        self.clock += self.seconds
        if "/api/v1/artist" in url:
            self.artist_reads += 1
            return _Resp([{"id": a, "artistName": f"Artist {a}", "path": f"/music/Artist {a}",
                           "foreignArtistId": _rg(10 ** 6 + a)} for a in range(1, ARTISTS + 1)])
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        page, size = int(query["page"][0]), int(query["pageSize"][0])
        if self.before_page:
            self.before_page(page)
        if page in self.fail:
            raise self.fail.pop(page)
        self.pages.append(page)
        records = self.unmonitored if query["monitored"] == ["false"] else self.records
        return _Resp({"page": page, "pageSize": size, "totalRecords": len(records),
                      "records": records[(page - 1) * size:page * size]})


class _FakeCase(_BoundaryCase):
    def setUp(self):
        super().setUp()
        self.walk_file = isolate_lidarr_walk(self)
        for patcher in (mock.patch.object(acq, "LIDARR_KEY", "k"), mock.patch.object(acq, "LIDARR_URL", LIDARR)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, fake, budget=600, **kwargs):
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake), \
                mock.patch.object(acq.time, "monotonic", fake.monotonic), \
                mock.patch.object(acq, "LIDARR_WANTED_DEADLINE_SECONDS", budget):
            return acq._acq_fetch_lidarr_wanted(**kwargs)

    def _restart(self):
        """What a process restart loses: everything in memory."""
        acq._lidarr_artist_index_cache.update(at=0.0, url="", artists=None)


class LargeListTests(_FakeCase):
    def test_68k_list_in_68_pages_with_one_artist_read(self):
        fake = FakeLidarr(68_000, seconds_per_request=0.0)
        started = time.perf_counter()
        rows, error = self._run(fake)
        elapsed = time.perf_counter() - started
        self.assertEqual(error, "")
        self.assertEqual(len(rows), 68_000)
        self.assertEqual(len({r["lidarr_id"] for r in rows}), 68_000)
        self.assertEqual((len(fake.pages), fake.artist_reads), (68, 1))
        self.assertTrue(all("includeArtist" not in u for u in fake.urls))
        self.assertTrue(all("pageSize=1000" in u for u in fake.urls if "wanted/missing" in u))
        self.assertEqual(rows[41]["artist"], f"Artist {42 % ARTISTS + 1}")  # name from the artist index
        self.assertEqual(rows[41]["mb_releasegroupid"], _rg(42))
        self.assertFalse(self.walk_file.exists())  # a whole list leaves no checkpoint
        print(f"\n[68k synthetic] {len(rows):,} rows, {len(fake.pages)} pages + {fake.artist_reads} artist read, "
              f"{elapsed:.2f} s in-process")
        self.assertLess(elapsed, 60)

    def test_over_budget_persists_then_resumes_after_a_restart_without_rereading(self):
        fake = FakeLidarr(68_000, seconds_per_request=12.0)  # production: ~6.6 s per 250-row page, 4-34 s per request
        rows, error = self._run(fake)
        self.assertEqual(error, acq.LIDARR_WANTED_OVER_BUDGET)
        first = len(fake.pages)
        self.assertGreater(first, 0)
        self.assertEqual(len(rows), first * 1000)  # the pages read so far, as partial
        saved = json.loads(self.walk_file.read_text(encoding="utf-8"))
        self.assertEqual((saved["page"], len(saved["rows"]), saved["done"]), (first + 1, first * 1000, False))
        rounds = 1
        while error:
            self._restart()
            rows, error = self._run(fake)
            rounds += 1
            self.assertIn(error, ("", acq.LIDARR_WANTED_OVER_BUDGET))
            self.assertLess(rounds, 20)
        self.assertEqual(len({r["lidarr_id"] for r in rows}), 68_000)
        # Every page read exactly once across all rounds: a resume never re-walks.
        self.assertEqual(sorted(fake.pages), list(range(1, 69)))
        self.assertFalse(self.walk_file.exists())
        print(f"\n[68k synthetic, 12 s/request, 600 s budget] {rounds} rounds, {len(fake.pages)} page reads, "
              f"{fake.artist_reads} artist reads, {fake.clock / 60:.1f} virtual minutes of Lidarr time")

    def test_a_removal_before_the_cursor_steps_back_and_keeps_every_still_wanted_row(self):
        fake = FakeLidarr(5000, seconds_per_request=0.0)

        def import_some(page):
            if page == 4 and fake.pages == [1, 2, 3]:  # Lidarr imports five albums on page 1
                del fake.records[10:15]
        fake.before_page = import_some
        rows, error = self._run(fake)
        self.assertEqual(error, "")
        wanted_now = {r["id"] for r in fake.records}
        self.assertTrue(wanted_now <= {r["lidarr_id"] for r in rows})  # nothing shifted out of sight
        self.assertEqual(fake.pages[:5], [1, 2, 3, 4, 3])  # one page read again

    def test_the_unmonitored_pass_resumes_too(self):
        fake = FakeLidarr(1500, seconds_per_request=0.0)
        fake.unmonitored = [dict(r, id=r["id"] + 10_000, monitored=False) for r in fake.records[:1200]]
        calls = []

        def down_on_the_second_unmonitored_page(page):
            calls.append(page)
            if len(calls) in (4, 5):  # monitored 1-2, unmonitored 1, then page 2 fails (and its retry)
                raise urllib.error.URLError(ConnectionRefusedError("refused"))
        fake.before_page = down_on_the_second_unmonitored_page
        rows, error = self._run(fake, include_unmonitored=True)
        self.assertEqual((len(rows), error), (2500, "Could not reach Lidarr"))
        rows, error = self._run(fake, include_unmonitored=True)
        self.assertEqual((len(rows), error), (2700, ""))
        self.assertEqual(sum(not r["monitored"] for r in rows), 1200)


class FailureModeTests(_FakeCase):
    """Each failure keeps the walk's cursor, says why, and returns the rows read."""

    def _fails_then_resumes(self, exc, reason, attempts=2):
        fake = FakeLidarr(3000, seconds_per_request=0.0)
        fails = iter([exc] * attempts)  # the boundary retries a timeout, 5xx or 429 once

        def flaky(page):
            if page == 2:
                for err in fails:
                    raise err
        fake.before_page = flaky
        rows, error = self._run(fake)
        self.assertEqual((len(rows), error), (1000, reason))
        self.assertTrue(self.walk_file.exists())
        rows, error = self._run(fake)
        self.assertEqual((len(rows), error), (3000, ""))
        self.assertEqual(fake.pages.count(1), 1)  # resumed at page 2, page 1 not read again

    def test_provider_down(self):
        self._fails_then_resumes(urllib.error.URLError(ConnectionRefusedError("refused")), "Could not reach Lidarr")

    def test_timeout(self):
        self._fails_then_resumes(TimeoutError("read"), "Lidarr did not respond in time (wanted list)")

    def test_authentication_failure(self):
        self._fails_then_resumes(http_error(401), "Lidarr rejected the API key", attempts=1)

    def test_rate_limited(self):
        self._fails_then_resumes(http_error(429), "Lidarr is rate limiting requests")

    def test_bad_artist_index_is_bad_data_not_a_crash(self):
        fake = FakeLidarr(10, seconds_per_request=0.0)

        def bad(req, timeout=None):
            return _Resp({"not": "a list"}) if "/api/v1/artist" in req.full_url else fake(req, timeout)
        with mock.patch.object(urllib.request, "urlopen", side_effect=bad):
            self.assertEqual(acq._acq_fetch_lidarr_wanted(), ([], "Lidarr returned an unexpected response"))

    def test_an_artist_missing_from_the_index_rereads_it_once_only(self):
        fake = FakeLidarr(2500, seconds_per_request=0.0)
        for rec in fake.records[100:200]:
            rec["artistId"] = 99_999  # added to Lidarr after the index was read; never in it
        rows, error = self._run(fake)
        self.assertEqual((len(rows), error, fake.artist_reads), (2500, "", 2))
        self.assertEqual(rows[150]["artist"], "")

    def test_unreadable_foreign_or_old_checkpoint_starts_over(self):
        for content in ("{not json", json.dumps(dict(acq.lidarr_wanted_walk_new(), url_sha256="0" * 64, page=9)),
                        json.dumps(dict(acq.lidarr_wanted_walk_new(), page=9, started_at=time.time() - 2 * 86400)),
                        json.dumps(dict(acq.lidarr_wanted_walk_new(), page="9"))):
            with self.subTest(content=content[:40]):
                self.walk_file.write_text(content, encoding="utf-8")
                fake = FakeLidarr(1500, seconds_per_request=0.0)
                rows, error = self._run(fake)
                self.assertEqual((len(rows), error, fake.pages), (1500, "", [1, 2]))


class BuildRoundTests(tqc._CacheCase):
    """One Find Music build keeps reading in rounds and publishes each round's partial list."""

    @classmethod
    def setUpClass(cls):
        tqc.setUpModule()

    def setUp(self):
        super().setUp()
        isolate_lidarr_walk(self)

    def test_rounds_publish_partial_lists_until_the_walk_is_whole(self):
        published = []
        rounds = iter([(self.wanted[:100], acq.LIDARR_WANTED_OVER_BUDGET),
                       (self.wanted[:200], acq.LIDARR_WANTED_OVER_BUDGET),
                       (self.wanted, "")])

        def fetch(progress=None, cancel=None, include_unmonitored=False):
            rows, error = next(rounds)
            progress(len(rows), len(self.wanted))
            snap = acq._acq_queue["snapshot"]
            published.append(None if snap is None else (snap.get("lidarr_partial"), len(snap["lidarr_rows"])))
            return [dict(r) for r in rows], error
        acq._acq_fetch_lidarr_wanted.side_effect = fetch
        job = self._build()
        self.assertEqual(job.status, "success", job.log)
        self.assertNotIn("outcome", job.result)  # whole in the end: not partial
        # Before rounds 2 and 3, the list already showed what had been read.
        self.assertEqual(published, [None, ({"rows": 100, "total": 250}, 100), ({"rows": 200, "total": 250}, 200)])
        snap = acq._acq_queue["snapshot"]
        self.assertEqual((snap["wanted_error"], snap["wanted_count"], snap["lidarr_partial"]), ("", 250, None))
        self.assertTrue(any("read so far; continuing" in line for line in job.log))

    def test_partial_rows_are_listed_but_never_bulk_downloaded(self):
        acq._acq_fetch_lidarr_wanted.side_effect = lambda **kw: (
            [dict(r) for r in self.wanted[:40]], "Could not reach Lidarr")
        self._build()
        status, body = self._get("?limit=500")
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 40)
        self.assertTrue(all(item.get("lidarr_cached") for item in body["items"]))
        self.assertEqual(body["lidarr"]["partial"], {"rows": 40, "total": None})
        self.assertEqual(body["lidarr"]["state"], "unavailable")

    def test_a_page_load_resumes_a_pending_walk_without_a_library_walk(self):
        self._build()
        acq._LIDARR_WALK_FILE.write_text("{}", encoding="utf-8")
        starts = []
        with mock.patch.object(acq, "start_acquisition_queue_build",
                               side_effect=lambda **kw: starts.append(kw) or ("j", False)):
            acq.ensure_acquisition_queue_fresh()  # the snapshot is seconds old: no resume yet
            self.assertEqual(starts, [])
            snap = dict(acq._acq_queue["snapshot"], built_at=time.time() - acq._ACQ_QUEUE_RETRY_AFTER - 1)
            with mock.patch.dict(acq._acq_queue, {"snapshot": snap}):
                acq.ensure_acquisition_queue_fresh()
        self.assertEqual(starts, [{"reuse_library": True, "include_unmonitored": False}])
        os.remove(acq._LIDARR_WALK_FILE)
        self.assertFalse(acq.lidarr_wanted_walk_pending())


class RouteTests(unittest.TestCase):
    def test_over_budget_and_changed_reasons_pass_through(self):
        for reason in (acq.LIDARR_WANTED_OVER_BUDGET, acq.LIDARR_WANTED_CHANGED):
            with self.subTest(reason=reason), \
                    mock.patch.object(routes_lidarr, "_lidarr_config_error", return_value=""), \
                    mock.patch.object(routes_lidarr, "lidarr_wanted_from_snapshot", return_value=(None, reason, {})), \
                    app_module.app.test_request_context("/api/wanted/lidarr"):
                response, status = routes_lidarr.wanted_lidarr()
            self.assertEqual((status, response.get_json()["error"]), (502, reason))

    def test_wanted_route_pages(self):
        rows = [{"lidarr_id": i} for i in range(1, 12_001)]
        with mock.patch.object(routes_lidarr, "_lidarr_config_error", return_value=""), \
                mock.patch.object(routes_lidarr, "lidarr_wanted_from_snapshot", return_value=(rows, "", {})):
            with app_module.app.test_request_context("/api/wanted/lidarr?offset=10000&limit=5"):
                body = routes_lidarr.wanted_lidarr().get_json()
            self.assertEqual(([r["lidarr_id"] for r in body["missing"]], body["total"], body["offset"]),
                             ([10001, 10002, 10003, 10004, 10005], 12_000, 10_000))
            with app_module.app.test_request_context("/api/wanted/lidarr"):
                self.assertEqual(len(routes_lidarr.wanted_lidarr().get_json()["missing"]), 5000)
            # QA #1042: "²" (U+00B2) and "١" pass isdigit(); they must be a 400, never a 500.
            for query in ("limit=0", "limit=5001", "offset=-1", "offset=x", "offset=%C2%B2", "limit=%C2%B2",
                          "offset=%D9%A1"):
                with self.subTest(query=query), app_module.app.test_request_context(f"/api/wanted/lidarr?{query}"):
                    self.assertEqual(routes_lidarr.wanted_lidarr()[1], 400)


class ArtistAlbumsByNameTests(_FakeCase):
    def _get(self, query, fake):
        albums = _Resp([{"id": 1, "title": "Album", "foreignAlbumId": _rg(1), "releaseDate": "2001-01-01"}])

        def answer(req, timeout=None):
            if "/api/v1/album" in req.full_url:
                self.album_timeouts.append(timeout)
                return albums
            return fake(req, timeout)
        with mock.patch.object(routes_lidarr, "LIDARR_KEY", "k"), mock.patch.object(routes_lidarr, "LIDARR_URL", LIDARR), \
                mock.patch.object(urllib.request, "urlopen", side_effect=answer), \
                app_module.app.test_request_context(f"/api/lidarr/artist-albums-by-name?{query}"):
            result = routes_lidarr.lidarr_artist_albums_by_name()
        return result if isinstance(result, tuple) else (result, 200)

    def test_the_artist_list_is_read_once_and_mbid_is_exact(self):
        self.album_timeouts = []
        fake = FakeLidarr(1, seconds_per_request=0.0)
        response, status = self._get("name=Artist%2017", fake)
        self.assertEqual((status, response.get_json()["lidarr_artist"]), (200, "Artist 17"))
        response, status = self._get(f"mbid={_rg(10 ** 6 + 42)}", fake)
        self.assertEqual((status, response.get_json()["lidarr_artist"]), (200, "Artist 42"))
        self.assertEqual(fake.artist_reads, 1)  # cached between calls
        self.assertEqual(self.album_timeouts, [60, 60])
        response, status = self._get("mbid=not-an-mbid", fake)
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
