"""Verified artist-photo backfill job and the switch-over from the retired
name-matched cache (#1015): old photos keep serving until every Library
Artist MBID has been checked once, then verified photos only."""
import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

import app as app_module
import routes_library
import backend.artwork_service as aws
import backend.maintenance_service as ms
from tests.test_artist_photo_verified import MBID, _CLAIMS, _commons, _http, _jpeg, _mb, _Resp

A = "11111111-1111-1111-1111-111111111111"
B = "22222222-2222-2222-2222-222222222222"
C = "33333333-3333-3333-3333-333333333333"


def _legacy_key(name):
    import hashlib
    import re
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:80]
    return f"{base or 'artist'}-{hashlib.sha1(name.strip().lower().encode()).hexdigest()[:12]}"


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = {}
        for p in (mock.patch.object(aws, "ARTIST_IMAGE_CACHE_DIR", self.root),
                  mock.patch.object(aws, "_ARTIST_PHOTO_INTERVALS", {}),
                  mock.patch.object(aws, "_artist_photo_cooldown_until", [0.0]),
                  mock.patch.object(aws, "_legacy_artist_cache_memo", []),
                  mock.patch.object(aws, "_artist_photo_backfill_complete_memo", [False]),
                  mock.patch.object(aws, "DISCOGS_TOKEN", ""),
                  mock.patch.object(aws.config_layers, "legacy_env_value",
                                    side_effect=lambda k: self.env.get(k, ""))):
            p.start()
            self.addCleanup(p.stop)

    def _write_legacy(self, name="Nirvana"):
        key = _legacy_key(name)
        (self.root / f"{key}.jpg").write_bytes(_jpeg())
        (self.root / f"{key}.json").write_text(json.dumps({"image_file": f"{key}.jpg"}), encoding="utf-8")
        return key


class SwitchOverGateTests(_Base):
    def test_new_install_without_old_cache_is_verified_only(self):
        self.assertTrue(aws.artist_photo_verified_only())
        self.assertEqual(aws._legacy_artist_photo_url("Nirvana"), "")

    def test_old_cache_serves_until_backfill_complete_then_never_again(self):
        key = self._write_legacy()
        self.assertFalse(aws.artist_photo_verified_only())
        url = aws._legacy_artist_photo_url("Nirvana")
        self.assertTrue(url.startswith(f"/api/artist-image-cache/{key}?v="))
        self.assertTrue(aws._legacy_artist_photo_file(key)[0])
        artists = [{"name": "Nirvana", "albums": []}]
        aws._attach_artist_image_cache_urls(artists)
        self.assertEqual(artists[0]["image_url"], url)
        self.assertEqual(artists[0]["image_source"], "")  # no "unverified" label of any kind
        aws._artist_photo_backfill_save({"complete": True})
        self.assertTrue(aws.artist_photo_verified_only())
        self.assertEqual(aws._legacy_artist_photo_url("Nirvana"), "")
        self.assertEqual(aws._legacy_artist_photo_file(key), ("", ""))
        self.assertTrue((self.root / f"{key}.jpg").is_file())  # never deleted

    def test_complete_state_is_read_from_disk_after_a_restart(self):
        self._write_legacy()
        (self.root / "verified").mkdir()
        (self.root / "verified" / "backfill-state.json").write_text('{"complete": true}', encoding="utf-8")
        self.assertTrue(aws.artist_photo_verified_only())

    def test_setting_true_forces_verified_only_and_is_read_live(self):
        self._write_legacy()
        self.env["ARTIST_PHOTO_SERVE_VERIFIED_ONLY"] = "true"
        self.assertEqual(aws.artist_photo_serve_mode(), "true")
        self.assertTrue(aws.artist_photo_verified_only())
        for value in ("", "auto", "false", "garbage"):
            self.env["ARTIST_PHOTO_SERVE_VERIFIED_ONLY"] = value
            self.assertEqual(aws.artist_photo_serve_mode(), "auto", value)
            self.assertFalse(aws.artist_photo_verified_only(), value)

    def test_legacy_file_lookup_refuses_escapes_and_bad_meta(self):
        self._write_legacy()
        for meta in ({"image_file": "../x.jpg"}, {"image_file": "x.exe"}, {"image_file": ""}, [1]):
            (self.root / "evil-0123456789ab.json").write_text(json.dumps(meta), encoding="utf-8")
            self.assertEqual(aws._legacy_artist_photo_file("evil-0123456789ab"), ("", ""), meta)
        for key in ("../etc", "UPPER-0123456789ab", MBID, "x" * 200 + "-0123456789ab", ""):
            self.assertEqual(aws._legacy_artist_photo_file(key), ("", ""), key)

    def test_verified_photo_wins_over_the_old_one(self):
        self._write_legacy()
        verified = {"url": f"/api/artist-image-cache/{MBID}?v=1", "source": "wikimedia"}
        artists = [{"name": "Nirvana", "path": f"/music/Nirvana ({MBID})", "albums": []}]
        with mock.patch.object(aws, "_verified_artist_photo_info", return_value=verified):
            aws._attach_artist_image_cache_urls(artists)
        self.assertEqual(artists[0]["image_url"], verified["url"])


