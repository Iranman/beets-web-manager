"""#893 round 4: QA's round-3 matrix (a process killed at every step of a
pinned move, in both directions, and inside ``settle``; settle abuse; undo
keys), adopted with its assertions, plus R3-4 (a stranded source is never
"compensated"), R3-6 (an interrupted put-back is finished), R3-10 (no hard
links: a refusal before anything moves), R3-1, R3-2 and R3-5. Linux only:
the moves need dir_fd, the crashes need fork."""

import errno
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.composite_workflows as cw
import beetsplug.webmanager.pinned_fs as pinned_fs
import beetsplug.webmanager.restore_ops as restore_ops
from tests.test_arch004_023_real_restore import _sha, needs_pinned_fs
from tests.test_wb01_rollback_invariant_t import _RollbackBase


class ProcessStopped(BaseException):
    pass


MOVE_STEPS = ("after_create", "after_fsync", "after_link", "after_unlink_incoming",
              "after_rename", "after_unlink_aside")


def _in_child(step, fn):
    """Fork; the child runs fn() and _exits at ``step``; 3 = step not reached."""
    pid = os.fork()
    if pid == 0:
        real = {n: getattr(os, n) for n in ("open", "fsync", "rename", "unlink", "link")}
        state = {"fsync": 0}

        def w_open(name, flags, *a, **k):
            fd = real["open"](name, flags, *a, **k)
            if step == "after_create" and flags & os.O_EXCL:
                os._exit(0)
            return fd

        def w_fsync(fd):
            real["fsync"](fd)
            state["fsync"] += 1
            if step == "after_fsync" and state["fsync"] == 1:
                os._exit(0)

        def w_link(a, b, *x, **k):
            real["link"](a, b, *x, **k)
            if step == "after_link" and "wm-incoming" in str(a):
                os._exit(0)
            if step == "settle_after_putback_link" and "wm-moving" in str(a):
                os._exit(0)

        def w_rename(a, b, *x, **k):
            real["rename"](a, b, *x, **k)
            if step == "after_rename":
                os._exit(0)

        def w_unlink(name, *x, **k):
            real["unlink"](name, *x, **k)
            if step == "after_unlink_incoming" and "wm-incoming" in str(name):
                os._exit(0)
            if step in ("after_unlink_aside", "settle_after_unlink_aside") and "wm-moving" in str(name):
                os._exit(0)
            if step == "settle_after_unlink_incoming" and "wm-incoming" in str(name):
                os._exit(0)

        try:
            with mock.patch.object(pinned_fs, "supported", return_value=True), \
                    mock.patch.object(os, "open", w_open), mock.patch.object(os, "fsync", w_fsync), \
                    mock.patch.object(os, "link", w_link), \
                    mock.patch.object(os, "rename", w_rename), mock.patch.object(os, "unlink", w_unlink):
                fn()
        except BaseException:
            os._exit(4)
        os._exit(3)
    _pid, status = os.waitpid(pid, 0)
    return os.WEXITSTATUS(status)


def _private(root):
    return sorted(os.path.join(d, f) for d, _s, fs in os.walk(root) for f in fs if ".wm-" in f)


