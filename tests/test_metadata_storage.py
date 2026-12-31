"""Phase 0 of the local-first metadata store: the read-only storage report
(GET /api/metadata/storage), per-caller provider call counts, and
stale-if-error for MusicBrainz release tracklists. Synthetic trees only; no
network."""
import functools
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import backend.metadata_storage as ms
import backend.provider_boundary as pb

app_module = routes_jobs = job_engine = matching_service = None


def setUpModule():
    # Deferred: test_ai_batch_retry_race must be the first to import app.
    global app_module, routes_jobs, job_engine, matching_service
    import app as app_module
    import backend.matching_service as matching_service
    import job_engine
    import routes_jobs


def _write(path: Path, data: bytes, mtime: float = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _can_symlink(tmp: Path) -> bool:
    try:
        os.symlink(tmp / "nowhere", tmp / ".probe")
        os.remove(tmp / ".probe")
        return True
    except (OSError, NotImplementedError):
        return False


class ScanLocationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "metadata"
        cover = b"\xff\xd8" + b"A" * 500
        _write(self.root / "release-art" / "ab" / "one.jpg", cover, mtime=1_000_000)
        _write(self.root / "release-art" / "cd" / "two.jpg", cover)
        _write(self.root / "artist-images" / "x.jpg", cover, mtime=2_000_000_000)
        _write(self.root / "artist-images" / "same-size-different.jpg", b"\xff\xd8" + b"B" * 500)
        _write(self.root / "mb-release-tracklists" / "11" / "a.json", b'{"ts": 1}')
        _write(self.root / "mb-release-tracklists" / "22" / "b.json", b'{"ts": 1}')
        _write(self.root / "mb-release-tracklists" / "11" / "a.123.tmp", b"partial")
        _write(self.root / "acoustid" / "empty.json", b"")
        _write(self.root / "art-repair-last.json", b'{"ok": true}')
        _write(self.root / "album-art-rebuild-trash" / "20261201-010101" / "cover.jpg", cover)
        _write(self.root / "album-folder-cleanup-trash" / "20261202-010101" / "a" / "song.flac", b"F" * 64)

    def _scan(self, **kw):
        return ms.scan_location("metadata_cache", self.root, trash=ms.TRASH_DIRS, **kw)

    def _store(self, report, name):
        return next(s for s in report["stores"] if s["name"] == name)

    def test_sizes_counts_duplicates_orphans_and_age(self):
        report = self._scan()
        self.assertTrue(report["present"])
        self.assertEqual(report["files"], 11)
        art = self._store(report, "release-art")
        self.assertEqual((art["files"], art["bytes"]), (2, 1004))
        self.assertEqual(art["by_type"]["image"]["files"], 2)
        self.assertEqual(art["oldest_mtime"], 1_000_000)
        images = report["duplicates"]["image"]
        # Three identical covers outside trash: one group, two redundant copies,
        # across two stores. The same-size different image is not a duplicate.
        self.assertEqual((images["groups"], images["redundant_files"], images["redundant_bytes"]), (1, 2, 1004))
        self.assertEqual(images["cross_store_groups"], 1)
        self.assertEqual(self._store(report, "artist-images")["duplicate_files"], 1)
        self.assertEqual(report["duplicates"]["json"]["groups"], 1)
        tracklists = self._store(report, "mb-release-tracklists")
        self.assertEqual(tracklists["orphans"]["temp_files"], 1)
        self.assertEqual(self._store(report, "acoustid")["orphans"]["empty_files"], 1)
        self.assertEqual(self._store(report, "(root files)")["files"], 1)
        group = report["duplicates"]["largest_groups"][0]
        self.assertEqual(sorted(group["paths"]),
                         ["artist-images/x.jpg", "release-art/ab/one.jpg", "release-art/cd/two.jpg"])

    def test_trash_is_counted_never_hashed_or_listed(self):
        report = self._scan()
        trash = self._store(report, "album-art-rebuild-trash")
        self.assertEqual((trash["kind"], trash["files"], trash["batches"]), ("trash", 1, 1))
        self.assertEqual(self._store(report, "album-folder-cleanup-trash")["files"], 1)
        text = json.dumps(report)
        self.assertNotIn("cover.jpg", text)
        self.assertNotIn("song.flac", text)
        # The identical trash cover did not join the duplicate group.
        self.assertEqual(report["duplicates"]["largest_groups"][0]["copies"], 3)

    def test_no_contents_and_no_absolute_paths(self):
        text = json.dumps(self._scan())
        self.assertNotIn(str(self.root), text)
        self.assertNotIn(str(self.root).replace("\\", "/"), text)
        self.assertNotIn("AAAA", text)

    def test_symlinks_are_never_followed(self):
        outside = self.root.parent / "outside"
        _write(outside / "secret.jpg", b"\xff\xd8" + b"A" * 500)
        if not _can_symlink(self.root.parent):
            self.skipTest("symlinks not permitted here")
        os.symlink(outside / "secret.jpg", self.root / "artist-images" / "link.jpg")
        os.symlink(outside, self.root / "release-art" / "linkdir", target_is_directory=True)
        os.symlink(outside, self.root / "linked-store", target_is_directory=True)
        report = self._scan()
        self.assertEqual(self._store(report, "artist-images")["symlinks_skipped"], 1)
        self.assertEqual(self._store(report, "release-art")["symlinks_skipped"], 1)
        linked = self._store(report, "linked-store")
        self.assertEqual((linked["files"], linked["symlinks_skipped"]), (0, 1))
        self.assertEqual(report["duplicates"]["image"]["redundant_files"], 2)
        self.assertNotIn("secret.jpg", json.dumps(report))

    def test_unreadable_entries_are_counted_not_fatal(self):
        real_lstat, real_open = os.lstat, os.open

        def lstat(path, *a, **kw):
            if str(path).endswith("same-size-different.jpg"):
                raise PermissionError("denied")
            return real_lstat(path, *a, **kw)

        def opener(path, *a, **kw):
            if str(path).endswith("two.jpg"):
                raise PermissionError("denied")
            return real_open(path, *a, **kw)

        with mock.patch.object(ms.os, "lstat", side_effect=lstat), mock.patch.object(ms.os, "open", side_effect=opener):
            report = self._scan()
        self.assertEqual(self._store(report, "artist-images")["unreadable"], 1)
        self.assertEqual(report["duplicates"]["unhashable"], 1)
        self.assertEqual(report["duplicates"]["image"]["redundant_files"], 1)

    def test_missing_root(self):
        self.assertFalse(ms.scan_location("x", self.root / "nope")["present"])

    def test_file_budget_marks_truncated(self):
        self.assertTrue(self._scan(max_files=3)["truncated"])
        self.assertFalse(self._scan()["truncated"])

    def test_budget_exactly_reached_is_not_truncated(self):
        # 11 files: a budget of exactly 11 scans everything; 10 skips one.
        full = self._scan(max_files=11)
        self.assertFalse(full["truncated"])
        self.assertEqual(full["files"], 11)
        short = self._scan(max_files=10)
        self.assertTrue(short["truncated"])
        self.assertEqual(short["files"], 10)

    def test_budget_applies_to_top_level_files(self):
        # Only the loose top-level file is left once the folders spent the budget.
        report = ms.scan_location("web_manager_data", self.root, ["release-art", "art-repair-last.json"], max_files=2)
        self.assertTrue(report["truncated"])
        self.assertEqual(report["files"], 2)
        root_file = next(s for s in report["stores"] if s["name"] == "art-repair-last.json")
        self.assertEqual(root_file["files"], 0)

    def test_cancel(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(RuntimeError):
            self._scan(cancel=cancel)


class WebManagerDataAllowlistTests(unittest.TestCase):
    def test_only_allowlisted_entries_are_touched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / ".auth_token", b"x" * 40)
            _write(root / "app_settings.json", b'{"k": 1}')
            _write(root / "canonical_artist_names.json", b'{"k": 1}')
            _write(root / "untracked_inventory" / "untracked_inventory_summary.json", b"{}")
            seen = []
            real_lstat = os.lstat
            with mock.patch.object(ms.os, "lstat", side_effect=lambda p, *a, **k: seen.append(str(p)) or real_lstat(p, *a, **k)):
                report = ms.scan_location("web_manager_data", root, ms.WEB_MANAGER_DATA_FILES)
        self.assertEqual(report["files"], 2)
        text = json.dumps(report)
        self.assertNotIn(".auth_token", text)
        self.assertNotIn("app_settings", text)
        self.assertFalse(any(p.endswith((".auth_token", "app_settings.json")) for p in seen))
        names = {s["name"]: s for s in report["stores"]}
        self.assertTrue(names["canonical_artist_names.json"]["present"])
        self.assertFalse(names["recent_imports.json"]["present"])


class StorageRouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "cache"
        self.data = Path(tmp.name) / "data"
        _write(self.cache / "release-art" / "a.jpg", b"\xff\xd8xx")
        _write(self.data / "canonical_artist_names.json", b"{}")
        _write(self.data / ".auth_token", b"y" * 40)
        self.store = job_engine.JobStore()
        self.addCleanup(self.store.close)
        for patcher in (mock.patch.object(routes_jobs, "jobs", self.store),
                        mock.patch.object(routes_jobs, "METADATA_CACHE_ROOT", self.cache),
                        mock.patch.object(routes_jobs, "WEB_MANAGER_DATA_DIR", self.data),
                        mock.patch.dict(ms._STATE, {"report": None, "job_id": None})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = app_module.app.test_client()

    def _wait(self, job_id):
        deadline = time.time() + 10
        while self.store.get(job_id).status == "running" and time.time() < deadline:
            time.sleep(0.02)

    def test_auth_required(self):
        from backend.auth_service import _AUTH_PUBLIC_ENDPOINTS
        self.assertNotIn(("GET", "metadata_storage_report"), _AUTH_PUBLIC_ENDPOINTS)
        try:
            from tests._app_family import patch_app_family
        except ImportError:  # pragma: no cover
            from _app_family import patch_app_family
        with patch_app_family("app", "_security_auth_disabled", return_value=False):
            res = self.client.get("/api/metadata/storage")
        self.assertIn(res.status_code, (401, 503))
        self.assertIsNone(ms.last_report())
        self.assertIsNone(ms.job_id())

    def test_scan_runs_as_one_job_and_report_is_cached(self):
        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}):
            first = self.client.get("/api/metadata/storage").get_json()
            self.assertIsNone(first["report"])
            job_id = first["job"]["id"]
            self._wait(job_id)
            self.assertEqual(self.store.get(job_id).status, "success")
            second = self.client.get("/api/metadata/storage").get_json()
            self.assertIsNone(second["job"])  # cached: no new scan
            report = second["report"]
            refreshed = self.client.get("/api/metadata/storage?refresh=1").get_json()
            self.assertNotEqual(refreshed["job"]["id"], job_id)
            self._wait(refreshed["job"]["id"])
        self.assertEqual(report["totals"]["files"], 2)
        text = json.dumps(report)
        self.assertNotIn(".auth_token", text)
        self.assertNotIn(str(self.cache), text)
        meta = self.store.get(job_id).metadata
        self.assertFalse(meta["mutating"])
        self.assertFalse(meta["transaction"])

    def test_response_describes_the_state_before_a_scan_that_finishes_first(self):
        # A tiny scan can finish on its job thread before the request thread
        # builds its response (the CI flake on a loaded runner). Force that
        # ordering: the response must still describe the state it acted on.
        real_start = self.store.start_python

        def start_and_finish(*args, **kwargs):
            job = real_start(*args, **kwargs)
            self._wait(job.job_id)
            return job

        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}), \
                mock.patch.object(self.store, "start_python", side_effect=start_and_finish):
            first = self.client.get("/api/metadata/storage").get_json()
        self.assertIsNone(first["report"])
        self.assertIsNotNone(first["job"])
        self.assertIsNotNone(ms.last_report())  # the scan did finish