class SwitchOverRouteTests(_Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"})
        p.start()
        self.addCleanup(p.stop)
        routes_library._artist_identity_cache.clear()
        self.client = app_module.app.test_client()

    def _get(self, url):
        return self.client.get(url, headers={"Origin": "http://localhost", "X-Beets-CSRF": "1"})

    def test_cache_route_serves_old_photo_only_before_the_switch(self):
        key = self._write_legacy()
        res = self._get(f"/api/artist-image-cache/{key}")
        res.close()
        self.assertEqual(res.status_code, 200)
        aws._artist_photo_backfill_save({"complete": True})
        self.assertEqual(self._get(f"/api/artist-image-cache/{key}").status_code, 404)

    def test_image_url_order_verified_then_old_then_local_cover(self):
        key = self._write_legacy()
        with mock.patch.object(routes_library, "_artist_library_identity", return_value=("", "/api/albums/1/art")):
            data = self._get("/api/artist-image-url?artist=Nirvana").get_json()
            self.assertTrue(data["url"].startswith(f"/api/artist-image-cache/{key}?v="))
            self.assertEqual(data["source"], "")
            aws._artist_photo_backfill_save({"complete": True})
            routes_library._artist_identity_cache.clear()
            data = self._get("/api/artist-image-url?artist=Nirvana").get_json()
            self.assertEqual((data["url"], data["source"]), ("/api/albums/1/art", "local"))

    def test_status_and_start_endpoints(self):
        self._write_legacy()
        data = self._get("/api/library/artist-photo-backfill").get_json()
        self.assertEqual({k: data[k] for k in ("mode", "verified_only", "legacy_cache_present", "complete")},
                         {"mode": "auto", "verified_only": False, "legacy_cache_present": True, "complete": False})
        fake = mock.Mock(job_id="j1")
        with mock.patch.object(routes_library, "start_artist_photo_backfill", return_value=(fake, False)):
            res = self.client.post("/api/library/artist-photo-backfill",
                                   headers={"Origin": "http://localhost", "X-Beets-CSRF": "1"})
        self.assertEqual(res.get_json()["job_id"], "j1")


class _Cancel:
    """A cancel signal whose wait() returns at once (time is simulated)."""
    requested = False

    def __init__(self):
        self.waited = []

    def wait(self, seconds):
        self.waited.append(seconds)
        return False

    def is_set(self):
        return False


class BackfillJobTests(_Base):
    def _run(self, mbids, outcomes, cancel=None):
        self.states = []
        log = []
        seq = {m: list(o) for m, o in outcomes.items()}
        with mock.patch.object(aws, "_library_artist_mbids", return_value=mbids), \
                mock.patch.object(aws, "_backfill_artist_photo", side_effect=lambda m: seq[m].pop(0)) as step:
            result = ms._artist_photo_backfill_run(log, cancel or _Cancel(), lambda **kw: self.states.append(kw))
        return result, log, step

    def test_success_completes_and_switches_over(self):
        self._write_legacy()
        result, log, _ = self._run([A, B], {A: ["verified"], B: ["miss"]})
        self.assertEqual((result["verified"], result["miss"], result["failed"], result["remaining"]), (1, 1, 0, 0))
        self.assertTrue(result["complete"])
        self.assertTrue(aws.artist_photo_verified_only())
        self.assertEqual(self.states[-1]["counts"], {"verified": 1, "miss": 1, "failed": 0, "remaining": 0})
        self.assertEqual(self.states[-1]["progress_percent"], 100.0)

    def test_provider_failure_keeps_old_photos_until_a_clean_run(self):
        self._write_legacy()
        result, _, _ = self._run([A, B], {A: ["verified"], B: ["failed"]})
        self.assertFalse(result["complete"])
        self.assertFalse(aws.artist_photo_verified_only())
        self.assertEqual(aws._artist_photo_backfill_state()["last_run"]["failed"], 1)
        result, _, _ = self._run([A, B], {A: ["verified"], B: ["miss"]})
        self.assertTrue(result["complete"])
        self.assertTrue(aws.artist_photo_verified_only())

    def test_complete_is_sticky_even_if_a_later_run_fails(self):
        self._run([A], {A: ["verified"]})
        self._run([A], {A: ["failed"]})
        self.assertTrue(aws._artist_photo_backfill_state()["complete"])

    def test_rate_limit_pauses_for_retry_after_then_retries_the_same_artist(self):
        aws._artist_photo_cooldown_until[0] = time.monotonic() + 42
        cancel = _Cancel()
        result, log, step = self._run([A], {A: ["rate_limited", "verified"]}, cancel)
        self.assertEqual(result["verified"], 1)
        self.assertEqual(step.call_count, 2)
        self.assertTrue(41 <= cancel.waited[0] <= 42)
        self.assertTrue(any("Rate limited" in line for line in log))

    def test_rate_limit_pauses_are_bounded(self):
        with mock.patch.object(ms, "_BACKFILL_RATE_LIMIT_MAX_SECONDS", 3):
            result, _, step = self._run([A], {A: ["rate_limited"] * 10})
        self.assertEqual(result["failed"], 1)
        self.assertFalse(result["complete"])
        self.assertLess(step.call_count, 10)

    def test_defers_behind_import_clean_all_and_find_music_but_bounded(self):
        for jtype, category in (("import-folder", ""), ("maintenance-runner", "Cleanup"),
                                ("acquisition-queue-build", "acquisition"), ("x", "import")):
            with self.subTest(jtype=jtype):
                blocker = mock.Mock(status="running", label="Busy", metadata={"type": jtype, "category": category})
                cancel = _Cancel()
                with mock.patch.object(ms.jobs, "all", return_value=[blocker]), \
                        mock.patch.object(ms, "_BACKFILL_DEFER_MAX_SECONDS", 90), \
                        mock.patch.object(ms, "_BACKFILL_DEFER_POLL_SECONDS", 30):
                    result, _, _ = self._run([A, B], {A: ["verified"], B: ["verified"]}, cancel)
                self.assertEqual(cancel.waited, [30, 30, 30])  # 90 s in total, then it runs anyway
                self.assertEqual(result["verified"], 2)

    def test_does_not_defer_behind_itself_or_unrelated_jobs(self):
        others = [mock.Mock(status="running", label="me", metadata={"type": ms.ARTIST_PHOTO_BACKFILL_JOB_TYPE}),
                  mock.Mock(status="running", label="scan", metadata={"type": "dedup-scan"}),
                  mock.Mock(status="success", label="old", metadata={"type": "import-folder"})]
        cancel = _Cancel()
        with mock.patch.object(ms.jobs, "all", return_value=others):
            self._run([A], {A: ["verified"]}, cancel)
        self.assertEqual(cancel.waited, [])

    def test_cancel_stops_and_never_completes(self):
        cancel = _Cancel()
        cancel.requested = True
        result, log, step = self._run([A, B], {A: ["verified"], B: ["verified"]}, cancel)
        step.assert_not_called()
        self.assertFalse(result["complete"])
        self.assertEqual(result["remaining"], 2)


class _FakeProviders:
    def __init__(self):
        self.calls = []
        self.routes = {"musicbrainz.org": _mb(discogs=False), "www.wikidata.org": _CLAIMS,
                       "commons.wikimedia.org": _commons(), "upload.wikimedia.org": _jpeg()}

    @contextlib.contextmanager
    def opened_public(self, provider, url, **kw):
        self.calls.append(url)
        allow = kw.get("allow_url")
        if allow is not None and not allow(url):
            from backend.security import OutboundPolicyError
            raise OutboundPolicyError("refused")
        body = self.routes.get(url.split("/")[2])
        if isinstance(body, BaseException):
            raise body
        if body is None:
            raise _http(404)
        yield _Resp(body if isinstance(body, bytes) else json.dumps(body).encode())


class BackfillStepTests(_Base):
    """_backfill_artist_photo against faked providers (no network, no keys)."""

    def setUp(self):
        super().setUp()
        self.fake = _FakeProviders()
        p = mock.patch.object(aws.provider_boundary, "opened_public", side_effect=self.fake.opened_public)
        p.start()
        self.addCleanup(p.stop)

    def test_success(self):
        self.assertEqual(aws._backfill_artist_photo(MBID), "verified")
        self.assertTrue(aws._verified_artist_photo_file(MBID)[0])

    def test_provider_down_and_timeout_are_failed_not_miss(self):
        for exc in (urllib.error.URLError("down"), _http(503), TimeoutError()):
            with self.subTest(exc=exc):
                for f in (self.root / "verified").glob("*"):
                    f.unlink()
                self.fake.routes["musicbrainz.org"] = exc
                self.assertEqual(aws._backfill_artist_photo(MBID), "failed")

    def test_rate_limited(self):
        self.fake.routes["musicbrainz.org"] = urllib.error.HTTPError(
            "https://x", 429, "x", {"Retry-After": "5"}, io.BytesIO(b""))
        self.assertEqual(aws._backfill_artist_photo(MBID), "rate_limited")

    def test_bad_data(self):
        self.fake.routes["musicbrainz.org"] = b"{not json"
        self.assertEqual(aws._backfill_artist_photo(MBID), "failed")  # malformed: retried later
        for f in (self.root / "verified").glob("*"):
            f.unlink()
        self.fake.routes["musicbrainz.org"] = _mb()
        self.fake.routes["commons.wikimedia.org"] = _commons("cc-by-nc-4.0", "CC BY-NC 4.0")
        self.assertEqual(aws._backfill_artist_photo(MBID), "miss")  # non-free: a verified "no photo"
        for f in (self.root / "verified").glob("*"):
            f.unlink()
        self.fake.routes["commons.wikimedia.org"] = _commons()
        self.fake.routes["upload.wikimedia.org"] = b"not an image"
        self.assertEqual(aws._backfill_artist_photo(MBID), "miss")  # not an image: nothing cached as a photo
        self.assertEqual(aws._verified_artist_photo_file(MBID), ("", ""))

    def test_resume_skips_cached_photos_and_fresh_misses(self):
        self.assertEqual(aws._backfill_artist_photo(MBID), "verified")
        aws._artist_image_cache_write_meta(A, {"mbid": A, "miss": True, "transient": False, "checked_at": time.time()})
        aws._artist_image_cache_write_meta(B, {"mbid": B, "miss": True, "transient": True, "checked_at": time.time()})
        self.fake.calls.clear()
        self.assertEqual([aws._backfill_artist_photo(m) for m in (MBID, A, B)], ["verified", "miss", "failed"])
        self.assertEqual(self.fake.calls, [])  # nothing re-asked

    def test_waits_for_a_page_request_lookup_instead_of_skipping(self):
        aws._artist_photo_lock.acquire()
        threading.Timer(0.2, aws._artist_photo_lock.release).start()
        self.assertEqual(aws._backfill_artist_photo(MBID), "verified")


class EmptyOrUnreadableLibraryTests(_Base):
    """QA N3: a run that saw no artists, or could not read MUSIC_ROOT, never switches over."""

    def test_empty_artist_list_never_sets_complete(self):
        self._write_legacy()
        with mock.patch.object(aws, "_library_artist_mbids", return_value=[]):
            result = ms._artist_photo_backfill_run([], _Cancel(), lambda **kw: None)
        self.assertFalse(result["complete"])
        self.assertFalse(aws._artist_photo_backfill_state().get("complete"))
        self.assertFalse(aws.artist_photo_verified_only())

    def test_unreadable_music_root_fails_the_run_instead_of_completing(self):
        from tests.test_projected_reads import _Adapter
        from backend.beets_adapter import StockBeetsLibrary
        self._write_legacy()
        with mock.patch.object(aws, "lib", StockBeetsLibrary(_Adapter([], [], True))), \
                mock.patch.object(aws, "MUSIC_ROOT", self.root / "missing-music-root"):
            with self.assertRaises(OSError):
                ms._artist_photo_backfill_run([], _Cancel(), lambda **kw: None)
        self.assertFalse(aws._artist_photo_backfill_state().get("complete"))
        self.assertFalse(aws.artist_photo_verified_only())


class LibraryMbidWalkTests(_Base):
    """The backfill walks verified Artist MBIDs only: never a name."""

    def _mbids(self, albums, folders=()):
        from tests.test_projected_reads import _Adapter
        from backend.beets_adapter import StockBeetsLibrary
        music = self.root / "music"
        music.mkdir()
        for name in folders:
            (music / name).mkdir()
        (music / f"loose file ({C}).txt").write_text("x")
        with mock.patch.object(aws, "lib", StockBeetsLibrary(_Adapter([], albums, True))), \
                mock.patch.object(aws, "MUSIC_ROOT", music):
            return aws._library_artist_mbids()

    def test_no_name_only_matching(self):
        albums = [{"id": 1, "albumartist": "Nirvana", "artist": "Nirvana"},        # name only
                  {"id": 2, "albumartist": "A & B", "mb_albumartistid": A, "mb_albumartistids": f"{A};{B}"},
                  {"id": 3, "albumartist": "Various Artists", "mb_albumartistid": "89ad4ac3-39f7-470e-963a-56509c546377"},
                  {"id": 4, "albumartist": "10X", "mb_albumartistid": MBID.upper()}]
        self.assertEqual(self._mbids(albums, folders=("Nirvana", f"Björk ({B})", "Bad (not-an-mbid)")),
                         sorted([MBID, B]))

    def test_dedupes_ids_from_albums_and_folders(self):
        albums = [{"id": 1, "albumartist": "10X", "mb_albumartistid": MBID},
                  {"id": 2, "albumartist": "10X", "mb_albumartistid": MBID}]
        self.assertEqual(self._mbids(albums, folders=(f"10X ({MBID})",)), [MBID])


class BackfillJobStoreTests(_Base):
    def test_dedupe_one_running_job(self):
        gate = threading.Event()

        def _blocking(log, cancel, update_state):
            gate.wait(5)
            return {"ok": True}

        with mock.patch.object(ms, "_artist_photo_backfill_run", _blocking):
            first, already = ms.start_artist_photo_backfill()
            second, again = ms.start_artist_photo_backfill()
            gate.set()
        self.assertFalse(already)
        self.assertTrue(again)
        self.assertEqual(first.job_id, second.job_id)
        self.assertEqual(first.metadata["mutating"], False)
        for _ in range(50):
            if first.status != "running":
                break
            time.sleep(0.05)

    def test_tick_starts_only_before_the_switch(self):
        with mock.patch.object(ms, "start_artist_photo_backfill", return_value=("job", False)) as start:
            self.assertIsNone(ms._artist_photo_backfill_tick())  # no old cache: nothing to switch from
            self._write_legacy()
            aws._legacy_artist_cache_memo.clear()
            self.assertEqual(ms._artist_photo_backfill_tick(), "job")
            aws._artist_photo_backfill_save({"complete": True})
            self.assertIsNone(ms._artist_photo_backfill_tick())
        self.assertEqual(start.call_count, 1)


class BackfillQaEdgeTests(_Base):
    """QA (#1015 @ 35d38756): restart, 429 storm, sticky flag, stamps, no deletes."""

    def setUp(self):
        super().setUp()
        self.fake = _FakeProviders()
        p = mock.patch.object(aws.provider_boundary, "opened_public", side_effect=self.fake.opened_public)
        p.start()
        self.addCleanup(p.stop)

    def _job(self, mbids, cancel=None):
        with mock.patch.object(aws, "_library_artist_mbids", return_value=mbids):
            return ms._artist_photo_backfill_run([], cancel or _Cancel(), lambda **kw: None)

    def test_restart_mid_run_resumes_without_re_asking_and_then_completes(self):
        self._write_legacy()

        class _CancelAfterFirst(_Cancel):
            def __init__(self):
                super().__init__()
                self.checks = 0

            @property
            def requested(self):
                self.checks += 1
                return self.checks > 1  # first artist runs, then "the container stops"

        first = self._job([MBID, A], _CancelAfterFirst())
        self.assertEqual((first["verified"], first["remaining"], first["complete"]), (1, 1, False))
        self.assertFalse(aws.artist_photo_verified_only())
        self.fake.calls.clear()
        aws._artist_photo_backfill_complete_memo[0] = False
        aws._legacy_artist_cache_memo.clear()  # a new process
        self.fake.routes["musicbrainz.org"] = _http(404)  # A: MusicBrainz has no such artist -> verified miss
        second = self._job([MBID, A])
        self.assertTrue(second["complete"])
        self.assertTrue(all(urllib.parse.urlsplit(u).hostname == "musicbrainz.org" and A in u
                            for u in self.fake.calls), self.fake.calls)

    def test_429_storm_is_bounded_never_caches_a_miss_and_never_completes(self):
        self._write_legacy()
        self.fake.routes["musicbrainz.org"] = urllib.error.HTTPError(
            "https://x", 429, "x", {"Retry-After": "600"}, io.BytesIO(b""))
        mbids = sorted({f"{i:08d}-1111-1111-1111-111111111111" for i in range(30)})
        with mock.patch.object(ms, "_BACKFILL_RATE_LIMIT_MAX_SECONDS", 1200):
            result = self._job(mbids)
        # cooldown is never expired in simulated time: one request, then nothing
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual((result["failed"], result["complete"]), (30, False))
        self.assertFalse(list((self.root / "verified").glob("*-1111-*.json")))
        self.assertFalse(aws.artist_photo_verified_only())

    def test_beets_read_failure_never_sets_complete(self):
        self._write_legacy()
        with mock.patch.object(aws, "_library_artist_mbids", side_effect=RuntimeError("beets down")):
            with self.assertRaises(RuntimeError):
                ms._artist_photo_backfill_run([], _Cancel(), lambda **kw: None)
        self.assertFalse(aws._artist_photo_backfill_state().get("complete"))
        self.assertFalse(aws.artist_photo_verified_only())

    def test_legacy_files_survive_a_full_run_and_the_switch(self):
        key = self._write_legacy()
        before = sorted(p.name for p in self.root.iterdir() if p.is_file())
        self.assertTrue(self._job([MBID])["complete"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.is_file()), before)
        self.assertEqual(aws._legacy_artist_photo_file(key), ("", ""))

    def test_malformed_folder_stamps_contribute_nothing(self):
        from tests.test_projected_reads import _Adapter
        from backend.beets_adapter import StockBeetsLibrary
        music = self.root / "music"
        music.mkdir()
        good = "44444444-4444-4444-4444-444444444444"
        for name in (f"Lidarr Only ({good.upper()})", "Short (1234-5678)", f"Trailing ({A}) extra",
                     f"No Parens {B}", f"Bad Hex (zzzzzzzz-{A[9:]})", f"Too Long ({A}0)", "()", f"Brace {{{C}}}"):
            (music / name).mkdir()
        with mock.patch.object(aws, "lib", StockBeetsLibrary(_Adapter([], [], True))), \
                mock.patch.object(aws, "MUSIC_ROOT", music):
            self.assertEqual(aws._library_artist_mbids(), sorted([good, C]))

    def test_auto_gate_without_legacy_files_serves_nothing_old(self):
        (self.root / "verified").mkdir()
        (self.root / "verified" / f"{A}.json").write_text("{}", encoding="utf-8")
        (self.root / "notes.json").write_text("{}", encoding="utf-8")  # not a legacy key
        self.assertTrue(aws.artist_photo_verified_only())
        self.assertIsNone(ms._artist_photo_backfill_tick())


if __name__ == "__main__":
    unittest.main()