class R3MatrixTests(_RollbackBase):
    def _crash_rollback(self, album, step, which=0):
        real, calls = restore_ops._move_no_clobber, []

        def crash(src, dst, *args):
            calls.append(1)
            if len(calls) - 1 == which:
                code = _in_child(step, lambda: real(src, dst, *args))
                self.assertEqual(code, 0, f"{step}: child code {code}")
                raise ProcessStopped()
            return real(src, dst, *args)

        with mock.patch.object(restore_ops, "_move_no_clobber", side_effect=crash):
            with self.assertRaises(ProcessStopped):
                self._post("/webmanager/import/rollback", self._payload(album), key=f"k_rb_{album.id}")
        self._restart(drop_registry=True)
        return next(n for n in os.listdir(self.quarantine)
                    if restore_ops._manifest_dir(n) and self._read_manifest(n)["album_id"] == album.id)

    def test_rollback_direction_matrix(self):
        for step in MOVE_STEPS:
            with self.subTest(step=step):
                album, paths, art = self._album_with_art(folder=f"R_{step}/Album", count=2)
                hashes = {p: _sha(p) for p in paths + [art]}
                ids = sorted(i.id for i in album.items())
                qid = self._crash_rollback(album, step)
                rp = self._post("/webmanager/import/rollback", self._payload(album), key=f"k_rb_{album.id}")
                self.assertEqual(rp.get_json().get("error_code"), "ROLLBACK_FAILED", rp.get_json())
                undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
                print(f"\n[R3 rollback {step}] undo {undo.status_code}; private left: "
                      f"lib={_private(self.music)} q={_private(self.quarantine)}")
                self.assertEqual(undo.status_code, 200, (step, undo.get_json()))
                for p, h in hashes.items():
                    self.assertEqual(_sha(p), h, (step, p))
                self.assertEqual(sorted(i.id for i in self.lib.get_album(album.id).items()), ids)
                self.assertEqual(_private(os.path.join(self.music, f"R_{step}")), [], step)

    def test_undo_direction_matrix(self):
        for step in MOVE_STEPS:
            with self.subTest(step=step):
                album, paths, art = self._album_with_art(folder=f"U_{step}/Album", count=2)
                hashes = {p: _sha(p) for p in paths + [art]}
                qid = self._post("/webmanager/import/rollback", self._payload(album)).get_json()["quarantine_id"]
                real = restore_ops._move_no_clobber

                def crash(src, dst, *args):
                    code = _in_child(step, lambda: real(src, dst, *args))
                    self.assertEqual(code, 0, f"{step}: child code {code}")
                    raise ProcessStopped()

                with mock.patch.object(restore_ops, "_move_no_clobber", side_effect=crash):
                    with self.assertRaises(ProcessStopped):
                        self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key=f"ku_{step}")
                self._restart(drop_registry=True)
                again = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}, key=f"ku2_{step}")
                print(f"\n[R3 undo {step}] second undo {again.status_code} {again.get_json().get('error_code')}; "
                      f"private left: lib={_private(os.path.join(self.music, f'U_{step}'))} "
                      f"q={_private(os.path.join(self.quarantine, qid))}")
                self.assertEqual(again.status_code, 200, (step, again.get_json()))
                for p, h in hashes.items():
                    self.assertEqual(_sha(p), h, (step, p))

    def test_crash_inside_settle(self):
        # A rollback that died after the aside rename leaves a move to settle;
        # the undo's settle itself is then killed at each of its steps.
        for step in ("settle_after_unlink_incoming", "settle_after_unlink_aside"):
            with self.subTest(step=step):
                album, paths, art = self._album_with_art(folder=f"S_{step}/Album", count=2)
                hashes = {p: _sha(p) for p in paths + [art]}
                crash_at = "after_link" if step == "settle_after_unlink_incoming" else "after_rename"
                qid = self._crash_rollback(album, crash_at)
                real_settle = pinned_fs.settle
                ran = []

                def settle_crash(*a, **k):
                    if not ran:
                        ran.append(1)
                        code = _in_child(step, lambda: real_settle(*a, **k))
                        print(f"\n[R3 settle {step}] child code {code} (0 = crashed at step, 3 = step not reached)")
                        raise ProcessStopped()
                    return real_settle(*a, **k)

                with mock.patch.object(pinned_fs, "settle", side_effect=settle_crash):
                    with self.assertRaises(ProcessStopped):
                        self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
                self._restart(drop_registry=True)
                again = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
                print(f"[R3 settle {step}] next undo {again.status_code} {again.get_json()}")
                self.assertEqual(again.status_code, 200, (step, again.get_json()))
                for p, h in hashes.items():
                    self.assertEqual(_sha(p), h, (step, p))

    def test_crash_inside_settle_put_back(self):
        """settle puts an aside back (the placed copy is missing), and dies
        between the link and the aside unlink."""
        album, paths, art = self._album_with_art(folder="SP/Album", count=1)
        hashes = {p: _sha(p) for p in paths + [art]}
        qid = self._crash_rollback(album, "after_rename")
        m = self._read_manifest(qid)
        qfile = m["items"][0]["quarantine_path"]
        os.rename(qfile, qfile + ".hold")  # the placed copy is gone: settle must put the aside back
        real_settle = pinned_fs.settle
        ran = []

        def settle_crash(*a, **k):
            if not ran:
                ran.append(1)
                code = _in_child("settle_after_putback_link", lambda: real_settle(*a, **k))
                print(f"\n[R3 settle put-back] child code {code}")
                raise ProcessStopped()
            return real_settle(*a, **k)

        with mock.patch.object(pinned_fs, "settle", side_effect=settle_crash):
            with self.assertRaises(ProcessStopped):
                self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        self._restart(drop_registry=True)
        again = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        print(f"[R3 settle put-back] next undo {again.status_code} {again.get_json()}; "
              f"original exists={os.path.exists(paths[0])} sha_ok={os.path.exists(paths[0]) and _sha(paths[0]) == hashes[paths[0]]}; "
              f"private={_private(self.music)}")
        # R3-6: the put-back the crash cut short is finished, not "stranded".
        self.assertEqual(again.status_code, 200, again.get_json())
        for p, h in hashes.items():
            self.assertEqual(_sha(p), h, p)
        self.assertEqual(_private(self.music), [])

    def _two_track_crash(self, folder):
        album, paths, art = self._album_with_art(folder=folder, count=2)
        hashes = {p: _sha(p) for p in paths + [art]}
        qid = self._crash_rollback(album, "after_rename", which=1)  # second track mid-move
        return album, paths, art, hashes, qid

    def _edit(self, qid, fn):
        path = self._manifest(qid)
        m = json.loads(path.read_text())
        fn(m)
        path.write_text(json.dumps(m))

    def test_settle_abuse_foreign_names(self):
        album, paths, art, hashes, qid = self._two_track_crash("AB/Album")

        def point_first_at_second(m):
            m["items"][0]["move_names"] = dict(m["items"][0]["move_names"],
                                               incoming=m["items"][1]["move_names"]["incoming"],
                                               aside=m["items"][1]["move_names"]["aside"])
        self._edit(qid, point_first_at_second)
        res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        print(f"\n[R3 abuse foreign names] {res.status_code} {res.get_json()}")
        for p, h in hashes.items():
            print(f"   {os.path.basename(p)} exists={os.path.exists(p)} correct={os.path.exists(p) and _sha(p) == h}")
        print("   private:", _private(self.music))
        qfiles = sorted(os.listdir(os.path.join(self.quarantine, qid, "files")))
        print("   quarantine files:", qfiles)
        self.assertNotEqual(res.status_code, 200)
        for p, h in hashes.items():  # never another track's bytes at a name
            self.assertTrue(not os.path.exists(p) or _sha(p) == h, p)

    def test_settle_abuse_non_engine_names(self):
        for bad in ("01 Track.wav", "../x", ".wm-moving-zz", ".wm-moving-0123456789abcdef/x"):
            with self.subTest(bad=bad):
                album, paths, art, hashes, qid = self._two_track_crash(f"NE{abs(hash(bad))}/Album")
                self._edit(qid, lambda m: m["items"][1]["move_names"].update(aside=bad))
                res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
                print(f"\n[R3 abuse name {bad!r}] {res.status_code} {res.get_json().get('error_code')}")
                self.assertNotEqual(res.status_code, 200)
                self.assertTrue(os.path.isfile(paths[0]) or os.path.isfile(self._read_manifest(qid)["items"][0]["quarantine_path"]))

    def test_settle_abuse_paths_of_another_record(self):
        album, paths, art, hashes, qid = self._two_track_crash("AP/Album")
        self._edit(qid, lambda m: m["items"][0].update(move_names=dict(m["items"][1]["move_names"])))
        res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        print(f"\n[R3 abuse other record's from/to] {res.status_code} {res.get_json().get('error_code')}")
        self.assertNotEqual(res.status_code, 200)

    def test_settle_swapped_aside(self):
        album, paths, art, hashes, qid = self._two_track_crash("SW/Album")
        aside = [p for p in _private(self.music) if "wm-moving" in p]
        self.assertEqual(len(aside), 1, aside)
        os.remove(aside[0])
        Path(aside[0]).write_bytes(b"someone else's bytes")
        res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        print(f"\n[R3 swapped aside] {res.status_code} {res.get_json()}")
        print(f"   second original now: {Path(paths[1]).read_bytes()[:25] if os.path.exists(paths[1]) else 'missing'}; "
              f"swapped file still at aside: {os.path.exists(aside[0])}")
        q2 = self._read_manifest(qid)["items"][1]["quarantine_path"]
        print(f"   engine copy in quarantine intact: {os.path.exists(q2) and _sha(q2) == hashes[paths[1]]}")
        self.assertTrue(os.path.exists(q2) and _sha(q2) == hashes[paths[1]])
        self.assertEqual(res.get_json().get("error_code"), "MOVE_STRANDED")
        self.assertIn(os.path.basename(aside[0]), res.get_json()["error"])
        self.assertEqual(Path(aside[0]).read_bytes(), b"someone else's bytes")
        self.assertFalse(os.path.exists(paths[1]))

    def test_stranded_message(self):
        album, paths, art, hashes, qid = self._two_track_crash("MS/Album")
        # Copy missing and the original name taken: the aside can be neither
        # proved copied nor put back.
        m = self._read_manifest(qid)
        os.rename(m["items"][1]["quarantine_path"], m["items"][1]["quarantine_path"] + ".hold")
        Path(paths[1]).write_bytes(b"a new file at the name")
        res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        print(f"\n[R3 MOVE_STRANDED] {res.status_code} {res.get_json()}")
        body = res.get_json()
        self.assertEqual((res.status_code, body.get("error_code")), (409, "MOVE_STRANDED"))
        self.assertNotIn("[Errno", body["error"])
        self.assertIn("run the undo again", body["error"])
        self.assertIn(".wm-moving-", body["error"])


