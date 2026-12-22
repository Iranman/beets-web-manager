"""#893 external review: invariant T for import rollback and undo.

Every import rollback and undo has an idempotent outcome that cannot be
raced (F2), survives a restart (F3), moves files through pinned directory
descriptors (F4), and leaves resumable state when it fails part-way (F1).
"""

import errno
import os
import stat
import json
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask

import backend.composite_workflows as cw
import beetsplug.webmanager.operations as ops
import beetsplug.webmanager.restore_ops as restore_ops
import beetsplug.webmanager.pinned_fs as pinned_fs
from beets.library import Item
from tests.test_arch004_023_real_restore import RealRestoreBase, _image, _sha, _wav, needs_pinned_fs
from tests.test_wb01_import_transaction_audit import REL, _RealErrorsBridge


class ReserveRaceTests(unittest.TestCase):
    """Review F2: looking up and reserving a key is one step, and a request
    forgets only its own reservation."""

    def setUp(self):
        self.app = Flask(__name__)
        self.addCleanup(ops._operations.clear)
        ops._operations.clear()

    def _precheck(self, key):
        with self.app.test_request_context(headers={"Idempotency-Key": key}):
            op_id, _fp, early, token = ops._idempotency_precheck("import_rollback", {"a": 1}, with_token=True)
            return op_id, (None if early is None else early[1]), token

    def test_a_duplicate_never_runs_when_the_first_request_forgets_its_key(self):
        _op, early, first = self._precheck("k1")
        self.assertIsNone(early)
        orig = ops.get_operation

        def forget_in_between(op_id):
            ops.forget_operation(op_id, first)  # the first request refused just now
            return orig(op_id)

        ops.get_operation = forget_in_between
        try:
            _op, early, token = self._precheck("k1")
        finally:
            ops.get_operation = orig
        # The duplicate saw a running reservation: it waits (202), it never runs.
        self.assertEqual((early, token), (202, None))

    def test_a_stale_forget_never_removes_a_later_reservation(self):
        _op, _early, first = self._precheck("k2")
        ops.forget_operation("k2", first)
        _op, early, third = self._precheck("k2")
        self.assertIsNone(early)
        ops.forget_operation("k2", first)  # a late, stale forget
        self.assertEqual(ops.get_operation("k2")["status"], "running")
        ops.forget_operation("k2", third)
        self.assertIsNone(ops.get_operation("k2"))

    def test_three_concurrent_requests_run_once(self):
        gate, results = threading.Barrier(3), []

        def worker():
            gate.wait()
            results.append(self._precheck("k3"))

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(10)
        self.assertEqual(len([r for r in results if r[1] is None]), 1)
        self.assertEqual(sorted(r[1] for r in results if r[1] is not None), [202, 202])


@needs_pinned_fs
class _RollbackBase(RealRestoreBase):
    def _album_with_art(self, folder="Artist/Album", count=2):
        album, paths = self._add_wav_album(count=count, folder=folder)
        art = os.path.join(self.music, folder, "cover.jpg")
        Path(art).write_bytes(_image())
        album.artpath = art
        album.store()
        self.lib._connection().commit()
        return album, paths, art

    def _payload(self, album):
        return {"album_id": album.id, "item_ids": sorted(i.id for i in album.items()), "move_files": True}

    def _restart(self, *, drop_registry=False):
        """Beets restarts (the in-memory registry is gone); with
        ``drop_registry`` the saved registry has expired too."""
        ops._operations.clear()
        if drop_registry and ops._durable_file and os.path.exists(ops._durable_file):
            os.remove(ops._durable_file)
        ops._durable_file = None


