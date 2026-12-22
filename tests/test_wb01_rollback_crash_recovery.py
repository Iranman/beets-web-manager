"""#893 round 3: a process that dies at any step of a pinned move, and the
undo-key rules, through the real plugin routes (adopted from QA's
reproductions). Linux only: the moves need dir_fd, the crashes need fork."""

import errno
import os
import threading
import unittest
from pathlib import Path
from unittest import mock

import backend.composite_workflows as cw
import beetsplug.webmanager.pinned_fs as pinned_fs
import beetsplug.webmanager.restore_ops as restore_ops
from tests.test_arch004_023_real_restore import _sha
from tests.test_wb01_import_transaction_audit import REL, RecentImportRollbackTests
from tests.test_wb01_rollback_invariant_t import _RollbackBase


class ProcessStopped(BaseException):
    pass


def _crash_child(step, real_move, src, dst, args):
    """Fork; the child runs the real move and dies (``os._exit``) at ``step``."""
    pid = os.fork()
    if pid == 0:
        real = {n: getattr(os, n) for n in ("open", "fsync", "rename", "unlink")}

        def w_open(name, flags, *a, **k):
            fd = real["open"](name, flags, *a, **k)
            if step == "after_create" and flags & os.O_EXCL:
                os._exit(0)
            return fd

        def w_fsync(fd):
            real["fsync"](fd)
            if step == "after_fsync":
                os._exit(0)

        def w_rename(a, b, *x, **k):
            real["rename"](a, b, *x, **k)
            if step == "after_rename":
                os._exit(0)

        def w_unlink(name, *x, **k):
            real["unlink"](name, *x, **k)
            if step == "after_unlink" and "wm-moving" in str(name):
                os._exit(0)

        try:
            with mock.patch.object(pinned_fs, "supported", return_value=True), \
                    mock.patch.object(os, "open", w_open), mock.patch.object(os, "fsync", w_fsync), \
                    mock.patch.object(os, "rename", w_rename), mock.patch.object(os, "unlink", w_unlink):
                real_move(src, dst, *args)
        finally:
            os._exit(3)  # the step was never reached
    _pid, status = os.waitpid(pid, 0)
    assert os.WEXITSTATUS(status) == 0, f"child did not crash at {step}: {status}"


STEPS = ("after_create", "after_fsync", "after_rename", "after_unlink")