class R3KeyTests(_RollbackBase):
    def test_reused_undo_key_other_record(self):
        a, _p, _ = self._album_with_art(folder="KA/Album", count=1)
        b, _p2, _ = self._album_with_art(folder="KB/Album", count=1)
        qa = self._post("/webmanager/import/rollback", self._payload(a)).get_json()["quarantine_id"]
        qb = self._post("/webmanager/import/rollback", self._payload(b)).get_json()["quarantine_id"]
        self.assertEqual(self._post("/webmanager/import/rollback/undo", {"quarantine_id": qa}, key="K").status_code, 200)
        self._restart(drop_registry=True)
        res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qb}, key="K")
        print("\n[R3 keys] reused key on B ->", res.status_code, res.get_json().get("error_code"),
              "; B restored:", self.lib.get_album(b.id) is not None)
        self.assertEqual(res.get_json().get("error_code"), "OPERATION_COLLISION")
        self.assertIsNone(self.lib.get_album(b.id))

    def test_concurrent_undos(self):
        import threading
        a, _p, _ = self._album_with_art(folder="KC/Album", count=1)
        q = self._post("/webmanager/import/rollback", self._payload(a)).get_json()["quarantine_id"]
        gate, codes = threading.Barrier(2), {}

        def run(key):
            gate.wait(5)
            r = self._post("/webmanager/import/rollback/undo", {"quarantine_id": q}, key=key)
            codes[key] = (r.status_code, (r.get_json() or {}).get("error_code"))

        ts = [threading.Thread(target=run, args=(k,)) for k in ("k1", "k2")]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        self._restart(drop_registry=True)
        replay = {}
        for k in ("k1", "k2"):
            r = self._post("/webmanager/import/rollback/undo", {"quarantine_id": q}, key=k)
            replay[k] = (r.status_code, (r.get_json() or {}).get("error_code"))
        print("\n[R3 keys] concurrent first:", codes, "replay:", replay)
        self.assertEqual(codes, replay)