class DurableOutcomeTests(_RollbackBase):
    """Review F3: a replayed key returns the recorded outcome after a restart
    and after the registry entry expired, and never runs again."""

    def test_a_success_replays_after_restart_even_when_the_ids_are_reused(self):
        album, _paths, _art = self._album_with_art(folder="Old/Album", count=2)
        payload = self._payload(album)
        first = self._post("/webmanager/import/rollback", payload, key="txn_1_aaaaaaaaaaaa:rollback")
        self.assertEqual(first.status_code, 200, first.get_json())
        for drop in (False, True):
            with self.subTest(registry_expired=drop):
                self._restart(drop_registry=drop)
                if not drop:
                    new, new_paths = self._add_wav_album(count=2, folder="New/Album")
                    # Beets reuses the highest freed ids: the new import now
                    # has the old album's and items' ids.
                    self.assertEqual(self._payload(new), payload)
                again = self._post("/webmanager/import/rollback", payload, key="txn_1_aaaaaaaaaaaa:rollback")
                self.assertEqual(again.status_code, 200, again.get_json())
                self.assertEqual(again.get_json()["result"]["quarantine_id"], first.get_json()["quarantine_id"])
                self.assertIsNotNone(self.lib.get_album(new.id))
                self.assertTrue(all(os.path.isfile(p) for p in new_paths))

    def test_a_partial_failure_replays_after_restart_and_changes_nothing(self):
        album, paths, _art = self._album_with_art(folder="Part/Album", count=1)
        payload = self._payload(album)
        with mock.patch.object(restore_ops, "_prune_empty_dirs", side_effect=OSError("disk")), \
                mock.patch.object(restore_ops, "_restore_album_row", side_effect=OSError("db")):
            first = self._post("/webmanager/import/rollback", payload, key="txn_2_bbbbbbbbbbbb:rollback")
        self.assertEqual((first.status_code, first.get_json()["error_code"]), (500, "ROLLBACK_FAILED"))
        state = (self.lib.get_album(album.id) is None, os.path.exists(paths[0]))
        for drop in (False, True):
            with self.subTest(registry_expired=drop):
                self._restart(drop_registry=drop)
                again = self._post("/webmanager/import/rollback", payload, key="txn_2_bbbbbbbbbbbb:rollback")
                self.assertEqual((again.status_code, again.get_json()["error_code"]), (500, "ROLLBACK_FAILED"))
                self.assertEqual((self.lib.get_album(album.id) is None, os.path.exists(paths[0])), state)


class NothingChangedTests(_RollbackBase):
    """QA F2: a rollback that changed nothing, or put everything back, is a
    refusal: the key is forgotten and the transaction keeps its status."""

    def _tx(self, album):
        self.adapter = _RealErrorsBridge(self.client)
        return self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "mb_albumid": REL,
            "engine_result": {"album_id": album.id, "item_ids": sorted(i.id for i in album.items()),
                              "move_files": True}})["id"]

    def _check_refused_then_retry(self, album, paths, tid, code, patcher):
        with patcher:
            res = cw.rollback_import_folder(tid, adapter=self.adapter, store=self.store)
        self.assertEqual((res.get("code"), res.get("refusal_code")), ("rollback_refused", code), res)
        tx = self.store.get(tid)
        self.assertEqual(tx["status"], "Completed")
        self.assertTrue(any(code in line for line in tx["logs"]), tx["logs"])
        self.assertIsNotNone(self.lib.get_album(album.id))
        self.assertTrue(all(os.path.isfile(p) for p in paths))
        again = cw.rollback_import_folder(tid, adapter=self.adapter, store=self.store)
        self.assertTrue(again["ok"], again)
        self.assertEqual(self.store.get(tid)["status"], "Rolled Back")

    def test_an_io_error_in_the_in_lock_hash_check_changes_nothing(self):
        album, paths, _art = self._album_with_art(folder="Hash/Album", count=1)
        real, calls = restore_ops._sha256_file, []

        def second_fails(path):
            calls.append(path)
            if len(calls) == 3:  # item and cover before the lock, then the item under it
                raise OSError("read error")
            return real(path)

        self._check_refused_then_retry(album, paths, self._tx(album), "ROLLBACK_NOT_STARTED",
                                       mock.patch.object(restore_ops, "_sha256_file", side_effect=second_fails))

    def test_a_prepare_failure_changes_nothing(self):
        album, paths, _art = self._album_with_art(folder="Prep/Album", count=1)
        self._check_refused_then_retry(album, paths, self._tx(album), "ROLLBACK_NOT_STARTED",
                                       mock.patch.object(restore_ops, "_sha256_file",
                                                         side_effect=OSError("read error")))

    def test_a_fully_compensated_failure_changes_nothing(self):
        album, paths, art = self._album_with_art(folder="Comp/Album", count=2)
        art_sha = _sha(art)
        self._check_refused_then_retry(album, paths, self._tx(album), "ROLLBACK_COMPENSATED",
                                       mock.patch.object(restore_ops, "_prune_empty_dirs",
                                                         side_effect=OSError("disk")))
        self.assertIsNone(self.lib.get_album(album.id))  # the retry rolled it back
        del art_sha