@unittest.skipUnless(hasattr(os, "fork"), "needs fork (Linux)")
class CrashMidMoveTests(_RollbackBase):
    """F1/F2: a crash at any step of a move leaves whole files, and the next
    undo finishes from there with nothing left behind."""

    def _leftovers(self, root):
        return sorted(os.path.join(d, f) for d, _s, fs in os.walk(root) for f in fs if ".wm-" in f)

    def test_a_rollback_that_died_mid_move_is_undone_after_restart(self):
        for step in STEPS:
            with self.subTest(step=step):
                album, paths, art = self._album_with_art(folder=f"RB_{step}/Album", count=2)
                hashes = {p: _sha(p) for p in paths + [art]}
                ids = sorted(i.id for i in album.items())
                real_move = restore_ops._move_no_clobber

                def crash_first(src, dst, *args):
                    _crash_child(step, real_move, src, dst, args)
                    raise ProcessStopped()

                with mock.patch.object(restore_ops, "_move_no_clobber", side_effect=crash_first):
                    with self.assertRaises(ProcessStopped):
                        self._post("/webmanager/import/rollback", self._payload(album), key=f"k_rb_{step}")
                self._restart(drop_registry=True)
                qid = next(n for n in os.listdir(self.quarantine)
                           if restore_ops._manifest_dir(n) and self._read_manifest(n)["album_id"] == album.id)
                replay = self._post("/webmanager/import/rollback", self._payload(album), key=f"k_rb_{step}")
                self.assertEqual(replay.get_json().get("error_code"), "ROLLBACK_FAILED", replay.get_json())
                undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
                self.assertEqual(undo.status_code, 200, (step, undo.get_json()))
                for p, h in hashes.items():
                    self.assertEqual(_sha(p), h, (step, p))
                self.assertEqual(sorted(i.id for i in self.lib.get_album(album.id).items()), ids)
                self.assertEqual(self._leftovers(self.music), [], step)

    def test_an_undo_that_died_mid_move_is_finished_by_a_second_undo(self):
        for step in STEPS:
            with self.subTest(step=step):
                album, paths, art = self._album_with_art(folder=f"UN_{step}/Album", count=2)
                hashes = {p: _sha(p) for p in paths + [art]}
                qid = self._post("/webmanager/import/rollback", self._payload(album)).get_json()["quarantine_id"]
                real_move = restore_ops._move_no_clobber

                def crash_first(src, dst, *args):
                    _crash_child(step, real_move, src, dst, args)
                    raise ProcessStopped()

                with mock.patch.object(restore_ops, "_move_no_clobber", side_effect=crash_first):
                    with self.assertRaises(ProcessStopped):
                        self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key=f"k_u_{step}")
                self._restart(drop_registry=True)
                again = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key=f"k_u2_{step}")
                self.assertEqual(again.status_code, 200, (step, again.get_json()))
                for p, h in hashes.items():
                    self.assertEqual(_sha(p), h, (step, p))
                self.assertEqual(self._leftovers(self.music), [], step)
                self.assertEqual(self._leftovers(self.quarantine), [], step)

    def test_a_source_that_cannot_be_put_back_is_reported_and_the_copy_kept(self):
        src = os.path.join(self.music, "PB", "01.wav")
        os.makedirs(os.path.dirname(src))
        Path(src).write_bytes(b"audio")
        dst = os.path.join(self.quarantine, "x", "01.wav")
        real_stat = os.stat

        def stat_fails_on_the_aside(name, *a, **k):
            if "wm-moving" in str(name):
                raise OSError(errno.EIO, "simulated stat failure after the aside rename")
            return real_stat(name, *a, **k)

        def no_link(*a, **k):
            raise OSError(errno.EPERM, "Operation not permitted")

        real_link = os.link

        def link_only_forward(old, new, *a, **k):
            # Placing the copy works; putting the source back does not.
            return no_link() if "wm-moving" in str(old) else real_link(old, new, *a, **k)

        with mock.patch.object(pinned_fs, "supported", return_value=True), \
                mock.patch.object(os, "stat", stat_fails_on_the_aside), \
                mock.patch.object(os, "link", link_only_forward):
            with self.assertRaises(pinned_fs.Stranded) as ctx:
                pinned_fs.move_no_clobber(self.td, src, self.td, dst)
        self.assertIn("is kept as", str(ctx.exception))
        self.assertTrue(os.path.isfile(ctx.exception.aside_path))
        self.assertEqual(Path(dst).read_bytes(), b"audio")
        self.assertFalse(os.path.exists(src))

    def test_f3_a_stranded_source_makes_the_rollback_incomplete_and_undo_heals_it(self):
        album, paths, _art = self._album_with_art(folder="Strand/Album", count=1)
        real_lstat, real_link = pinned_fs._lstat, os.link

        def aside_vanishes(dfd, name):
            return None if "wm-moving" in name else real_lstat(dfd, name)

        def link_only_forward(old, new, *a, **k):
            if "wm-moving" in str(old):
                raise OSError(errno.EPERM, "Operation not permitted")
            return real_link(old, new, *a, **k)

        with mock.patch.object(pinned_fs, "_lstat", side_effect=aside_vanishes), \
                mock.patch.object(os, "link", side_effect=link_only_forward), \
                mock.patch.object(pinned_fs, "supported", return_value=True):
            res = self._post("/webmanager/import/rollback", self._payload(album), key="k_strand")
        body = res.get_json()
        self.assertEqual((res.status_code, body["error_code"]), (500, "ROLLBACK_FAILED"), body)
        self.assertIn("is kept as", body["error"])
        self.assertEqual(self._read_manifest(self._only_record())["status"], "incomplete")
        undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": self._only_record()})
        self.assertEqual(undo.status_code, 200, undo.get_json())
        self.assertTrue(os.path.isfile(paths[0]))
        self.assertEqual(self._leftovers(self.music), [])

    def _only_record(self):
        names = [n for n in os.listdir(self.quarantine) if restore_ops._manifest_dir(n)]
        self.assertEqual(len(names), 1)
        return names[0]