class R34StrandedIsNeverCompensatedTests(_RollbackBase):
    """QA's R3-4 reproduction: the aside check fails and another file has
    taken the source's name, so the source cannot be put back."""

    def test_r3_4_a_stranded_source_makes_the_rollback_incomplete(self):
        album, paths, _art = self._album_with_art(folder="R34/Album", count=1)
        real_lstat, fired = pinned_fs._lstat, []

        def after_aside(dfd, name):
            if "wm-moving" in name and not fired:
                fired.append(1)
                Path(paths[0]).write_bytes(b"someone else's file")
                return None
            return real_lstat(dfd, name)

        with mock.patch.object(pinned_fs, "_lstat", side_effect=after_aside):
            res = self._post("/webmanager/import/rollback", self._payload(album))
        body = res.get_json()
        self.assertEqual((res.status_code, body.get("error_code")), (500, "ROLLBACK_FAILED"), body)
        self.assertNotIn("nothing was changed", body["error"])
        self.assertNotIn("[Errno", body["error"])
        aside = [f for f in os.listdir(os.path.dirname(paths[0])) if f.startswith(".wm-moving-")]
        self.assertEqual(len(aside), 1)
        self.assertIn(aside[0], body["error"])
        qid = next(n for n in os.listdir(self.quarantine) if restore_ops._manifest_dir(n))
        manifest = self._read_manifest(qid)
        self.assertEqual(manifest["status"], "incomplete")
        self.assertIn(aside[0], manifest["error"])


