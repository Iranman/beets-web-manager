"""QA probes for the Library snapshot (ARCH-031) edge cases."""
import gzip, json, os, time, unittest
from unittest import mock

import backend.library_service as ls
import backend.library_snapshot as snap
from tests.test_library_snapshot import SnapshotHarness


class QAEdges(SnapshotHarness):
    def _rewrite(self, **changes):
        rec = json.loads(gzip.decompress(snap.SNAPSHOT_FILE.read_bytes()))
        rec.update(changes)
        snap.SNAPSHOT_FILE.write_bytes(gzip.compress(json.dumps(rec).encode()))

    def test_valid_format_but_bad_field_types_does_not_break_page_load(self):
        self.full()
        self._rewrite(top_mtimes={"Artist 0": "not-a-number"}, item_paths=[1, 2])
        self.restart()
        payload = ls.get_library_payload(block=False)  # must not raise
        self.assertIn("snapshot", payload)

    def test_truncated_gzip_is_ignored(self):
        self.full()
        data = snap.SNAPSHOT_FILE.read_bytes()
        snap.SNAPSHOT_FILE.write_bytes(data[: len(data) // 2])
        self.restart()
        self.assertIsNone(snap.load_snapshot())
        self.assertEqual(ls.get_library_payload(block=False)["snapshot"]["status"], "initializing")

    def test_corrupt_state_file_is_ignored(self):
        self.full()
        snap.STATE_FILE.write_text("{not json")
        self.restart()
        ls._ensure_snapshot_loaded()
        self.assertGreater(float(self.state()["next_full_at"]), time.time())

    def test_clock_corrected_backwards_does_not_postpone_the_daily_walk_for_days(self):
        self.full()
        self.state()["next_full_at"] = time.time() + 30 * 86400  # set while the clock ran a month fast
        ls._snapshot_save_state()
        self.restart()
        ls._ensure_snapshot_loaded()
        self.assertLessEqual(float(self.state()["next_full_at"]), time.time() + 86400 + 60)

    def test_clock_set_back_while_running_reschedules_the_next_slot(self):
        self.full()
        self.state()["next_full_at"] = time.time() + 30 * 86400
        self.tick(time.time())
        self.assertLessEqual(float(self.state()["next_full_at"]), time.time() + 25 * 3600 + 60)

    @unittest.expectedFailure  # QA finding N2: in-memory pending changes are lost on restart
    def test_pending_change_survives_restart(self):
        self.full()
        self.items[0]["title"] = "Changed just before restart"
        ls._invalidate_lib_cache()
        self.restart()
        ls._ensure_snapshot_loaded()
        # Snapshot reloaded from disk; is a targeted update queued so the change shows?
        self.assertEqual(self.tick(time.time() + 60), "started-targeted")

    @unittest.expectedFailure  # QA finding N1: no-path mark_changed misses untracked changes below artist level
    def test_untracked_file_removed_inside_album_folder_is_reflected(self):
        extra = self.root / "Artist 0" / "Album 0" / "99 bonus.flac"
        extra.touch()
        self.full()
        titles = lambda: {t["title"] for al in self.cards().values() for t in al["tracks"]}
        self.assertIn("99 bonus", titles())
        extra.unlink()  # a Web Manager cleanup of a not-imported file
        ls._invalidate_lib_cache()
        self.run_update("targeted", "change")
        self.assertNotIn("99 bonus", titles())

    def test_disk_only_artist_folder_survives_targeted_updates(self):
        lid = self.root / "Lidarr Only" / "LP (2020)"
        lid.mkdir(parents=True)
        (lid / "01.flac").touch()
        self.full()
        self.assertIn(("Lidarr Only", "LP"), self.cards())
        self.items[0]["title"] = "x"
        ls._invalidate_lib_cache([str(self.root / "Artist 0")])
        self.run_update("targeted", "change")
        self.assertIn(("Lidarr Only", "LP"), self.cards())
        self.restart(); ls._ensure_snapshot_loaded()
        self.assertIn(("Lidarr Only", "LP"), self.cards())

    def test_lidarr_poll_exception_does_not_break_tick(self):
        self.full()
        os.environ["LIBRARY_SNAPSHOT_LIDARR_POLL_MINUTES"] = "5"
        with mock.patch.object(snap._runtime, "LIDARR_KEY", "k"), \
             mock.patch.object(snap, "fetch_lidarr_history", side_effect=RuntimeError("boom")):
            out = self.tick(time.time() + 10)
        self.assertEqual(out, "idle")
        self.assertTrue(self.state()["lidarr"]["last_error"])

    def test_snapshot_job_writes_nothing_under_music_root(self):
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        self.full()
        ls._invalidate_lib_cache([str(self.root / "Artist 0")])
        self.run_update("targeted", "change")
        after = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        self.assertEqual(before, after)
        self.assertEqual([c[0] for c in self.lib.method_calls if c[0] not in ("items", "albums")], [])


if __name__ == "__main__":
    unittest.main()