class CallerTaggingTests(unittest.TestCase):
    def setUp(self):
        pb.reset_provider_health()
        self.addCleanup(pb.reset_provider_health)

    def test_outside_request_and_job(self):
        pb._record("musicbrainz", pb.ProviderOutcome.CONFIRMED, attempts=2)
        self.assertEqual(pb.provider_calls_by_caller(),
                         {"musicbrainz": {"unattributed": {"calls": 1, "failures": 0, "retries": 1}}})

    def test_request_endpoint(self):
        with app_module.app.test_request_context("/api/providers/health"):
            pb._record("discogs", pb.ProviderOutcome.UNAVAILABLE, attempts=1, status_code=503)
        self.assertEqual(pb.provider_calls_by_caller()["discogs"],
                         {"request:providers_health": {"calls": 1, "failures": 1, "retries": 0}})

    def test_job_type_and_label_fallback(self):
        store = job_engine.JobStore()
        self.addCleanup(store.close)
        a = store.start_python(lambda log: pb._record("musicbrainz", pb.ProviderOutcome.NO_RESULT, attempts=1),
                               label="x", metadata={"type": "acquisition-queue-build", "mutating": False})
        b = store.start_python(lambda log: pb._record("musicbrainz", pb.ProviderOutcome.CONFIRMED, attempts=1),
                               label="Find Music: Some Artist", metadata={"mutating": False})
        for job in (a, b):
            deadline = time.time() + 5
            while job.status == "running" and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual(set(pb.provider_calls_by_caller()["musicbrainz"]),
                         {"job:acquisition-queue-build", "job:Find Music"})

    def test_callers_per_provider_are_bounded(self):
        with mock.patch.object(pb, "_MAX_CALLERS_PER_PROVIDER", 2), \
                mock.patch.object(pb, "current_caller", side_effect=["a", "b", "c", "d"]):
            for _ in range(4):
                pb._record("plex", pb.ProviderOutcome.CONFIRMED, attempts=1)
        self.assertEqual(pb.provider_calls_by_caller()["plex"]["other"]["calls"], 2)

    def test_health_route_exposes_by_caller(self):
        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}):
            pb._record("lidarr", pb.ProviderOutcome.CONFIRMED, attempts=1)
            body = app_module.app.test_client().get("/api/providers/health").get_json()
        self.assertEqual(body["by_caller"]["lidarr"]["unattributed"]["calls"], 1)


