"""The Library snapshot (ARCH-031): one full walk a day, targeted updates for
changes, persistence across restarts, bounded retries and deferral, and the
outside-change signals (top-level folder dates, Lidarr import history).

Synthetic library on a temp folder; Beets is faked; jobs run on a real
JobStore in a temp folder so the dedupe key is the real one."""
import gzip
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

import backend.app_runtime as runtime
import backend.library_service as ls
import backend.library_snapshot as snap
from backend.beets_adapter import RemoteAlbum, RemoteItem
from job_engine import JobStore


def _wait(job, timeout=10.0):
    deadline = time.monotonic() + timeout
    while job.status == "running" and time.monotonic() < deadline:
        time.sleep(0.01)
    return job.status


class SnapshotHarness(unittest.TestCase):
    """A music folder with 3 artists x 2 albums x 2 tracks, all in Beets."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "music"
        self.root.mkdir()
        self.items, self.albums = [], []
        iid = aid = 0
        for a in range(3):
            artist = f"Artist {a}"
            for b in range(2):
                aid += 1
                folder = self.root / artist / f"Album {b}"
                folder.mkdir(parents=True)
                self.albums.append({"id": aid, "albumartist": artist, "album": f"Album {b}", "mb_albumid": f"m{aid}"})
                for t in range(2):
                    iid += 1
                    rel = f"{artist}/Album {b}/0{t + 1}.flac"
                    (self.root / rel).touch()
                    self.items.append({"id": iid, "album_id": aid, "path": rel, "title": f"T{iid}", "track": t + 1,
                                       "disc": 1, "tracktotal": 2, "albumartist": artist, "artist": artist,
                                       "album": f"Album {b}", "year": 2000})
        fake = mock.Mock()
        fake.items.side_effect = lambda q=None, fields=None: [RemoteItem(dict(r)) for r in self.items]
        fake.albums.side_effect = lambda q=None, fields=None: [RemoteAlbum(dict(r), adapter=object())
                                                               for r in self.albums]
        self.lib = fake
        self.store = JobStore(persistence_dir=base / "jobs")
        self.addCleanup(self.store.close)
        self.snap_dir = base / "snapshot"
        env = {k: "" for k in ("LIBRARY_SNAPSHOT_AUTO", "LIBRARY_SNAPSHOT_FULL_TIME",
                               "LIBRARY_SNAPSHOT_DEFER_MAX_HOURS", "LIBRARY_SNAPSHOT_FOLDER_CHECK_MINUTES",
                               "LIBRARY_SNAPSHOT_LIDARR_POLL_MINUTES")}
        # The tests tick around the real clock: keep the daily walk 12 h away,
        # or it comes due mid-test when CI runs near the default time.
        self.full_time = env["LIBRARY_SNAPSHOT_FULL_TIME"] = time.strftime(
            "%H:%M", time.localtime(time.time() + 12 * 3600))
        for patcher in (mock.patch.object(ls, "MUSIC_ROOT", self.root),
                        mock.patch.object(runtime, "MUSIC_ROOT", self.root),
                        mock.patch.object(ls, "lib", fake),
                        mock.patch.object(ls, "jobs", self.store),
                        mock.patch.object(ls, "_load_pending_reviews", return_value=[]),
                        mock.patch.object(ls, "_attach_artist_image_cache_urls", lambda artists: None),
                        mock.patch.object(snap, "SNAPSHOT_FILE", self.snap_dir / "snapshot.json.gz"),
                        mock.patch.object(snap, "STATE_FILE", self.snap_dir / "state.json"),
                        mock.patch.object(runtime, "LIDARR_KEY", ""),
                        mock.patch.dict(os.environ, env)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.restart(persist=True)
        self.addCleanup(self.restart, persist=False)

    def restart(self, persist=True):
        """What a new process starts with (the files under snap_dir survive)."""
        ls.library_cache.invalidate()
        ls._snapshot_store.update(listings={}, item_paths={}, top_mtimes={}, full_built_at=0.0)
        ls._snapshot_runtime.update(loaded=False, persist=persist, state={}, last_targeted_at=0.0,
                                    targeted_failures=0)

    def run_update(self, scope, trigger="test"):
        log = []
        with ls._snapshot_walk_lock:
            return ls._run_library_snapshot_update(scope, trigger, log)

    def full(self):
        return self.run_update("full")

    def cards(self):
        payload = ls.library_cache.snapshot()[0]
        return {(a["name"], al["album"]): al for a in payload["artists"] for al in a["albums"]}

    def state(self):
        return ls._snapshot_runtime["state"]

    def tick(self, now):
        out = ls._library_snapshot_tick(now=now)
        for job in self.store.all():
            _wait(job)
        return out

    def last_job(self):
        return sorted(self.store.all(), key=lambda j: j.started_at or 0)[-1]


class FullWalkAndScheduleTests(SnapshotHarness):
    def test_first_start_builds_in_the_background(self):
        self.assertEqual(self.tick(time.time()), "started-initial")
        job = self.last_job()
        self.assertEqual(job.status, "success")
        self.assertEqual((job.metadata["scope"], job.metadata["trigger"], job.metadata["mutating"]),
                         ("full", "initial", False))
        self.assertTrue(job.label.startswith("Library disk reconciliation"))  # e2e 05-jobs matches the prefix
        self.assertEqual(len(self.cards()), 6)
        run = self.state()["last_run"]
        self.assertEqual((run["scope"], run["status"]), ("full", "success"))
        self.assertGreaterEqual(run["folders_examined"], 1 + 3 + 6)
        self.assertGreater(snap.snapshot_file_size(), 0)

    def test_scheduled_full_walk_runs_once_at_its_time(self):
        self.full()
        due = float(self.state()["next_full_at"])
        self.assertEqual(self.tick(due - 60), "idle")
        self.assertEqual(self.tick(due + 1), "full-started")
        job = self.last_job()
        self.assertEqual((job.metadata["scope"], job.metadata["trigger"]), ("full", "scheduled"))
        nxt = float(self.state()["next_full_at"])
        self.assertGreater(nxt, due + 3600)  # the next day's slot, not again now
        self.assertEqual(self.tick(due + 120), "idle")

    def test_next_daily_uses_the_configured_local_time(self):
        os.environ["LIBRARY_SNAPSHOT_FULL_TIME"] = "23:30"
        self.assertEqual(snap.full_time(), (23, 30))
        base = time.mktime((2026, 6, 1, 12, 0, 0, 0, 0, -1))
        self.assertEqual(time.localtime(snap.next_daily(base, *snap.full_time()))[3:5], (23, 30))
        os.environ["LIBRARY_SNAPSHOT_FULL_TIME"] = "25:99"
        self.assertEqual(snap.full_time(), (4, 0))  # invalid: the default, with a warning

    def test_auto_off_skips_the_schedule_but_not_a_manual_rescan(self):
        self.full()
        os.environ["LIBRARY_SNAPSHOT_AUTO"] = "0"
        due = float(self.state()["next_full_at"])
        self.assertEqual(self.tick(due + 1), "idle")
        out = ls.request_library_full_rescan()
        self.assertEqual(out["status"], "started")
        _wait(self.last_job())
        self.assertEqual(self.last_job().metadata["trigger"], "manual")
        self.assertIsNone(self.state()["manual_requested_at"])


class RestartTests(SnapshotHarness):
    def test_restart_with_a_snapshot_serves_it_and_walks_nothing(self):
        self.full()
        before = self.cards()
        self.restart()
        with mock.patch.object(ls, "_build_library_payload", side_effect=AssertionError("walked at startup")):
            payload = ls.get_library_payload(block=False)
            self.assertIs(payload["reconciled"], True)
            self.assertEqual(payload["snapshot"]["status"], "ready")
            self.assertEqual(self.cards().keys(), before.keys())
            self.assertEqual(self.tick(time.time()), "idle")
        self.assertEqual(self.store.all(), [])

    def test_missed_daily_run_waits_for_the_next_slot(self):
        self.full()
        self.state()["next_full_at"] = time.time() - 3600  # due while the container was down
        ls._snapshot_save_state()
        self.restart()
        ls._ensure_snapshot_loaded()
        self.assertGreater(float(self.state()["next_full_at"]), time.time())
        self.assertEqual(self.tick(time.time()), "idle")

    def test_restart_without_a_snapshot_builds_one(self):
        self.restart()
        payload = ls.get_library_payload(block=False)
        self.assertEqual(payload["snapshot"]["status"], "initializing")
        self.assertIs(payload["reconciled"], False)
        self.assertEqual(self.tick(time.time()), "started-initial")
        self.assertEqual(ls.get_library_payload(block=False)["snapshot"]["status"], "ready")

    def test_snapshot_for_another_music_folder_or_format_is_ignored(self):
        self.full()
        record = json.loads(gzip.decompress(snap.SNAPSHOT_FILE.read_bytes()))
        self.assertEqual(record["music_root"], str(self.root))
        with mock.patch.object(runtime, "MUSIC_ROOT", Path("/elsewhere")):
            self.assertIsNone(snap.load_snapshot())
        snap.SNAPSHOT_FILE.write_bytes(b"not gzip")
        self.assertIsNone(snap.load_snapshot())

    def test_interrupted_walk_retries_with_backoff(self):
        self.full()
        self.state().update(full_running_since=time.time() - 30, last_run={"status": "running", "scope": "full"})
        ls._snapshot_save_state()
        self.restart()
        ls._ensure_snapshot_loaded()
        st = self.state()
        self.assertEqual((st["attempts"], st["last_run"]["status"]), (1, "interrupted"))
        retry_at = float(st["retry_at"])
        self.assertAlmostEqual(retry_at - time.time(), snap.RETRY_BASE_SECONDS, delta=5)
        self.assertEqual(self.tick(retry_at - 5), "idle")
        self.assertEqual(self.tick(retry_at + 1), "full-started")
        self.assertEqual(self.last_job().metadata["trigger"], "retry")
        self.assertEqual((self.state()["attempts"], self.state()["retry_at"]), (0, None))

    def test_failed_walks_back_off_and_stop(self):
        self.full()
        with mock.patch.object(ls, "_build_library_payload", side_effect=OSError("disk")):
            waits = []
            for _ in range(snap.RETRY_MAX_ATTEMPTS + 1):
                with self.assertRaises(OSError):
                    self.full()
                waits.append(self.state()["retry_at"])
        self.assertEqual([snap.retry_delay(n) for n in (1, 2, 3, 4)], [600.0, 1200.0, 2400.0, 4800.0])
        self.assertIsNone(waits[-1])  # exhausted: only the next day's run or a manual rescan
        self.assertEqual(self.state()["last_run"]["status"], "failed")
        self.assertIsNotNone(ls.library_cache.snapshot()[0])  # the old snapshot is still served


class TargetedUpdateTests(SnapshotHarness):
    def setUp(self):
        super().setUp()
        self.full()

    def test_import_rescans_only_the_new_folder(self):
        folder = self.root / "New Artist" / "Debut"
        folder.mkdir(parents=True)
        (folder / "01.flac").touch()
        self.items.append({"id": 100, "album_id": 50, "path": "New Artist/Debut/01.flac", "title": "Hi", "track": 1,
                           "disc": 1, "tracktotal": 1, "albumartist": "New Artist", "artist": "New Artist",
                           "album": "Debut", "year": 2026})
        self.albums.append({"id": 50, "albumartist": "New Artist", "album": "Debut", "mb_albumid": "m50"})
        ls._invalidate_lib_cache([str(folder)])  # what the import calls
        self.assertIsNotNone(ls.library_cache.snapshot()[0])  # never thrown away
        listed = []
        real = os.scandir

        def spy(path="."):
            listed.append(str(path).replace("\\", "/"))
            return real(path)

        with mock.patch("os.scandir", side_effect=spy):
            run = self.run_update("targeted", "change")
        self.assertIn(("New Artist", "Debut"), self.cards())
        self.assertEqual(run["changes"]["items_added"], 1)
        self.assertEqual(run["top_folders_rescanned"], 1)
        # The root plus the new artist and album folders; the other 3 artists are not read.
        self.assertEqual([p for p in listed if "/Artist " in p], [])
        self.assertTrue(any(p.endswith("/New Artist/Debut") for p in listed))

    def test_delete_and_move_are_found_from_beets_paths(self):
        for rel in ("Artist 1/Album 0/01.flac", "Artist 1/Album 0/02.flac"):
            (self.root / rel).unlink()
        (self.root / "Artist 1" / "Album 0").rmdir()
        self.items = [i for i in self.items if not i["path"].startswith("Artist 1/Album 0/")]
        moved = next(i for i in self.items if i["path"] == "Artist 2/Album 1/01.flac")
        (self.root / "Artist 0" / "Album 9").mkdir()
        os.replace(self.root / moved["path"], self.root / "Artist 0" / "Album 9" / "01.flac")
        moved["path"] = "Artist 0/Album 9/01.flac"
        ls._invalidate_lib_cache()  # no paths: the item diff finds the folders
        run = self.run_update("targeted", "change")
        self.assertEqual((run["changes"]["items_removed"], run["changes"]["items_moved"]), (2, 1))
        albums = self.cards()
        self.assertNotIn(("Artist 1", "Album 0"), albums)
        self.assertIn(("Artist 0", "Album 9"), albums)
        self.assertEqual(run["top_folders_rescanned"], 3)

    def test_metadata_change_reads_no_artist_folder(self):
        self.items[0]["title"] = "Renamed"
        ls._invalidate_lib_cache()
        run = self.run_update("targeted", "change")
        self.assertLessEqual(run["folders_examined"], 1)  # the root listing only
        titles = {t["title"] for al in self.cards().values() for t in al["tracks"]}
        self.assertIn("Renamed", titles)

    def test_change_during_a_walk_gets_exactly_one_follow_up(self):
        real = ls._build_library_payload

        def build(*a, **kw):
            ls._invalidate_lib_cache([str(self.root / "Artist 2")])  # lands mid-walk
            return real(*a, **kw)

        ls._invalidate_lib_cache([str(self.root / "Artist 0")])
        with mock.patch.object(ls, "_build_library_payload", side_effect=build):
            self.run_update("targeted", "change")
        self.assertTrue(ls.library_cache.has_pending())
        now = time.time() + 60
        self.assertEqual(self.tick(now), "started-targeted")
        self.assertFalse(ls.library_cache.has_pending())
        self.assertEqual(self.tick(now + 60), "idle")
        self.assertEqual(len(self.store.all()), 1)

    def test_failed_targeted_update_keeps_its_changes_and_backs_off(self):
        ls._invalidate_lib_cache([str(self.root / "Artist 0")])
        with mock.patch.object(ls, "_build_library_payload", side_effect=OSError("x")):
            with self.assertRaises(OSError):
                self.run_update("targeted", "change")
        self.assertTrue(ls.library_cache.has_pending())
        self.assertEqual(snap.targeted_gap(1), 40.0)
        self.assertEqual(snap.targeted_gap(99), 600.0)
        failed_at = ls._snapshot_runtime["last_targeted_at"]
        self.assertEqual(self.tick(failed_at + 30), "idle")  # inside the 40 s backoff
        self.assertEqual(self.tick(failed_at + 41), "started-targeted")


class PageLoadTests(SnapshotHarness):
    def test_page_loads_and_refreshes_never_start_a_full_walk(self):
        self.full()
        ls.library_cache.ts = time.time() - 30 * 86400  # however old
        with mock.patch.object(ls, "_build_library_payload", side_effect=AssertionError("walked on a request")), \
             mock.patch.object(self.store, "start_python", side_effect=AssertionError("started a job")):
            for i in range(200):
                payload = ls.get_library_payload(force=(i % 10 == 0), block=False)
        self.assertIs(payload["reconciled"], True)
        # refresh=1 queued a targeted update; the tick applies it, never a full walk.
        self.assertEqual(self.tick(time.time() + 60), "started-targeted")
        self.assertEqual(self.last_job().metadata["scope"], "targeted")

    def test_find_music_build_reuses_the_snapshot(self):
        self.full()
        with mock.patch.object(ls, "_build_library_payload", side_effect=AssertionError("walked again")):
            payload = ls.get_library_payload(force=True, include_disk_only=True)  # the acquisition call
        self.assertIs(payload["reconciled"], True)

    def test_find_music_without_a_snapshot_builds_it_once(self):
        calls = []
        real = ls._build_library_payload

        def build(*a, **kw):
            calls.append(1)
            return real(*a, **kw)

        with mock.patch.object(ls, "_build_library_payload", side_effect=build):
            ls.get_library_payload(include_disk_only=True)
            ls.get_library_payload(include_disk_only=True)
        self.assertEqual(len(calls), 1)


class DedupeAndDeferralTests(SnapshotHarness):
    def setUp(self):
        super().setUp()
        self.full()

    def _hold(self, metadata):
        """A running job until the returned event is set."""
        import threading
        release = threading.Event()
        job = self.store.start_python(lambda log, cancel=None: release.wait(10), label=metadata.get("type", "x"),
                                      metadata=metadata)
        self.addCleanup(release.set)
        return job, release

    def test_one_walk_at_a_time(self):
        _job, release = self._hold({"type": "library-snapshot", "dedupe_key": ls._SNAPSHOT_DEDUPE_KEY,
                                    "scope": "targeted"})
        self.assertIsNone(ls._start_library_snapshot_job("full", "manual"))
        ls._invalidate_lib_cache()
        self.assertEqual(ls._library_snapshot_tick(now=time.time() + 60), "running")
        self.assertEqual(ls.request_library_full_rescan()["status"], "queued")
        release.set()
        _wait(_job)
        self.assertEqual(self.tick(time.time() + 60), "full-started")  # the queued manual rescan
        self.assertEqual(self.last_job().metadata["trigger"], "manual")

    def test_manual_rescan_while_a_full_walk_runs(self):
        job, release = self._hold({"type": "library-snapshot", "dedupe_key": ls._SNAPSHOT_DEDUPE_KEY,
                                   "scope": "full"})
        out = ls.request_library_full_rescan()
        self.assertEqual((out["status"], out["job_id"]), ("already_running", job.job_id))
        release.set()

    def test_due_walk_defers_for_a_conflicting_job_then_runs_anyway(self):
        job, release = self._hold({"type": "maintenance-runner"})  # Clean All
        due = float(self.state()["next_full_at"])
        self.assertEqual(ls._library_snapshot_tick(now=due + 1), "deferred")
        self.assertEqual(self.state()["deferred_reason"], "maintenance-runner")
        status = ls.library_snapshot_status()
        self.assertEqual(status["deferred"]["until"], due + 1 + 3 * 3600)
        self.assertEqual(ls._library_snapshot_tick(now=due + 2 * 3600), "deferred")
        self.assertEqual(ls._library_snapshot_tick(now=due + 3 * 3600 + 2), "full-started")
        release.set()
        for j in self.store.all():
            _wait(j)
        self.assertIsNone(self.state()["deferred_since"])

    def test_import_job_also_defers(self):
        _job, _release = self._hold({"type": "import-run", "category": "import"})
        due = float(self.state()["next_full_at"])
        self.assertEqual(ls._library_snapshot_tick(now=due + 1), "deferred")


class FolderDateCheckTests(SnapshotHarness):
    def test_hourly_check_rescans_only_changed_artist_folders(self):
        self.full()
        now = time.time()
        self.state()["last_folder_check"] = {"at": now}
        self.assertEqual(self.tick(now + 600), "idle")  # not due yet
        later = (self.root / "Artist 1").stat().st_mtime + 100
        os.utime(self.root / "Artist 1", (later, later))
        self.assertEqual(self.tick(now + 3601), "started-targeted")
        self.assertEqual(self.state()["last_folder_check"]["changed"], 1)
        run = self.state()["last_run"]
        self.assertEqual((run["scope"], run["top_folders_rescanned"]), ("targeted", 1))

    def test_check_is_one_listing_of_the_top_level(self):
        listed = []
        real = os.scandir

        def spy(path="."):
            listed.append(str(path))
            return real(path)

        with mock.patch("os.scandir", side_effect=spy):
            mtimes = snap.top_level_mtimes(str(self.root))
        self.assertEqual(set(mtimes), {"Artist 0", "Artist 1", "Artist 2"})
        self.assertEqual(listed, [str(self.root)])


class LidarrPollTests(SnapshotHarness):
    def setUp(self):
        super().setUp()
        self.full()
        for patcher in (mock.patch.object(runtime, "LIDARR_KEY", "k"),
                        mock.patch.object(runtime, "LIDARR_URL", "http://lidarr.invalid:8686")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.state()["last_folder_check"] = {"at": time.time() + 10 ** 6}  # keep the date check out of it

    def _records(self):
        return [{"date": "2026-12-28T10:00:00Z", "eventType": "trackFileImported",
                 "artist": {"path": "/data/music/Artist 2"}, "data": {}},
                {"date": "2026-12-28T10:01:00Z", "eventType": "grabbed",  # not a disk change
                 "artist": {"path": "/data/music/Artist 0"}, "data": {}},
                {"date": "2026-12-28T10:02:00Z", "eventType": "trackFileDeleted",
                 "data": {"path": "/data/music/Artist 1/Album 0/01.flac"}}]

    def test_success_rescans_the_touched_artist_folders(self):
        with mock.patch.object(snap, "fetch_lidarr_history", return_value=self._records()) as fetch:
            self.assertEqual(self.tick(time.time() + 60), "started-targeted")
        fetch.assert_called_once()
        lid = self.state()["lidarr"]
        self.assertEqual((lid["last_error"], lid["last_touched"]), ("", ["Artist 1", "Artist 2"]))
        self.assertEqual(self.state()["last_run"]["top_folders_rescanned"], 2)

    def test_not_polled_before_its_interval(self):
        now = time.time() + 60
        with mock.patch.object(snap, "fetch_lidarr_history", return_value=[]) as fetch:
            ls._library_snapshot_tick(now=now)
            ls._library_snapshot_tick(now=now + 60)
            ls._library_snapshot_tick(now=now + 301)
        self.assertEqual(fetch.call_count, 2)

    def test_lidarr_down_backs_off(self):
        with mock.patch.object(snap, "fetch_lidarr_history", side_effect=urllib.error.URLError("refused")):
            now = time.time() + 60
            self.assertEqual(self.tick(now), "idle")
            lid = self.state()["lidarr"]
            self.assertEqual(lid["last_error"], "unavailable")
            self.assertEqual(lid["next_poll_at"], now + 300)
            self.tick(lid["next_poll_at"])
            self.assertEqual(self.state()["lidarr"]["backoff_seconds"], 600)
        self.assertEqual(snap.lidarr_backoff(3000, 300), snap.LIDARR_MAX_BACKOFF_SECONDS)

    def test_rate_limited_honours_retry_after(self):
        headers = Message()
        headers["Retry-After"] = "900"
        err = urllib.error.HTTPError("http://lidarr.invalid", 429, "Too Many", headers, io.BytesIO(b""))
        with mock.patch.object(snap, "fetch_lidarr_history", side_effect=err):
            now = time.time() + 60
            self.tick(now)
        lid = self.state()["lidarr"]
        self.assertEqual((lid["last_error"], lid["next_poll_at"]), ("rate_limited", now + 900))

    def test_bad_data_is_reported_and_changes_nothing(self):
        for body in ({"records": []}, ValueError("not json")):
            with mock.patch.object(snap, "fetch_lidarr_history",
                                   **({"side_effect": body} if isinstance(body, Exception) else {"return_value": body})):
                self.restart()
                self.full()
                self.state()["last_folder_check"] = {"at": time.time() + 10 ** 6}
                self.assertEqual(self.tick(time.time() + 60), "idle")
                self.assertEqual(self.state()["lidarr"]["last_error"], "bad_data")

    def test_cursor_moves_forward(self):
        now = time.time() + 60
        with mock.patch.object(snap, "fetch_lidarr_history", return_value=[]) as fetch:
            ls._library_snapshot_tick(now=now)
            ls._library_snapshot_tick(now=now + 301)
        second_since = fetch.call_args_list[1].args[0]
        self.assertAlmostEqual(second_since, now - snap.LIDARR_SKEW_SECONDS, delta=1)

    def test_no_key_never_polls(self):
        with mock.patch.object(runtime, "LIDARR_KEY", ""), \
             mock.patch.object(snap, "fetch_lidarr_history") as fetch:
            ls._library_snapshot_tick(now=time.time() + 60)
        fetch.assert_not_called()


class StatusTests(SnapshotHarness):
    def test_status_reports_the_last_run(self):
        self.assertEqual(ls.library_snapshot_status()["status"], "initializing")
        self.full()
        out = ls.library_snapshot_status()
        self.assertEqual(out["status"], "ready")
        self.assertTrue(out["snapshot"]["exists"])
        self.assertEqual(out["snapshot"]["top_level_folders"], 3)
        self.assertEqual(out["settings"]["full_time"], self.full_time)
        for key in ("scope", "trigger", "folders_examined", "discrepancies", "changes", "duration_seconds"):
            self.assertIn(key, out["last_run"])
        self.assertGreater(out["next_full_at"], time.time())
        json.dumps(out)  # serialisable as-is

    def test_routes(self):
        import app
        client = app.app.test_client()
        with mock.patch("routes_library.library_snapshot_status", return_value={"ok": True, "status": "ready"}), \
             mock.patch("routes_library.request_library_full_rescan", return_value={"ok": True, "status": "started"}), \
             mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}):
            got = client.get("/api/library/snapshot/status")
            posted = client.post("/api/library/snapshot/rescan")
        self.assertEqual((got.status_code, got.get_json()["status"]), (200, "ready"))
        self.assertEqual((posted.status_code, posted.get_json()["status"]), (200, "started"))

if __name__ == "__main__":
    unittest.main()