class NoHardLinksTests(_RollbackBase):
    """R3-10: a folder whose filesystem has no hard links refuses before
    anything moves, with its own code and next step."""

    def _no_links(self):
        def eperm(*_a, **_k):
            raise OSError(errno.EPERM, "Operation not permitted")
        return mock.patch.object(pinned_fs.os, "link", side_effect=eperm)

    def _state(self, album, paths, art):
        return ({p: _sha(p) for p in paths + [art]}, sorted(i.id for i in album.items()))

    def test_rollback_and_its_dry_run_refuse(self):
        album, paths, art = self._album_with_art(folder="NL/Album", count=2)
        os.makedirs(self.quarantine, exist_ok=True)  # the dry run probes the quarantine folder only
        before = self._state(album, paths, art)
        with self._no_links(), mock.patch.object(pinned_fs, "supported", return_value=True):
            dry = self._post("/webmanager/import/rollback", dict(self._payload(album), dry_run=True))
            res = self._post("/webmanager/import/rollback", self._payload(album), key="k_nl")
        for r in (dry, res):
            self.assertEqual((r.status_code, r.get_json().get("error_code")), (409, "LINK_UNSUPPORTED"), r.get_json())
            self.assertIn("hard links", r.get_json()["error"])
        self.assertEqual(self._state(self.lib.get_album(album.id), paths, art), before)
        self.assertFalse(any(restore_ops._manifest_dir(n) for n in os.listdir(self.quarantine)))
        self.assertEqual(_private(self.music) + _private(self.quarantine), [])
        self.assertIn("LINK_UNSUPPORTED", cw._IMPORT_ROLLBACK_REFUSALS)
        # Links back: the same key runs (the refusal forgot it).
        self.assertEqual(self._post("/webmanager/import/rollback", self._payload(album), key="k_nl").status_code, 200)

    def test_undo_refuses_and_leaves_the_quarantine_as_it_is(self):
        album, paths, art = self._album_with_art(folder="NU/Album", count=2)
        hashes = {p: _sha(p) for p in paths + [art]}
        qid = self._post("/webmanager/import/rollback", self._payload(album)).get_json()["quarantine_id"]
        qfiles = sorted(os.listdir(os.path.join(self.quarantine, qid, "files")))
        with self._no_links(), mock.patch.object(pinned_fs, "supported", return_value=True):
            res = self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid})
        self.assertEqual((res.status_code, res.get_json().get("error_code")), (409, "LINK_UNSUPPORTED"))
        self.assertEqual(sorted(os.listdir(os.path.join(self.quarantine, qid, "files"))), qfiles)
        self.assertFalse(any(os.path.exists(p) for p in paths))
        self.assertEqual(self._read_manifest(qid)["status"], "applied")
        self.assertEqual(self._post("/webmanager/import/rollback/undo", {"quarantine_id": qid}).status_code, 200)
        for p, h in hashes.items():
            self.assertEqual(_sha(p), h)