class PreviewMatchesApplyTests(_RollbackBase):
    """QA F5: the preview gives the refusal the rollback gives, in the same
    order of checks."""

    def _tx(self, album_id, item_ids):
        self.adapter = _RealErrorsBridge(self.client)
        return self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "mb_albumid": REL,
            "engine_result": {"album_id": album_id, "item_ids": item_ids, "move_files": True}})["id"]

    def _both(self, tid):
        preview = cw.preview_import_rollback(tid, adapter=self.adapter, store=self.store)
        applied = cw.rollback_import_folder(tid, adapter=self.adapter, store=self.store)
        return preview["refusal_code"], applied.get("refusal_code")

    def test_an_extra_track_in_the_album(self):
        album, _paths = self._add_wav_album(count=2, folder="Extra/Album")
        ids = sorted(i.id for i in album.items())
        tid = self._tx(album.id, ids[:1])  # the import added one; the album now holds two
        self.assertEqual(self._both(tid), ("ALBUM_MEMBERSHIP_CHANGED", "ALBUM_MEMBERSHIP_CHANGED"))

    def test_a_recorded_track_left_the_library(self):
        album, _paths = self._add_wav_album(count=2, folder="Gone/Album")
        ids = sorted(i.id for i in album.items())
        self.lib.get_item(ids[1]).remove(delete=False, with_album=False)
        self.lib._connection().commit()
        tid = self._tx(album.id, ids)
        self.assertEqual(self._both(tid), ("ITEM_NOT_FOUND", "ITEM_NOT_FOUND"))

    def test_a_recorded_track_moved_to_another_album(self):
        album, _paths = self._add_wav_album(count=2, folder="Moved/Album")
        other, _ = self._add_wav_album(count=1, folder="Moved/Other")
        ids = sorted(i.id for i in album.items())
        item = self.lib.get_item(ids[1])
        item.album_id = other.id
        item.store()
        self.lib._connection().commit()
        tid = self._tx(album.id, ids)
        self.assertEqual(self._both(tid), ("ITEM_NOT_IN_ALBUM", "ITEM_NOT_IN_ALBUM"))


def _can_link() -> bool:
    if not pinned_fs.supported():
        return False
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink(d, os.path.join(d, "l"))
            return True
        except (OSError, NotImplementedError):
            return False


@unittest.skipUnless(_can_link(), "needs dir_fd and symlinks (Linux, the supported platform)")
class PinnedMoveTests(_RollbackBase):
    """Review F4: rollback and undo never follow a link below the roots,
    whether it was there before or appears while they run."""

    def _rollback(self, album, key=None):
        return self._post("/webmanager/import/rollback", self._payload(album), key=key)

    def test_a_track_reached_through_a_linked_folder_is_refused(self):
        os.makedirs(os.path.join(self.music, "Real"))
        os.symlink(os.path.join(self.music, "Real"), os.path.join(self.music, "Link"))
        album, paths = self._add_wav_album(count=1, folder="Link/Album")
        dry = self._post("/webmanager/import/rollback", {**self._payload(album), "dry_run": True})
        res = self._rollback(album)
        for answer in (dry, res):
            self.assertEqual((answer.status_code, answer.get_json()["error_code"]), (400, "ITEM_PATH_INVALID"))
        self.assertTrue(os.path.isfile(paths[0]))
        self.assertIsNotNone(self.lib.get_album(album.id))

    def test_a_folder_swapped_for_a_link_during_the_rollback_is_not_followed(self):
        album, paths = self._add_wav_album(count=1, folder="Swap/Album")
        decoy = os.path.join(self.music, "Decoy", "Album", os.path.basename(paths[0]))
        os.makedirs(os.path.dirname(decoy))
        Path(decoy).write_bytes(b"the operator's other file")
        real_write, swapped = restore_ops._write_manifest, []

        def write_then_swap(folder, manifest):
            real_write(folder, manifest)
            if not swapped:
                swapped.append(True)
                os.rename(os.path.join(self.music, "Swap"), os.path.join(self.music, "Swap.real"))
                os.symlink(os.path.join(self.music, "Decoy"), os.path.join(self.music, "Swap"))

        with mock.patch.object(restore_ops, "_write_manifest", side_effect=write_then_swap):
            res = self._rollback(album)
        self.assertEqual((res.status_code, res.get_json()["error_code"]), (409, "ROLLBACK_COMPENSATED"), res.get_json())
        self.assertEqual(Path(decoy).read_bytes(), b"the operator's other file")
        self.assertTrue(os.path.isfile(os.path.join(self.music, "Swap.real", "Album", os.path.basename(paths[0]))))

    def test_undo_refuses_a_quarantine_entry_that_is_a_link(self):
        album, paths = self._add_wav_album(count=2, folder="QLink/Album")
        body = self._rollback(album).get_json()
        first, second = (r["quarantine_path"] for r in body["removed"])
        os.remove(first)
        os.symlink(second, first)  # points inside the quarantine
        undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]})
        self.assertEqual((undo.status_code, undo.get_json()["error_code"]), (400, "RECORD_PATH_INVALID"))
        self.assertFalse(any(os.path.exists(p) for p in paths))

    def test_undo_does_not_write_through_a_folder_swapped_for_a_link(self):
        album, paths, _art = self._album_with_art(folder="USwap/Album", count=1)
        body = self._rollback(album).get_json()
        outside = os.path.join(self.music, "Outside")
        os.makedirs(outside)
        real_restore = restore_ops._restore_album_row

        def restore_then_swap(*args, **kwargs):
            row = real_restore(*args, **kwargs)
            os.makedirs(os.path.join(self.music, "USwap"), exist_ok=True)
            os.symlink(outside, os.path.join(self.music, "USwap", "Album"))
            return row

        with mock.patch.object(restore_ops, "_restore_album_row", side_effect=restore_then_swap):
            undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]})
        self.assertEqual((undo.status_code, undo.get_json()["error_code"]), (500, "UNDO_INCOMPLETE"))
        self.assertEqual(os.listdir(outside), [])
        os.remove(os.path.join(self.music, "USwap", "Album"))
        again = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]})
        self.assertEqual(again.status_code, 200, again.get_json())
        self.assertTrue(os.path.isfile(paths[0]))