class UndoKeyTests(_RollbackBase):
    def test_f6_an_undo_key_reused_on_another_record_is_a_collision(self):
        a, _p, _ = self._album_with_art(folder="KA/Album", count=1)
        b, _p2, _ = self._album_with_art(folder="KB/Album", count=1)
        qa = self._post("/webmanager/import/rollback", self._payload(a)).get_json()["quarantine_id"]
        qb = self._post("/webmanager/import/rollback", self._payload(b)).get_json()["quarantine_id"]
        self.assertEqual(self._post("/webmanager/import/rollback/undo", {"quarantine_id": qa}, key="K").status_code, 200)
        self._restart(drop_registry=True)
        res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qb}, key="K")
        self.assertEqual((res.status_code, res.get_json()["error_code"]), (409, "OPERATION_COLLISION"))
        self.assertIsNone(self.lib.get_album(b.id))

    def test_f5_concurrent_undos_with_different_keys_keep_the_winners_answer(self):
        a, _p, _ = self._album_with_art(folder="KC/Album", count=1)
        q = self._post("/webmanager/import/rollback", self._payload(a)).get_json()["quarantine_id"]
        gate = threading.Barrier(2)
        real_load = restore_ops.json.load

        def load(fh, *args, **kwargs):
            out = real_load(fh, *args, **kwargs)
            if getattr(fh, "name", "").endswith("manifest.json") and threading.current_thread().name.startswith("U"):
                try:
                    gate.wait(2)
                except threading.BrokenBarrierError:
                    pass
            return out

        codes = {}

        def run(key):
            codes[key] = self._post("/webmanager/import/rollback/undo", {"quarantine_id": q}, key=key).status_code

        with mock.patch.object(restore_ops.json, "load", side_effect=load):
            workers = [threading.Thread(target=run, args=(k,), name=f"U{k}") for k in ("k1", "k2")]
            for w in workers:
                w.start()
            for w in workers:
                w.join(60)
        self.assertEqual(sorted(codes.values()), [200, 409], codes)
        winner = next(k for k, c in codes.items() if c == 200)
        self.assertEqual(sorted(self._read_manifest(q).get("undo_results", {})), [winner])
        self._restart(drop_registry=True)
        replay = self._post("/webmanager/import/rollback/undo", {"quarantine_id": q}, key=winner)
        self.assertEqual(replay.status_code, 200, replay.get_json())


class HistoryRaceTests(RecentImportRollbackTests):
    def test_qa_a_rollback_claim_during_the_beets_reads_skips_the_row(self):
        store = self._store()
        tid = store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "history_keyed": True})["id"]

        def read(*_a, **_k):
            self.assertIsNotNone(store.transition(tid, "Completed", "Running"))
            return {"albumartist": "A", "album": "B", "year": 2020, "mb_albumid": REL}

        log = []
        with mock.patch.object(cw, "get_album", side_effect=read), \
                mock.patch.object(cw, "find_all_items_by_album_id", return_value=[{"path": "/music/A/B/01.flac"}]), \
                mock.patch.object(cw, "get_default_store", return_value=store):
            self.ai._record_recent_import_for_album(7, log, mb_albumid=REL, transaction_id=tid)
        self.assertTrue(not self.file.exists() or self._entries() == [])
        self.assertTrue(any("rolled back meanwhile" in line for line in log), log)


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (CrashMidMoveTests, UndoKeyTests):
        suite.addTests(loader.loadTestsFromTestCase(case))
    suite.addTest(HistoryRaceTests("test_qa_a_rollback_claim_during_the_beets_reads_skips_the_row"))
    return suite


if __name__ == "__main__":
    unittest.main()
