"""An album download that is still making progress is not killed at its soft
deadline (a 38 Spesh retry downloaded 8/8 tracks and was cancelled at 2400s)."""

import time
import unittest
from pathlib import Path

import tests.test_041_qa_regressions as qa
import tests.test_041_transaction_followups as tf

ROOT = Path(__file__).resolve().parents[1]


class AlbumDownloadWaitTests(qa.ChildJobQaTests):
    for _name in [n for n in dir(qa.ChildJobQaTests) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def test_progressing_child_past_the_deadline_finishes(self):
        def child_body(log, cancel):
            end = time.time() + 0.6
            while time.time() < end:
                log.append("[slskd] 4/8 file(s) downloaded")
                time.sleep(0.02)
            return {"ok": True, "imported": 8}
        child = self._child(child_body)
        job = self._run_parent(child, timeout=0.1, idle_timeout=5)
        self.assertTrue(tf._wait(lambda: job.status != "running"))
        self.assertEqual(job.result, {"ok": True, "imported": 8}, "\n".join(job.log))
        self.assertIn("Still making progress", " ".join(job.log))

    def test_a_child_that_keeps_logging_is_stopped_at_the_absolute_limit(self):
        """#889 review round 5: activity kept pushing the deadline out forever.
        Past max_timeout the parent asks the child to stop and ends within the
        bounded settle (CHILD_SETTLE_SECONDS)."""
        def child_body(log, cancel):
            while not cancel.is_set():
                log.append("[slskd] still downloading")
                time.sleep(0.02)
            return {"ok": False}
        child = self._child(child_body)
        started = time.time()
        job = self._run_parent(child, timeout=0.1, idle_timeout=5, max_timeout=0.6)
        self.assertTrue(tf._wait(lambda: job.status != "running", timeout=15))
        self.assertLess(time.time() - started, 0.6 + 10)
        self.assertNotEqual(job.status, "success")
        self.assertTrue(tf._wait(lambda: child.status != "running"))
        self.assertIn("exceeded its 0.6s limit", " ".join(job.log))

    def test_album_download_waiters_use_the_progress_aware_wait(self):
        # above the silent inner caps (import-slot wait, SpotiFLAC subprocess: 1200s each)
        self.assertGreater(self.js.ALBUM_DOWNLOAD_WAIT["idle_timeout"], 1200)
        wait = self.js.ALBUM_DOWNLOAD_WAIT
        self.assertGreater(wait["max_timeout"], wait["timeout"])  # #889 review round 5: a hard cap exists
        for rel in ("backend/acquisition_service.py", "backend/replacement_service.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("**ALBUM_DOWNLOAD_WAIT", src, rel)
            self.assertNotIn("timeout=2400", src, rel)


if __name__ == "__main__":
    unittest.main()