class StaleIfErrorTests(unittest.TestCase):
    MBID = "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache_dir = Path(tmp.name)
        fast_retry = functools.partial(pb.call_with_retry, sleep=lambda _s: None)
        for patcher in (mock.patch.object(matching_service, "_MB_RELEASE_TRACKLIST_CACHE_DIR", self.cache_dir),
                        mock.patch.object(matching_service, "_MB_RELEASE_TRACKLIST_DISK_CACHE_TTL", 60),
                        mock.patch.dict(matching_service._MB_RELEASE_TRACKLIST_CACHE, clear=True),
                        mock.patch.object(pb, "call_with_retry", fast_retry),
                        mock.patch.dict(pb.POLICIES, {"musicbrainz": pb.ProviderPolicy(1, 0.0)})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _store_copy(self, age_seconds):
        payload = {"ok": True, "tracks": [{"title": "T"}], "release_artist": "A",
                   "beets_release": {"artist": "A", "media": []}}
        path = matching_service._mb_release_tracklist_cache_path(self.MBID)
        _write(path, json.dumps({"ts": time.time() - age_seconds, "payload": payload}).encode())

    def _fetch(self, effect):
        with mock.patch.object(pb.urllib.request, "urlopen", side_effect=effect) as urlopen:
            return matching_service._fetch_mb_release_tracklist(self.MBID), urlopen

    def test_transient_failure_serves_expired_copy(self):
        self._store_copy(age_seconds=3600)
        for effect in (TimeoutError("slow"),
                       urllib.error.HTTPError("u", 503, "down", {}, None),
                       urllib.error.HTTPError("u", 429, "slow down", {}, None)):
            with self.subTest(effect=effect):
                matching_service._MB_RELEASE_TRACKLIST_CACHE.clear()
                result, _ = self._fetch(effect)
                self.assertTrue(result["ok"])
                self.assertTrue(result["stale"])
                self.assertEqual(result["tracks"], [{"title": "T"}])

    def test_outage_is_held_in_memory_not_retried_each_call(self):
        self._store_copy(age_seconds=3600)
        self._fetch(TimeoutError("slow"))
        result, urlopen = self._fetch(TimeoutError("slow"))
        self.assertTrue(result["stale"])
        urlopen.assert_not_called()

    def test_definitive_miss_never_serves_stale(self):
        self._store_copy(age_seconds=3600)
        for effect in (urllib.error.HTTPError("u", 404, "gone", {}, None),
                       urllib.error.HTTPError("u", 401, "auth", {}, None)):
            with self.subTest(effect=effect):
                matching_service._MB_RELEASE_TRACKLIST_CACHE.clear()
                result, _ = self._fetch(effect)
                self.assertFalse(result["ok"])
                self.assertNotIn("stale", result)

    def test_transient_failure_without_copy_reports_failure(self):
        result, _ = self._fetch(TimeoutError("slow"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "transient_error")

    def test_fresh_copy_needs_no_provider(self):
        self._store_copy(age_seconds=1)
        result, urlopen = self._fetch(TimeoutError("slow"))
        self.assertTrue(result["ok"])
        self.assertNotIn("stale", result)
        urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