@unittest.skipUnless(pinned_fs.supported(), "needs dir_fd (Linux, the supported platform)")
class UndoResumesTests(_RollbackBase):
    """Review F1: an undo that fails after any restored file or row leaves a
    record that says so, replays that failure for its key, and the next undo
    finishes the job."""

    def _check(self, where, n):
        album, paths, art = self._album_with_art(folder=f"U{where}{n}/Album", count=2)
        shas = {p: _sha(p) for p in paths + [art]}
        ids = sorted(i.id for i in album.items())
        body = self._post("/webmanager/import/rollback", self._payload(album)).get_json()
        target = "_move_no_clobber" if where == "file" else "_readd"
        real, calls = getattr(restore_ops, target), []

        def fail_after(*args, **kwargs):
            out = real(*args, **kwargs)
            calls.append(1)
            if len(calls) == n:
                raise OSError(f"simulated failure after {where} {n}")
            return out

        key = f"undo_{where}_{n}"
        with mock.patch.object(restore_ops, target, side_effect=fail_after):
            undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]}, key=key)
        self.assertEqual((undo.status_code, undo.get_json()["error_code"]), (500, "UNDO_INCOMPLETE"))
        manifest = self._read_manifest(body["quarantine_id"])
        self.assertEqual(manifest["status"], "undo_incomplete")
        replay = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]}, key=key)
        self.assertEqual((replay.status_code, replay.get_json()["error_code"]), (500, "UNDO_INCOMPLETE"))
        resumed = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]})
        self.assertEqual(resumed.status_code, 200, resumed.get_json())
        live = self.lib.get_album(album.id)
        self.assertIsNotNone(live)
        self.assertEqual(len(list(live.items())), len(ids))
        for path, sha in shas.items():
            self.assertEqual(_sha(path), sha)

    def test_a_failure_after_each_restored_file(self):
        for n in (1, 2, 3):  # the cover, then each track
            with self.subTest(n=n):
                self._check("file", n)

    def test_a_failure_after_each_restored_row(self):
        for n in (1, 2):
            with self.subTest(n=n):
                self._check("row", n)

    def test_an_undo_outcome_replays_after_restart(self):
        album, paths, _art = self._album_with_art(folder="URe/Album", count=1)
        body = self._post("/webmanager/import/rollback", self._payload(album)).get_json()
        first = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]}, key="u1")
        self.assertEqual(first.status_code, 200, first.get_json())
        ops._operations.clear()
        if ops._durable_file and os.path.exists(ops._durable_file):
            os.remove(ops._durable_file)
        ops._durable_file = None
        again = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]}, key="u1")
        self.assertEqual(again.status_code, 200, again.get_json())
        self.assertEqual(again.get_json()["result"]["album_id"], first.get_json()["album_id"])

    def test_multi_disc_round_trip_with_a_cover(self):
        folder = os.path.join(self.music, "Multi", "Album")
        paths = [os.path.join(folder, "Disc 1", "01 A.wav"), os.path.join(folder, "Disc 2", "01 B.wav")]
        items = []
        for n, path in enumerate(paths, 1):
            _wav(path, f"T{n}", artist="Artist", albumartist="Artist", album="Album", track=1)
            item = Item.from_path(path)
            item.update({"title": f"T{n}", "albumartist": "Artist", "album": "Album", "disc": n, "track": 1})
            items.append(item)
        album = self.lib.add_album(items)
        art = os.path.join(folder, "cover.jpg")
        Path(art).write_bytes(_image())
        album.artpath = art
        album.store()
        self.lib._connection().commit()
        shas = {p: _sha(p) for p in paths + [art]}
        body = self._post("/webmanager/import/rollback", self._payload(album)).get_json()
        self.assertFalse(os.path.exists(folder))
        self.assertIn(folder, body["pruned_dirs"])
        undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]})
        self.assertEqual(undo.status_code, 200, undo.get_json())
        for path, sha in shas.items():
            self.assertEqual(_sha(path), sha)
        live = self.lib.get_album(album.id)
        self.assertEqual(sorted(int(i.disc) for i in live.items()), [1, 2])
        self.assertEqual(os.path.normpath(os.fsdecode(live.artpath)), os.path.normpath(art))