@needs_pinned_fs
class PinnedRoundFourUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.src_dir = os.path.join(self.root, "lib", "Album")
        os.makedirs(self.src_dir)
        self.src = os.path.join(self.src_dir, "01.wav")
        Path(self.src).write_bytes(b"original audio")
        self.dst = os.path.join(self.root, "q", "files", "01.wav")
        self.sha = _sha(self.src)

    def test_r3_10_a_move_without_hard_links_refuses_before_anything_moves(self):
        def eperm(*_a, **_k):
            raise OSError(errno.EPERM, "Operation not permitted")

        with mock.patch.object(pinned_fs.os, "link", side_effect=eperm), \
                mock.patch.object(pinned_fs, "supported", return_value=True):
            self.assertFalse(pinned_fs.links_work(self.root, self.dst))
            with self.assertRaises(pinned_fs.LinkUnsupported):
                pinned_fs.move_no_clobber(self.root, self.src, self.root, self.dst)
        self.assertEqual(os.listdir(self.src_dir), ["01.wav"])
        self.assertEqual(Path(self.src).read_bytes(), b"original audio")
        self.assertEqual(os.listdir(os.path.dirname(self.dst)), [])
        self.assertTrue(pinned_fs.links_work(self.root, self.dst))
        self.assertEqual(os.listdir(os.path.dirname(self.dst)), [])  # the probe cleans up

    def test_r3_6_a_put_back_cut_short_after_its_link_is_finished(self):
        names = pinned_fs.new_move_names()
        aside = os.path.join(self.src_dir, names["aside"])
        os.link(self.src, aside)  # the put-back's link ran, its unlink did not
        self.assertEqual(pinned_fs.settle(self.root, self.src, self.root, self.dst, names, self.sha), "restored")
        self.assertEqual(os.listdir(self.src_dir), ["01.wav"])
        self.assertEqual(Path(self.src).read_bytes(), b"original audio")

    def test_r3_6_another_file_at_the_name_is_still_stranded(self):
        names = pinned_fs.new_move_names()
        aside = os.path.join(self.src_dir, names["aside"])
        os.rename(self.src, aside)
        Path(self.src).write_bytes(b"other")
        with self.assertRaises(pinned_fs.Stranded) as ctx:
            pinned_fs.settle(self.root, self.src, self.root, self.dst, names, self.sha)
        self.assertNotIn("[Errno", str(ctx.exception))
        self.assertEqual(Path(aside).read_bytes(), b"original audio")
        self.assertEqual(Path(self.src).read_bytes(), b"other")

    def test_r3_5_settle_refuses_an_aside_that_is_not_the_recorded_file(self):
        names = pinned_fs.new_move_names()
        aside = os.path.join(self.src_dir, names["aside"])
        os.rename(self.src, aside)
        Path(aside).write_bytes(b"swapped")
        with self.assertRaises(pinned_fs.Stranded):
            pinned_fs.settle(self.root, self.src, self.root, self.dst, names, self.sha)
        self.assertEqual(sorted(os.listdir(self.src_dir)), [names["aside"]])

    def test_r3_1_settle_refuses_names_it_did_not_make(self):
        good = pinned_fs.new_move_names()
        other = pinned_fs.new_move_names()
        for bad in ({"incoming": good["incoming"], "aside": other["aside"]},
                    {"incoming": good["aside"], "aside": good["incoming"]},
                    {"incoming": "../x", "aside": good["aside"]},
                    {"incoming": good["incoming"], "aside": "01.wav"}, None):
            with self.subTest(bad=bad), self.assertRaises(pinned_fs.PinnedPathError):
                pinned_fs.settle(self.root, self.src, self.root, self.dst, bad, self.sha)
        self.assertEqual(os.listdir(self.src_dir), ["01.wav"])

    def test_r3_2_a_copy_rewritten_after_it_is_placed_is_refused_and_the_source_kept(self):
        real = pinned_fs._unlink_if

        def rewrite_then_unlink(dfd, name, inode):
            with open(self.dst, "r+b") as fh:  # the owner rewrites the placed copy
                fh.write(b"X")
            return real(dfd, name, inode)

        with mock.patch.object(pinned_fs, "_unlink_if", side_effect=rewrite_then_unlink):
            with self.assertRaises(pinned_fs.SourceChanged):
                pinned_fs.move_no_clobber(self.root, self.src, self.root, self.dst, expected_sha256=self.sha)
        self.assertEqual(os.listdir(self.src_dir), ["01.wav"])
        self.assertEqual(Path(self.src).read_bytes(), b"original audio")
        self.assertFalse(os.path.exists(self.dst))


