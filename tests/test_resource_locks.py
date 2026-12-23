"""Durable hierarchical resource locks (backend/resource_locks.py)."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from backend.resource_locks import (
    HOST, LockOrderError, ResourceLockConflictError, ResourceLocks, validate_key,
)

ROOT = Path(__file__).resolve().parents[1]
KEYS = ("library-global", "album-merge:ef4b6576-ac7c-4f72-bee6-e7a6b6cf019d", "album:1935", "item:25264",
        "playlist:road-trip", "untracked-inventory")

_CHILD = r'''
import sys, time, json
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from backend.resource_locks import ResourceLocks, ResourceLockConflictError
locks = ResourceLocks(Path(sys.argv[2]))
start = float(sys.argv[4])
while time.time() < start:
    time.sleep(0.001)
try:
    locks.acquire([sys.argv[3]], sys.argv[5], timeout=0.3)
    print("ACQUIRED", flush=True)
    time.sleep(1.5)
    locks.release([sys.argv[3]], sys.argv[5])
except ResourceLockConflictError:
    print("CONFLICT", flush=True)
'''


class ResourceLockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "locks"
        self.locks = ResourceLocks(self.dir)

    def test_every_key_kind_is_persisted_and_released(self):
        for key in KEYS:
            self.locks.acquire([key], f"owner-{key}", timeout=1)
            files = list(self.dir.glob("*.lock"))
            rec = json.loads(files[0].read_text())
            self.assertEqual((rec["key"], rec["owner"], rec["host"], rec["pid"]), (key, f"owner-{key}", HOST, os.getpid()))
            self.locks.release([key], f"owner-{key}")
            self.assertEqual(list(self.dir.glob("*.lock")), [])

    def test_ownership_survives_a_new_registry_instance(self):
        self.locks.acquire(["album:1"], "tx-1")
        restarted = ResourceLocks(self.dir)  # a restarted process sees the same record
        with self.assertRaises(ResourceLockConflictError) as ctx:
            restarted.acquire(["album:1"], "tx-2", timeout=0.1)
        self.assertEqual(ctx.exception.holder["owner"], "tx-1")

    def test_library_global_conflicts_with_everything(self):
        self.locks.acquire(["item:5"], "a")
        with self.assertRaises(ResourceLockConflictError):
            self.locks.acquire(["library-global"], "b", timeout=0.1)
        self.locks.release(["item:5"], "a")
        self.locks.acquire(["library-global"], "b")
        for key in KEYS[1:]:
            with self.assertRaises(ResourceLockConflictError):
                self.locks.acquire([key], "c", timeout=0.05)

    def test_distinct_keys_do_not_conflict(self):
        self.locks.acquire(["album:1", "item:2"], "a")
        self.locks.acquire(["album:3", "item:4", "playlist:x", "untracked-inventory"], "b")
        self.assertEqual(len(self.locks.held()), 6)

    def test_hierarchy_order_is_enforced(self):
        self.locks.acquire(["item:5"], "a")
        with self.assertRaises(LockOrderError):
            self.locks.acquire(["album:1"], "a")  # coarser after finer
        self.locks.acquire(["item:6"], "a")        # same level, later key: fine

    def test_nested_acquisition_cannot_deadlock(self):
        """A holds album:1 and wants item:9; B holds item:9 and would want
        album:1 -- the order rule refuses B's second step instead of letting
        both wait forever."""
        self.locks.acquire(["album:1"], "A")
        self.locks.acquire(["item:9"], "B")
        with self.assertRaises(LockOrderError):
            self.locks.acquire(["album:1"], "B")
        with self.assertRaises(ResourceLockConflictError):
            self.locks.acquire(["item:9"], "A", timeout=0.05)

    def test_reentrant_for_the_same_owner(self):
        self.locks.acquire(["album:1"], "a")
        self.locks.acquire(["album:1"], "a")
        self.locks.release(["album:1"], "a")
        self.assertEqual(len(self.locks.held()), 1)
        self.locks.release(["album:1"], "a")
        self.assertEqual(self.locks.held(), [])

    def _write_foreign(self, key, *, pid, heartbeat_age, host=HOST, ttl=1.0):
        self.dir.mkdir(parents=True, exist_ok=True)
        rec = {"key": key, "owner": "ghost", "host": host, "pid": pid, "pid_start": None,
               "acquired_at": time.time() - heartbeat_age, "heartbeat_at": time.time() - heartbeat_age, "ttl": ttl}
        (self.dir / (key.replace(":", "__") + ".lock")).write_text(json.dumps(rec))

    def test_stale_lock_of_a_dead_process_is_reclaimed(self):
        proc = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
        dead_pid = int(proc.stdout.strip())
        self._write_foreign("album:7", pid=dead_pid, heartbeat_age=60)
        self.locks.acquire(["album:7"], "new-owner", timeout=0.5)
        self.assertEqual(self.locks.held()[0]["owner"], "new-owner")

    def test_a_live_long_operation_is_never_stolen(self):
        """Heartbeat long expired, but the owner process is alive: not stale."""
        self._write_foreign("album:8", pid=os.getpid(), heartbeat_age=3600)
        with self.assertRaises(ResourceLockConflictError):
            self.locks.acquire(["album:8"], "thief", timeout=0.1)

    def test_other_host_lock_is_reclaimed_only_after_heartbeat_expiry(self):
        self._write_foreign("item:1", pid=1, heartbeat_age=0, host="other-container", ttl=60)
        with self.assertRaises(ResourceLockConflictError):
            self.locks.acquire(["item:1"], "me", timeout=0.1)
        self._write_foreign("item:2", pid=1, heartbeat_age=120, host="other-container", ttl=60)
        self.locks.acquire(["item:2"], "me", timeout=0.1)

    def test_hold_keeps_the_heartbeat_fresh_and_always_releases(self):
        with self.locks.hold(["album:1"], "long-op", ttl=0.3):
            first = self.locks.held()[0]["heartbeat_at"]
            time.sleep(0.5)
            self.assertGreater(self.locks.held()[0]["heartbeat_at"], first)
        self.assertEqual(self.locks.held(), [])
        with self.assertRaises(RuntimeError):
            with self.locks.hold(["album:1"], "x"):
                raise RuntimeError("boom")
        self.assertEqual(self.locks.held(), [])

    def test_threads_contending_get_exactly_one_holder(self):
        results = []
        barrier = threading.Barrier(8)

        def worker(i):
            barrier.wait()
            try:
                self.locks.acquire(["album-merge:ef4b6576-ac7c-4f72-bee6-e7a6b6cf019d"], f"t{i}", timeout=0.05)
                results.append(i)
            except ResourceLockConflictError:
                pass

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 1)

    def test_two_processes_never_both_own_the_same_key(self):
        start = time.time() + 1.0
        procs = [subprocess.Popen([sys.executable, "-c", _CHILD, str(ROOT), str(self.dir), "album:1935",
                                   str(start), f"proc-{i}"], stdout=subprocess.PIPE, text=True) for i in range(4)]
        outs = [p.communicate(timeout=30)[0].strip() for p in procs]
        self.assertEqual(sorted(outs).count("ACQUIRED"), 1, outs)
        self.assertEqual(sorted(outs).count("CONFLICT"), 3, outs)

    def test_invalid_keys_are_rejected(self):
        for bad in ("album:x", "../etc", "item:1;rm", "library", ""):
            with self.assertRaises(ValueError):
                validate_key(bad)



class ClaimTests(unittest.TestCase):
    """Durable, time-bounded claims (#889 round 12, N8)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "locks"
        self.locks = ResourceLocks(self.root)

    def test_a_claim_survives_a_new_registry_until_it_expires(self):
        rec = self.locks.claim("rg:abc", "lidarr", ttl=60, reason="lidarr_search_pending")
        self.assertEqual((rec["owner"], rec["reason"]), ("lidarr", "lidarr_search_pending"))
        again = ResourceLocks(self.root)  # another process / after a restart
        self.assertEqual((again.active_claim("rg:abc") or {}).get("owner"), "lidarr")
        self.assertIsNone(again.active_claim("rg:other"))
        self.locks.claim("rg:short", "lidarr", ttl=-1, reason="x")
        self.assertIsNone(self.locks.active_claim("rg:short"))

    def test_another_owners_claim_is_kept(self):
        self.locks.claim("rg:abc", "a", ttl=60, reason="first")
        self.assertEqual(self.locks.claim("rg:abc", "b", ttl=60, reason="second")["owner"], "a")
        self.assertEqual(self.locks.claim("rg:abc", "a", ttl=120, reason="again")["reason"], "again")
        self.assertFalse(self.locks.release_claim("rg:abc", "b"))
        self.assertTrue(self.locks.release_claim("rg:abc", "a"))
        self.assertIsNone(self.locks.active_claim("rg:abc"))
        self.locks.claim("rg:abc", "a", ttl=-1, reason="expired")
        self.assertEqual(self.locks.claim("rg:abc", "b", ttl=60, reason="takes over")["owner"], "b")

    def test_claim_keys_are_validated(self):
        # fullmatch: a trailing newline is not a valid key (round 13, C6).
        for bad in ("", "rg", "RG:x", "rg:../x", "rg:a/b", "x" * 50 + ":y", "rg:abc\n", "workflow:x\n"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.locks.active_claim(bad)

    def _write_claim(self, content):
        path = self.root / "claims" / "rg__abc.claim"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        return path

    def test_an_unreadable_or_malformed_claim_fails_closed_for_a_bounded_time(self):
        """Round 13 (C3/K3): a claim file that exists but is not a valid
        claim blocks, counted from its mtime, until UNREADABLE_CLAIM_SECONDS."""
        from backend.resource_locks import UNREADABLE_CLAIM_SECONDS
        far = time.time() + 10 * 24 * 3600
        cases = ["{not json", "[]", '{"expires_at": "soon"}', '{"owner": "x"}',
                 json.dumps({"owner": "x", "reason": "r", "expires_at": far}),
                 '{"owner": "x", "reason": "r", "expires_at": Infinity}',
                 json.dumps({"owner": "x", "reason": "r", "expires_at": True}),
                 json.dumps({"owner": 5, "reason": "r", "expires_at": time.time() + 60}),
                 json.dumps({"owner": "x", "reason": None, "expires_at": time.time() + 60}),
                 bytes([255, 254]), b" " * (64 * 1024 + 1)]
        for content in cases:
            with self.subTest(content=content[:40]):
                path = self._write_claim(content)
                rec = self.locks.active_claim("rg:abc")
                self.assertTrue(rec and rec["unreadable"], rec)
                self.assertLessEqual(rec["expires_at"], time.time() + UNREADABLE_CLAIM_SECONDS + 1)
                # Another owner cannot claim over it either.
                self.assertEqual(self.locks.claim("rg:abc", "b", ttl=60, reason="r")["owner"], "")
                old = time.time() - UNREADABLE_CLAIM_SECONDS - 5
                os.utime(path, (old, old))
                self.assertIsNone(self.locks.active_claim("rg:abc"))
                self.assertEqual(self.locks.claim("rg:abc", "b", ttl=60, reason="r")["owner"], "b")
                path.unlink()

    def test_a_claim_must_name_its_key_and_start_time(self):
        """Round 14 (R6): a record for another key, without a numeric
        claimed_at, or nested past the parser's depth reads as unreadable,
        never as somebody's claim (nor as no claim)."""
        good = {"key": "rg:abc", "owner": "x", "reason": "r", "claimed_at": time.time(),
                "expires_at": time.time() + 60}
        cases = [dict(good, key="rg:other"), {k: v for k, v in good.items() if k != "key"},
                 dict(good, claimed_at=10 ** 400), dict(good, expires_at=10 ** 400),  # F1: no OverflowError
                 {k: v for k, v in good.items() if k != "claimed_at"}, dict(good, claimed_at="now"),
                 dict(good, claimed_at=True)]
        for rec in cases:
            with self.subTest(rec=rec):
                path = self._write_claim(json.dumps(rec))
                self.assertTrue(self.locks.active_claim("rg:abc")["unreadable"])
                path.unlink()
        self._write_claim("[" * 30000 + "]" * 30000)
        self.assertTrue(self.locks.active_claim("rg:abc")["unreadable"])
        self.assertEqual(self.locks.active_claims("rg:"), [])
        self._write_claim(json.dumps(good))
        self.assertEqual(self.locks.active_claim("rg:abc")["owner"], "x")
        self.assertEqual([c["key"] for c in self.locks.active_claims("rg:")], ["rg:abc"])

    def test_an_unreadable_claim_is_bounded_from_now_at_the_latest(self):
        """Round 14 (L3): a future mtime does not stretch the bound; a file
        whose mtime cannot be read keeps the time it was first seen."""
        from backend import resource_locks
        from backend.resource_locks import UNREADABLE_CLAIM_SECONDS
        path = self._write_claim("{not json")
        future = time.time() + 7 * 24 * 3600
        os.utime(path, (future, future))
        seen = self.locks.active_claim("rg:abc")
        self.assertLessEqual(seen["expires_at"], time.time() + UNREADABLE_CLAIM_SECONDS + 1)
        # F2/N4: later reads keep the first-seen start, so the claim ends.
        with mock.patch.object(resource_locks.time, "time", return_value=time.time() + UNREADABLE_CLAIM_SECONDS + 5):
            self.assertIsNone(self.locks.active_claim("rg:abc"))
        # Round 16, N2: still so once the clock passes the future mtime.
        with mock.patch.object(resource_locks.time, "time", return_value=future + 60):
            self.assertIsNone(self.locks.active_claim("rg:abc"))
        # Round 16, R4: a rewritten file is a new file with its own start.
        path.write_text("{still not json", encoding="utf-8")
        os.utime(path, (future + 5, future + 5))
        self.assertGreater(self.locks.active_claim("rg:abc")["expires_at"], time.time())
        real = os.lstat

        def lstat(p, *a, **kw):
            if str(p) == str(path):
                raise PermissionError("denied")
            return real(p, *a, **kw)
        with mock.patch.object(resource_locks.os, "lstat", side_effect=lstat):
            first = self.locks.active_claim("rg:abc")["claimed_at"]
            with mock.patch.object(resource_locks.time, "time", return_value=time.time() + 600):
                self.assertEqual(self.locks._read_claim(path, "rg:abc")["claimed_at"], first)

    def test_extending_ones_own_claim_keeps_its_start(self):
        """Round 14 (R4): the start is when the claim began, not the last
        extension, so 'since the claim' keeps meaning the whole claim."""
        first = self.locks.claim("rg:abc", "a", ttl=60, reason="r")
        with mock.patch("backend.resource_locks.time.time", return_value=first["claimed_at"] + 30):
            again = self.locks.claim("rg:abc", "a", ttl=60, reason="r", data={"command_id": 7})
        self.assertEqual(again["claimed_at"], first["claimed_at"])
        self.assertEqual(again["expires_at"], first["claimed_at"] + 90)
        self.assertEqual(self.locks.active_claim("rg:abc")["claimed_at"], first["claimed_at"])

    def test_a_directory_in_place_of_the_claim_file_fails_closed(self):
        (self.root / "claims" / "rg__abc.claim").mkdir(parents=True)
        self.assertTrue(self.locks.active_claim("rg:abc")["unreadable"])

    def test_the_claims_directory_must_be_a_real_directory(self):
        """Round 13 (C2): a claims path that is a file (or a link) is refused."""
        (self.root / "claims").write_text("x", encoding="utf-8")
        with self.assertRaises(OSError):
            self.locks.claim("rg:abc", "a", ttl=60, reason="r")
        with self.assertRaises(OSError):
            self.locks.active_claim("rg:abc")

    @unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt", "symlinks")
    def test_a_symlinked_claims_directory_is_refused(self):
        elsewhere = Path(self.root.parent) / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, self.root / "claims")
        with self.assertRaises(OSError):
            self.locks.claim("rg:abc", "a", ttl=60, reason="r")
        self.assertEqual(list(elsewhere.iterdir()), [])

    @unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt", "symlinks")
    def test_a_symlinked_claim_file_is_not_followed(self):
        target = Path(self.root.parent) / "target.json"
        target.write_text(json.dumps({"owner": "x", "reason": "r", "expires_at": time.time() - 5}), encoding="utf-8")
        (self.root / "claims").mkdir()
        os.symlink(target, self.root / "claims" / "rg__abc.claim")
        self.assertTrue(self.locks.active_claim("rg:abc")["unreadable"])

    def test_writes_leave_no_temp_files_and_cap_the_ttl(self):
        self.locks.claim("rg:abc", "a", ttl=60, reason="r", data={"command_id": 4})
        self.assertEqual(self.locks.active_claim("rg:abc")["data"], {"command_id": 4})
        self.assertEqual(sorted(p.name for p in (self.root / "claims").iterdir()), ["rg__abc.claim"])
        for ttl in (24 * 3600 + 1, float("inf"), float("nan")):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                self.locks.claim("rg:abc", "a", ttl=ttl, reason="r")

    def test_active_claims_lists_readable_claims(self):
        self.locks.claim("rg:abc", "a", ttl=60, reason="r")
        self.locks.claim("rg:def", "a", ttl=-1, reason="r")
        self.locks.claim("other:abc", "a", ttl=60, reason="r")
        self.assertEqual([c["key"] for c in self.locks.active_claims("rg:")], ["rg:abc"])

if __name__ == "__main__":
    unittest.main()