@unittest.skipUnless(pinned_fs.supported() and hasattr(os, "mkfifo"), "needs dir_fd (Linux)")
class PinnedMoveUnitTests(unittest.TestCase):
    """#893 round 2: the pinned move itself (M2, P1, P4)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.src_dir = os.path.join(self.root, "lib", "Album")
        os.makedirs(self.src_dir)
        self.src = os.path.join(self.src_dir, "01.wav")
        Path(self.src).write_bytes(b"original audio")
        self.dst = os.path.join(self.root, "q", "files", "01.wav")

    def _move(self, sha=""):
        pinned_fs.move_no_clobber(self.root, self.src, self.root, self.dst, expected_sha256=sha)

    def test_a_source_changed_after_it_was_hashed_is_refused_and_kept(self):
        recorded = hashlib.sha256(b"original audio").hexdigest()
        Path(self.src).write_bytes(b"changed audio!")
        with self.assertRaises(OSError):
            self._move(recorded)
        self.assertEqual(Path(self.src).read_bytes(), b"changed audio!")
        self.assertFalse(os.path.exists(self.dst))

    def test_a_source_changed_during_the_copy_is_refused_and_kept(self):
        real_read, hit = os.read, []

        def read_then_change(fd, n):
            data = real_read(fd, n)
            if data and not hit:
                hit.append(1)
                with open(self.src, "ab") as fh:
                    fh.write(b" and more")
            return data

        with mock.patch.object(pinned_fs.os, "read", side_effect=read_then_change):
            with self.assertRaises(OSError):
                self._move()
        self.assertEqual(Path(self.src).read_bytes(), b"original audio and more")
        self.assertFalse(os.path.exists(self.dst))

    def test_a_fifo_source_is_refused_without_blocking(self):
        os.remove(self.src)
        os.mkfifo(self.src)
        outcome = []

        def run():
            try:
                self._move()
                outcome.append("moved")
            except OSError as exc:
                outcome.append(type(exc).__name__)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(5)
        if worker.is_alive():  # unblock the stuck open so the test ends
            fd = os.open(self.src, os.O_WRONLY | os.O_NONBLOCK)
            os.close(fd)
            worker.join(5)
            self.fail("opening a FIFO source blocked")
        self.assertEqual(outcome, ["PinnedPathError"])
        self.assertFalse(os.path.exists(self.dst))

    def test_a_file_that_appears_at_the_source_name_before_the_unlink_stays(self):
        real_unlink = os.unlink

        def swap_then_unlink(name, *args, **kwargs):
            # The source's own unlink (by its name, or by the name it was
            # moved aside to): someone puts a new file at the source name.
            if kwargs.get("dir_fd") is not None and (name == "01.wav" or "wm-moving" in str(name)):
                if os.path.lexists(self.src):
                    os.rename(self.src, self.src + ".stolen")
                Path(self.src).write_bytes(b"someone else's file")
            return real_unlink(name, *args, **kwargs)

        # (A mocked os.unlink is not in os.supports_dir_fd: keep the platform
        # check as it really is.)
        with mock.patch.object(pinned_fs.os, "unlink", side_effect=swap_then_unlink), \
                mock.patch.object(pinned_fs, "supported", return_value=True):
            self._move()
        self.assertEqual(Path(self.src).read_bytes(), b"someone else's file")
        self.assertEqual(Path(self.dst).read_bytes(), b"original audio")

    # --- #893 round 3 ---------------------------------------------------

    def _src_dir_names(self):
        return sorted(os.listdir(self.src_dir))

    def test_n_a_setuid_and_setgid_bits_are_dropped(self):
        os.chmod(self.src, 0o6755)
        self._move()
        self.assertEqual(stat.S_IMODE(os.stat(self.dst).st_mode), 0o755)

    def test_n_b_a_250_byte_name_moves(self):
        name = "a" * 246 + ".wav"
        src, dst = os.path.join(self.src_dir, name), os.path.join(self.root, "q", "files", name)
        Path(src).write_bytes(b"long")
        pinned_fs.move_no_clobber(self.root, src, self.root, dst)
        self.assertEqual(Path(dst).read_bytes(), b"long")
        self.assertFalse(os.path.exists(src))

    def test_n_b_a_failed_aside_rename_reports_its_own_error(self):
        def read_only(*_a, **_k):
            raise OSError(errno.EROFS, "Read-only file system")

        with mock.patch.object(pinned_fs.os, "rename", side_effect=read_only), \
                mock.patch.object(pinned_fs, "supported", return_value=True):
            with self.assertRaises(OSError) as ctx:
                self._move()
        self.assertEqual(ctx.exception.errno, errno.EROFS)
        self.assertNotIsInstance(ctx.exception, pinned_fs.Stranded)
        self.assertEqual(Path(self.src).read_bytes(), b"original audio")
        self.assertFalse(os.path.exists(self.dst))
        self.assertEqual(self._src_dir_names(), ["01.wav"])
        self.assertEqual(os.listdir(os.path.dirname(self.dst)), [])

    def test_n_c_a_copy_replaced_at_the_target_is_never_removed(self):
        real_rename = os.rename

        def replace_copy_then_rename(*args, **kwargs):
            os.unlink(self.dst)
            Path(self.dst).write_bytes(b"someone else's file")
            return real_rename(*args, **kwargs)

        with mock.patch.object(pinned_fs.os, "rename", side_effect=replace_copy_then_rename), \
                mock.patch.object(pinned_fs, "supported", return_value=True):
            with self.assertRaises(OSError):
                self._move()
        self.assertEqual(Path(self.dst).read_bytes(), b"someone else's file")
        self.assertEqual(Path(self.src).read_bytes(), b"original audio")
        self.assertEqual(self._src_dir_names(), ["01.wav"])

    def test_f2_the_target_name_only_ever_holds_a_complete_file(self):
        real_fsync, seen = os.fsync, []

        def fsync_fails(fd):
            seen.append(os.path.exists(self.dst))
            raise OSError(errno.EIO, "simulated I/O error")

        with mock.patch.object(pinned_fs.os, "fsync", side_effect=fsync_fails):
            with self.assertRaises(OSError):
                self._move()
        self.assertEqual(seen, [False])  # the copy was written under its private name
        self.assertFalse(os.path.exists(self.dst))
        self.assertEqual(os.listdir(os.path.dirname(self.dst)), [])
        self.assertEqual(Path(self.src).read_bytes(), b"original audio")

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() == 0, "needs root (the container)")
    def test_f8_the_owner_is_kept_when_allowed(self):
        os.chown(self.src, 1234, 2345)
        self._move()
        st = os.stat(self.dst)
        self.assertEqual((st.st_uid, st.st_gid), (1234, 2345))

    def test_f9_supported_needs_rename_and_link_with_dir_fd(self):
        for missing in (os.rename, os.link):
            with self.subTest(missing=missing.__name__), \
                    mock.patch.object(pinned_fs.os, "supports_dir_fd", os.supports_dir_fd - {missing}):
                self.assertFalse(pinned_fs.supported())
        self.assertTrue(pinned_fs.supported())

    def test_settle_finishes_a_move_that_died_after_the_aside_rename(self):
        names = pinned_fs.new_move_names()
        os.makedirs(os.path.dirname(self.dst))
        Path(self.dst).write_bytes(b"original audio")
        os.rename(self.src, os.path.join(self.src_dir, names["aside"]))
        self.assertEqual(pinned_fs.settle(self.root, self.src, self.root, self.dst, names), "completed")
        self.assertEqual(self._src_dir_names(), [])
        self.assertEqual(Path(self.dst).read_bytes(), b"original audio")

    def test_settle_puts_the_source_back_when_the_copy_is_missing(self):
        names = pinned_fs.new_move_names()
        os.rename(self.src, os.path.join(self.src_dir, names["aside"]))
        self.assertEqual(pinned_fs.settle(self.root, self.src, self.root, self.dst, names), "restored")
        self.assertEqual(self._src_dir_names(), ["01.wav"])


class RoundTwoTests(_RollbackBase):
    """#893 round 2 through the real routes."""

    def test_m1_modes_survive_rollback_and_undo(self):
        album, paths, art = self._album_with_art(folder="Mode/Album", count=2)
        modes = {paths[0]: 0o664, paths[1]: 0o600, art: 0o600}
        for path, mode in modes.items():
            os.chmod(path, mode)
        body = self._post("/webmanager/import/rollback", self._payload(album)).get_json()
        moved = {r["original_path"]: r["quarantine_path"] for r in body["removed"]}
        moved[body["art"]["original_path"]] = body["art"]["quarantine_path"]
        for original, mode in modes.items():
            self.assertEqual(stat.S_IMODE(os.stat(moved[original]).st_mode), mode, original)
        undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]})
        self.assertEqual(undo.status_code, 200, undo.get_json())
        for path, mode in modes.items():
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode, path)

    def test_m2_a_track_changed_just_before_its_move_is_refused_and_kept(self):
        album, paths, _art = self._album_with_art(folder="Late/Album", count=1)
        real_write = restore_ops._write_manifest

        def write_then_change(folder, manifest):
            real_write(folder, manifest)
            if manifest.get("status") == "applying":
                with open(paths[0], "ab") as fh:
                    fh.write(b"tail")

        with mock.patch.object(restore_ops, "_write_manifest", side_effect=write_then_change):
            res = self._post("/webmanager/import/rollback", self._payload(album))
        self.assertEqual(res.get_json()["error_code"], "ROLLBACK_COMPENSATED", res.get_json())
        self.assertTrue(Path(paths[0]).read_bytes().endswith(b"tail"))
        self.assertIsNotNone(self.lib.get_album(album.id))
        qroot = restore_ops._quarantine_root()
        left = [f for d, _s, fs in os.walk(qroot) for f in fs if not f.endswith(".json")]
        self.assertEqual(left, [])

    def test_p5_a_rollback_key_reused_for_another_request_is_a_collision(self):
        album, _paths, _art = self._album_with_art(folder="Coll/Album", count=1)
        payload = self._payload(album)
        first = self._post("/webmanager/import/rollback", payload, key="k_rollback")
        self.assertEqual(first.status_code, 200, first.get_json())
        self._restart(drop_registry=True)
        other = self._post("/webmanager/import/rollback", dict(payload, item_ids=[999]), key="k_rollback")
        self.assertEqual((other.status_code, other.get_json()["error_code"]), (409, "OPERATION_COLLISION"))
        same = self._post("/webmanager/import/rollback", payload, key="k_rollback")
        self.assertEqual(same.status_code, 200, same.get_json())

    def test_p5_an_undo_key_reused_for_another_request_is_a_collision(self):
        album, _paths, _art = self._album_with_art(folder="UColl/Album", count=1)
        body = self._post("/webmanager/import/rollback", self._payload(album)).get_json()
        qid = body["quarantine_id"]
        self.assertEqual(self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid},
                                    key="k_undo").status_code, 200)
        self._restart(drop_registry=True)
        other = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid, "note": "x"}, key="k_undo")
        self.assertEqual((other.status_code, other.get_json()["error_code"]), (409, "OPERATION_COLLISION"))

    def test_n1_every_key_keeps_its_answer_after_retention(self):
        album, paths, _art = self._album_with_art(folder="Keys/Album", count=2)
        payload = self._payload(album)
        with mock.patch.object(restore_ops, "_prune_empty_dirs", side_effect=OSError("disk")), \
                mock.patch.object(restore_ops, "_restore_album_row", side_effect=OSError("db")):
            first = self._post("/webmanager/import/rollback", payload, key="k_rb")
        self.assertEqual(first.get_json()["error_code"], "ROLLBACK_FAILED")
        qid = self._read_quarantine_id()
        real, calls = restore_ops._readd, []

        def fail_once(*args, **kwargs):
            out = real(*args, **kwargs)
            calls.append(1)
            if len(calls) == 1:
                raise OSError("simulated")
            return out

        with mock.patch.object(restore_ops, "_readd", side_effect=fail_once):
            u1 = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key="k_u1")
        self.assertEqual(u1.get_json()["error_code"], "UNDO_INCOMPLETE", u1.get_json())
        u2 = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key="k_u2")
        self.assertEqual(u2.status_code, 200, u2.get_json())
        self._restart(drop_registry=True)
        replay_rb = self._post("/webmanager/import/rollback", payload, key="k_rb")
        self.assertEqual((replay_rb.status_code, replay_rb.get_json()["error_code"]), (500, "ROLLBACK_FAILED"))
        self.assertIsNotNone(self.lib.get_album(album.id))  # it did not run again
        replay_u1 = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key="k_u1")
        self.assertEqual((replay_u1.status_code, replay_u1.get_json()["error_code"]), (500, "UNDO_INCOMPLETE"))
        replay_u2 = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key="k_u2")
        self.assertEqual(replay_u2.status_code, 200, replay_u2.get_json())
        self.assertTrue(all(os.path.isfile(p) for p in paths))

    def _read_quarantine_id(self):
        root = restore_ops._quarantine_root()
        names = [n for n in os.listdir(root) if restore_ops._manifest_dir(n)]
        self.assertEqual(len(names), 1)
        return names[0]

    def test_n4_a_failure_before_the_first_write_is_not_started(self):
        album, paths, _art = self._album_with_art(folder="N4/Album", count=1)
        qid = self._post("/webmanager/import/rollback", self._payload(album)).get_json()["quarantine_id"]
        with mock.patch.object(restore_ops, "_restore_album_row", side_effect=OSError("db locked")):
            res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key="k_n4")
        self.assertEqual((res.status_code, res.get_json()["error_code"]), (409, "UNDO_NOT_STARTED"))
        self.assertEqual(self._read_manifest(qid)["status"], "applied")
        again = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key="k_n4")
        self.assertEqual(again.status_code, 200, again.get_json())
        self.assertTrue(os.path.isfile(paths[0]))

    def test_p7_the_saved_registry_keeps_no_reservation_token(self):
        album, _paths, _art = self._album_with_art(folder="P7/Album", count=1)
        self.assertEqual(self._post("/webmanager/import/rollback", self._payload(album), key="k_p7").status_code, 200)
        self.assertTrue(ops._durable_file and os.path.exists(ops._durable_file))
        saved = json.loads(Path(ops._durable_file).read_text())
        self.assertTrue(saved)
        self.assertFalse(any("_token" in entry for entry in saved))

    def test_probe_a_resumed_undo_restores_every_field(self):
        album, _paths, _art = self._album_with_art(folder="Rows/Album", count=2)
        before = {i.id: dict(i) for i in album.items()}
        qid = self._post("/webmanager/import/rollback", self._payload(album)).get_json()["quarantine_id"]
        real, calls = restore_ops._readd, []

        def fail_after_first(*args, **kwargs):
            out = real(*args, **kwargs)
            calls.append(1)
            if len(calls) == 1:
                raise OSError("simulated")
            return out

        with mock.patch.object(restore_ops, "_readd", side_effect=fail_after_first):
            self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        self.assertEqual(self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}).status_code, 200)
        after = {i.id: dict(i) for i in self.lib.get_album(album.id).items()}
        self.assertEqual(after, before)

    def test_probe_concurrent_undos_with_one_key_restore_once(self):
        album, paths, _art = self._album_with_art(folder="Conc/Album", count=2)
        qid = self._post("/webmanager/import/rollback", self._payload(album)).get_json()["quarantine_id"]
        barrier, answers = threading.Barrier(3), []

        def undo():
            barrier.wait()
            res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key="k_same")
            answers.append(res.status_code)

        workers = [threading.Thread(target=undo) for _ in range(3)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(30)
        self.assertEqual(sorted(answers).count(200) + sorted(answers).count(202), 3, answers)
        self.assertEqual(len(list(self.lib.get_album(album.id).items())), 2)
        self.assertTrue(all(os.path.isfile(p) for p in paths))
        self.assertEqual(self._read_manifest(qid)["status"], "undone")


if __name__ == "__main__":
    unittest.main()