class RoundFiveTests(_RollbackBase):
    """#893 round 5: QA R4-1 (the exact-path restore checks hard links
    first), sec R4-1 (a preview never writes into album folders; a probe
    that fails for another reason refuses), sec R4-2 (the probe removes only
    its own names)."""

    def _moved_items(self, folder, count=2):
        album, paths = self._add_wav_album(count=count, folder=folder)
        items, moved = sorted(album.items(), key=lambda i: i.id), []
        for item, path in zip(items, paths):
            dst = os.path.join(self.music, "Canon", folder, os.path.basename(path))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(path, dst)
            item.path = os.fsencode(dst)
            item.store()
            moved.append(dst)
        self.lib._connection().commit()
        return items, paths, moved

    def _restore(self, items, paths, moved):
        return self._post("/webmanager/item-path/restore", {"items": [
            {"id": i.id, "path": p, "sha256": _sha(m)} for i, p, m in zip(items, paths, moved)]})

    def _unchanged(self, items, paths, moved, hashes):
        for i, p, m in zip(items, paths, moved):
            self.assertFalse(os.path.exists(p))
            self.assertEqual(_sha(m), hashes[m])
            self.assertEqual(os.fsdecode(self.lib.get_item(i.id).path), m)

    def test_r4_1_exact_path_restore_without_hard_links_refuses_with_nothing_moved(self):
        items, paths, moved = self._moved_items("XR/Album")
        hashes = {m: _sha(m) for m in moved}

        def eperm(*_a, **_k):
            raise OSError(errno.EPERM, "Operation not permitted")

        with mock.patch.object(pinned_fs.os, "link", side_effect=eperm), \
                mock.patch.object(pinned_fs, "supported", return_value=True):
            res = self._restore(items, paths, moved)
        self.assertEqual((res.status_code, res.get_json().get("error_code")), (409, "LINK_UNSUPPORTED"), res.get_json())
        self._unchanged(items, paths, moved, hashes)
        self.assertEqual(_private(self.music), [])
        res = self._restore(items, paths, moved)
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertTrue(res.get_json()["success"])

    def test_r4_1_a_probe_that_cannot_run_refuses_the_exact_path_restore(self):
        items, paths, moved = self._moved_items("XE/Album")
        hashes = {m: _sha(m) for m in moved}
        with mock.patch.object(pinned_fs, "links_work", side_effect=PermissionError(errno.EACCES, "Permission denied")):
            res = self._restore(items, paths, moved)
        self.assertEqual((res.status_code, res.get_json().get("error_code")), (409, "LINK_CHECK_FAILED"))
        self._unchanged(items, paths, moved, hashes)

    def test_sec_r4_1_the_dry_run_never_writes_into_album_folders(self):
        album, paths, art = self._album_with_art(folder="DR/Album", count=2)
        os.makedirs(self.quarantine, exist_ok=True)
        folder = os.path.dirname(paths[0])
        before = (sorted(os.listdir(folder)), os.stat(folder).st_mtime_ns)
        probed = []
        real = pinned_fs.links_work

        def spy(root, path):
            probed.append(path)
            return real(root, path)

        with mock.patch.object(pinned_fs, "links_work", side_effect=spy):
            res = self._post("/webmanager/import/rollback", dict(self._payload(album), dry_run=True))
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual((sorted(os.listdir(folder)), os.stat(folder).st_mtime_ns), before)
        self.assertTrue(probed)
        self.assertTrue(all(not p.startswith(self.music + os.sep) for p in probed), probed)

    def test_sec_r4_1_a_probe_that_cannot_run_refuses_the_rollback(self):
        album, paths, art = self._album_with_art(folder="PE/Album", count=2)
        hashes = {p: _sha(p) for p in paths + [art]}
        with mock.patch.object(pinned_fs, "links_work", side_effect=PermissionError(errno.EACCES, "Permission denied")):
            res = self._post("/webmanager/import/rollback", self._payload(album), key="k_pe")
        body = res.get_json()
        self.assertEqual((res.status_code, body.get("error_code")), (409, "LINK_CHECK_FAILED"), body)
        self.assertIn("nothing was changed", body["error"])
        self.assertIn("LINK_CHECK_FAILED", cw._IMPORT_ROLLBACK_REFUSALS)
        for p, h in hashes.items():
            self.assertEqual(_sha(p), h)
        self.assertIsNotNone(self.lib.get_album(album.id))

    def test_sec_r4_2_the_probe_removes_only_its_own_names(self):
        folder = os.path.join(self.music, "PR")
        os.makedirs(folder)
        tag = b"\x01" * 8
        theirs = os.path.join(folder, f".wm-linkprobe-{tag.hex()}-2")
        Path(theirs).write_bytes(b"not the probe's")
        with mock.patch.object(pinned_fs.os, "urandom", return_value=tag):
            with self.assertRaises(FileExistsError):
                pinned_fs.links_work(self.music, os.path.join(folder, "x"))
        self.assertEqual(os.listdir(folder), [os.path.basename(theirs)])
        self.assertEqual(Path(theirs).read_bytes(), b"not the probe's")
