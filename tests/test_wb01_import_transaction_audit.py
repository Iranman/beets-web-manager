"""WB-01 Stage 4: import transaction audit, rollback and list performance.

Q1b-D10  a confirmed import records what it created (items, files, paths) and
         says rollback is available exactly when its executor can run.
Q1b-D07  the Import+Tag job wrapper and the confirmed-import record it creates
         are a linked parent/child pair with one coherent rollback story.
Q1b-D12  rollback quarantines the album art too, removes only the folders it
         left empty, and names the quarantine folder.
Q1b-D11  GET /api/transactions/<id>/rollback-preview says what a rollback
         would do, read-only.
Q1b-D13  a rolled-back import leaves Recently Imported.
Q1-D05   a job label's free text never picks the operation type.
PD-11    listing 10k+ transactions reads only the returned rows.
PD-13    the list is newest-created first, not newest-written first.
"""

import json
import os
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import backend.composite_workflows as cw
import backend.transaction_engine as te
from backend.transaction_engine import TransactionStore, parent_transaction
from backend.beets_adapter import BeetsAdapterError, BeetsAdapterNotFoundError
import beetsplug.webmanager.operations as ops_mod
from tests.test_arch004_023_real_restore import RealRestoreBase, _Bridge, _image, _sha, needs_pinned_fs
from tests.test_staging_mutation_hardening import _RouteEnv as _RouteEnvBase

REL = "11111111-1111-1111-1111-111111111111"
RG = "22222222-2222-2222-2222-222222222222"


def _import_adapter(album_id=9, items=((31, "/music/A/B/01.flac"), (32, "/music/A/B/02.flac"))):
    ad = mock.MagicMock()
    rows = [[], [{"id": album_id, "mb_albumid": REL, "mb_releasegroupid": RG}]]
    ad.find_all_albums_by_mb_albumid.side_effect = lambda _rid: rows.pop(0) if len(rows) > 1 else rows[0]
    ad.find_all_items_by_album_id.return_value = [{"id": i, "path": p} for i, p in items]
    return ad


# ---------------------------------------------------------------------------
# Q1b-D10: the import's audit record
# ---------------------------------------------------------------------------

class ConfirmedImportAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TransactionStore(tmp.name)

    def _run(self, ad):
        plan = cw.plan_confirmed_import({"source_folder": "/downloads/A", "mb_albumid": REL,
                                         "mb_releasegroupid": RG}, store=self.store)
        return cw.apply_confirmed_import(plan["operation_id"], adapter=ad, store=self.store), \
            self.store.get(plan["operation_id"])

    def test_completed_import_records_items_files_paths_and_rollback(self):
        res, tx = self._run(_import_adapter())
        self.assertTrue(res["ok"], res)
        self.assertEqual(tx["status"], "Completed")
        self.assertEqual((tx["counts"]["items"], tx["counts"]["files"], tx["counts"]["changes"]), (2, 2, 2))
        self.assertEqual([(c["action"], c["item_id"], c["path"]) for c in tx["changes"]],
                         [("import_add", 31, "/music/A/B/01.flac"), ("import_add", 32, "/music/A/B/02.flac")])
        self.assertTrue(tx["rollback"]["available"])
        self.assertEqual(tx["rollback"]["reason"], "")

    def test_failed_import_with_rows_records_them_and_offers_rollback(self):
        ad = _import_adapter()
        ad.find_all_albums_by_mb_albumid.side_effect = None
        rows = [[], [{"id": 9, "mb_albumid": REL, "mb_releasegroupid": "33333333-3333-3333-3333-333333333333"}]]
        ad.find_all_albums_by_mb_albumid.side_effect = lambda _rid: rows.pop(0) if len(rows) > 1 else rows[0]
        res, tx = self._run(ad)
        self.assertEqual(res["code"], "release_group_mismatch")
        self.assertEqual(tx["status"], "Failed")
        self.assertEqual(tx["counts"]["items"], 2)
        self.assertTrue(tx["rollback"]["available"])
        self.assertNotIn("item_paths", tx["metadata"]["engine_result"])

    def test_qa_n8_lock_busy_and_verify_failure_still_count_the_files(self):
        from backend.resource_locks import ResourceLockConflictError
        busy = mock.patch.object(cw, "_apply_locks",
                                 side_effect=ResourceLockConflictError("album:9", {"owner": "other"}, "me"))
        ad_fail = _import_adapter()
        rows = [[{"id": 31, "path": "/music/A/B/01.flac"}, {"id": 32, "path": "/music/A/B/02.flac"}]]
        ad_fail.find_all_items_by_album_id.side_effect = (
            lambda _aid: rows.pop(0) if rows else (_ for _ in ()).throw(RuntimeError("db gone")))
        for label, ad, patcher, code in (("lock busy", _import_adapter(), busy, "resource_busy"),
                                         ("verify failed", ad_fail, None, "import_verify_failed")):
            with self.subTest(label):
                if patcher:
                    with patcher:
                        res, tx = self._run(ad)
                else:
                    res, tx = self._run(ad)
                self.assertEqual(res["code"], code)
                self.assertEqual((tx["counts"]["items"], tx["counts"]["files"]), (2, 2))
                self.assertEqual([c["path"] for c in tx["changes"]],
                                 ["/music/A/B/01.flac", "/music/A/B/02.flac"])

    def test_nothing_imported_says_so_instead_of_not_captured(self):
        ad = mock.MagicMock()
        ad.find_all_albums_by_mb_albumid.return_value = []
        ad.run_import.return_value = {"skipped": []}
        res, tx = self._run(ad)
        self.assertEqual(res["code"], "not_imported")
        self.assertFalse(tx["rollback"]["available"])
        self.assertIn("Nothing was imported", tx["rollback"]["reason"])

    def test_preview_record_does_not_claim_uncaptured_data(self):
        plan = cw.plan_confirmed_import({"source_folder": "/downloads/A", "mb_albumid": REL}, store=self.store)
        tx = self.store.get(plan["operation_id"])
        self.assertNotIn("has not been captured", tx["rollback"]["reason"])


# ---------------------------------------------------------------------------
# Q1b-D07: one confirm, one linked parent/child pair
# ---------------------------------------------------------------------------

class ParentChildLinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TransactionStore(tmp.name)

    def test_transaction_created_inside_a_job_links_both_ways(self):
        wrapper = self.store.create(operation_type="Import", status="Running", summary="Import+Tag: X")
        with parent_transaction(wrapper["id"]):
            child = self.store.create(operation_type="Import", status="Preview", summary="Confirmed import")
        self.assertEqual(child["metadata"]["parent_transaction_id"], wrapper["id"])
        parent = self.store.get(wrapper["id"])
        self.assertEqual(parent["metadata"]["child_transaction_ids"], [child["id"]])
        self.assertIn(child["id"], parent["rollback"]["reason"])
        self.assertFalse(parent["rollback"]["available"])
        outside = self.store.create(operation_type="Import")
        self.assertNotIn("parent_transaction_id", outside["metadata"])


class WrappedJobLinkTests(_RouteEnvBase):
    """Through the real job hook: the Import+Tag wrapper and the confirmed
    import it plans are linked."""

    def setUp(self):
        super().setUp()
        import backend.transaction_service as ts
        from job_engine import JobStore
        self.jobs = JobStore(self.data / "jobs")
        for p in (mock.patch.object(ts, "jobs", self.jobs), mock.patch.object(ts, "transactions", self.store)):
            p.start()
            self.addCleanup(p.stop)
        ts._install_transaction_job_hooks()
        self.addCleanup(self.jobs.close)

    def test_import_tag_job_links_its_confirmed_import(self):
        seen = {}

        def body(log, cancel=None):
            seen["plan"] = cw.plan_confirmed_import({"source_folder": "/downloads/A", "mb_albumid": REL},
                                                    store=self.store)

        job = self.jobs.start_python(body, label="Import+Tag: A", metadata={"type": "import-folder"})
        deadline = time.time() + 10
        while job.status == "running" and time.time() < deadline:
            time.sleep(0.01)
        wrapper_id = job.metadata["transaction_id"]
        child = self.store.get(seen["plan"]["operation_id"])
        self.assertEqual(child["metadata"]["parent_transaction_id"], wrapper_id)
        wrapper = self.store.get(wrapper_id)
        self.assertEqual(wrapper["metadata"]["child_transaction_ids"], [child["id"]])
        self.assertIn(child["id"], wrapper["rollback"]["reason"])


# ---------------------------------------------------------------------------
# Q1-D05: classification ignores free text
# ---------------------------------------------------------------------------

class OperationTypeTests(unittest.TestCase):
    def test_folder_name_never_picks_the_operation(self):
        from backend.transaction_service import _transaction_operation_from_job as op
        self.assertEqual(op("Import: QA Duplicate Input", {}), "Import")
        self.assertEqual(op("Import+Tag: Artwork Collection", {}), "Import")
        self.assertEqual(op("Duplicate scan: /music", {}), "Duplicate Removal")
        self.assertEqual(op("Merge duplicate album 1→2", {}), "Duplicate Removal")
        self.assertEqual(op("Replace art: album 4", {}), "Replace")


# ---------------------------------------------------------------------------
# PD-11 / PD-13: listing a large store
# ---------------------------------------------------------------------------

class LargeStoreListTests(unittest.TestCase):
    COUNT = 10_500

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        base = 1_700_000_000.0
        logs = [f"line {n}" for n in range(40)]
        for n in range(cls.COUNT):
            tx_id = f"txn_{int(base) + n}_{n:012x}"
            status = "Running" if n % 1000 == 0 else "Completed"
            (cls.root / f"{tx_id}.json").write_text(json.dumps({
                "id": tx_id, "created_at": base + n, "status": status, "operation_type": "Import",
                "originating_job": f"job{n}", "summary": f"import {n}", "logs": logs, "changes": [],
                "metadata": {}, "rollback": {"available": False, "reason": ""}}), encoding="utf-8")
        # PD-13: write order disagrees with creation order (oldest written last).
        for n in range(20):
            tx_id = f"txn_{int(base) + n}_{n:012x}"
            os.utime(cls.root / f"{tx_id}.json", (time.time() + 100 + n, time.time() + 100 + n))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        getattr(te, "_INDEX_CACHE", {}).clear()
        self.store = TransactionStore(str(self.root))
        # Every record parse in the engine (old list() and the new _read alike).
        reads = self.reads = []
        real_loads = json.loads

        def counting(text, *a, **kw):
            reads.append(1)
            return real_loads(text, *a, **kw)
        patcher = mock.patch.object(te, "json", types.SimpleNamespace(
            loads=counting, dumps=json.dumps, dump=json.dump, load=json.load))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_warm_and_cold_lists_read_only_the_page(self):
        self.store.list(limit=50)  # builds (and persists) the index
        self.reads.clear()
        started = time.perf_counter()
        rows, total = self.store.list(limit=50)
        warm = time.perf_counter() - started
        self.assertEqual(total, self.COUNT)
        self.assertEqual(len(rows), 50)
        self.assertLessEqual(len(self.reads), 50)  # the 50 returned rows only
        self.assertLess(warm, 5.0)
        getattr(te, "_INDEX_CACHE", {}).clear()  # a restart: the persisted index is reused
        self.reads.clear()
        rows, total = TransactionStore(str(self.root)).list(limit=50, offset=100)
        self.assertEqual((len(rows), total), (50, self.COUNT))
        self.assertLessEqual(len(self.reads), 51)  # + the persisted index itself

    def test_route_limit_30_is_bounded(self):
        """GET /api/transactions?limit=30 on >10k records (took ~2 min on
        production before the index): only the page is parsed, each row still
        carries its rollback verdict, and a warm request stays under 2 s."""
        data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(data.cleanup)
        with mock.patch.dict(os.environ, {"WEB_MANAGER_DATA_DIR": data.name}):
            import app as app_module
        import routes_maintenance
        for p in (mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}),
                  mock.patch.object(routes_maintenance, "transactions", self.store)):
            p.start()
            self.addCleanup(p.stop)
        client = app_module.app.test_client()
        self.assertEqual(client.get("/api/transactions?limit=30").status_code, 200)  # builds the index
        self.reads.clear()
        started = time.perf_counter()
        body = client.get("/api/transactions?limit=30").get_json()
        warm = time.perf_counter() - started
        self.assertEqual((len(body["transactions"]), body["total"]), (30, self.COUNT))
        self.assertTrue(all("allowed" in row["rollback"] for row in body["transactions"]))
        self.assertLessEqual(len(self.reads), 30)
        self.assertLess(warm, 2.0)
        body = client.get("/api/transactions?status=Running&limit=30").get_json()
        self.assertEqual(body["total"], 11)

    def test_newest_created_first_regardless_of_write_time(self):
        rows, _total = self.store.list(limit=3)
        created = [r["created_at"] for r in rows]
        self.assertEqual(created, sorted(created, reverse=True))
        self.assertEqual(rows[0]["summary"], f"import {self.COUNT - 1}")
        rows, total = self.store.list(status="Running", limit=500)
        self.assertEqual(total, 11)
        self.assertEqual([r["created_at"] for r in rows], sorted((r["created_at"] for r in rows), reverse=True))

    def test_list_does_not_wait_for_the_store_lock(self):
        """A writer holding the store lock (every update does) no longer
        stalls the list, and the list no longer stalls writers."""
        held, done = threading.Event(), threading.Event()

        def hold():
            with self.store._lock:
                held.set()
                done.wait(120)
        t = threading.Thread(target=hold, daemon=True)
        t.start()
        try:
            self.assertTrue(held.wait(5))
            rows, _ = self.store.list(limit=5)
            self.assertEqual(len(rows), 5)
            self.assertTrue(t.is_alive(), "list() waited for the writer to release the store lock")
        finally:
            done.set()
            t.join(5)


class ListIndexFreshnessTests(unittest.TestCase):
    def setUp(self):
        getattr(te, "_INDEX_CACHE", {}).clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TransactionStore(tmp.name)

    def test_status_change_and_removal_are_seen(self):
        a = self.store.create(operation_type="Import", status="Preview")
        b = self.store.create(operation_type="Import", status="Preview")
        self.assertEqual(self.store.list(status="Preview")[1], 2)
        self.store.update(a["id"], status="Running")  # same length as "Preview"
        self.assertEqual([r["id"] for r in self.store.list(status="Running")[0]], [a["id"]])
        os.remove(self.store._path(b["id"]))
        self.assertEqual(self.store.list()[1], 1)

    # Security review of #893, F4: the persisted index is untrusted input.
    def _poison(self, entries_for):
        a = self.store.create(operation_type="Import", status="Preview")
        name = f"{a['id']}.json"
        st = os.stat(self.store._path(a["id"]))
        entries = entries_for(name, [st.st_mtime_ns, st.st_size, st.st_ino], a["id"])
        te._INDEX_CACHE.clear()
        return a, json.dumps({"v": 1, "entries": entries})

    def _assert_self_heals(self, a):
        te._INDEX_CACHE.clear()
        rows, total = self.store.list(status="Preview")
        self.assertEqual(([r["id"] for r in rows], total), ([a["id"]], 1))
        self.assertEqual(self.store.list(status="Bogus")[1], 0)

    def test_f4_malformed_index_self_heals(self):
        cases = {
            "entries-not-a-dict": lambda name, sig, tid: [1, 2],
            "entry-missing-status": lambda name, sig, tid: {name: {
                "sig": sig, "id": tid, "created_at": 1.0, "operation_type": "Import", "originating_job": ""}},
            "entry-lies-about-status": lambda name, sig, tid: {name: {
                "sig": sig, "id": "txn_1_aaaaaaaa", "created_at": 1.0, "status": "Bogus",
                "operation_type": "Import", "originating_job": ""}},
        }
        for label, entries_for in cases.items():
            with self.subTest(label):
                for f in Path(self.store.root).glob("txn_*.json"):
                    f.unlink()
                a, text = self._poison(entries_for)
                (Path(self.store.root) / ".list-index.v1").write_text(text, encoding="utf-8")
                self._assert_self_heals(a)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFOs are POSIX-only")
    def test_n2_a_fifo_at_the_index_name_does_not_block(self):
        path = Path(self.store.root) / ".list-index.v1"
        os.mkfifo(path)
        result = {}
        reader = threading.Thread(target=lambda: result.update(v=te._load_list_index(path)), daemon=True)
        reader.start()
        reader.join(5)
        if reader.is_alive():  # free the blocked open() so the thread ends, then fail
            try:
                os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            reader.join(5)
            self.fail("opening a FIFO at the index name blocked")
        self.assertEqual(result["v"], {})

    def test_f4_symlinked_index_is_ignored(self):
        a, text = self._poison(lambda name, sig, tid: {name: {
            "sig": sig, "id": tid, "created_at": 1.0, "status": "Bogus",
            "operation_type": "Import", "originating_job": ""}})
        elsewhere = Path(self.store.root).parent / "planted-index"
        elsewhere.write_text(text, encoding="utf-8")
        self.addCleanup(lambda: elsewhere.exists() and elsewhere.unlink())
        index = Path(self.store.root) / ".list-index.v1"
        if index.exists():
            index.unlink()
        try:
            os.symlink(elsewhere, index)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")
        self._assert_self_heals(a)

    def test_query_still_searches_changes(self):
        self.store.create(operation_type="Import", changes=[{"path": "/music/Needle/01.flac"}])
        self.store.create(operation_type="Import")
        rows, total = self.store.list(query="needle")
        self.assertEqual(total, 1)


# ---------------------------------------------------------------------------
# Q1b-D12: a real rollback leaves no residue and names the quarantine
# ---------------------------------------------------------------------------

class _NotFoundBridge(_Bridge):
    """Like the real adapter, a 404 is BeetsAdapterNotFoundError (get_album -> None)."""

    def _request(self, *args, **kwargs):
        try:
            return super()._request(*args, **kwargs)
        except BeetsAdapterError as exc:
            if str(exc).startswith("404"):
                raise BeetsAdapterNotFoundError(str(exc)) from exc
            raise


class _RealErrorsBridge(_Bridge):
    """Errors raised exactly as the production adapter raises them (status
    code and the plugin's error_code), through BeetsAdapter._raise_upstream."""

    def _request(self, method, path, params=None, json_data=None, headers=None, timeout=None):
        try:
            return super()._request(method, path, params=params, json_data=json_data,
                                    headers=headers, timeout=timeout)
        except BeetsAdapterError as exc:
            status = int(str(exc).split(" ", 1)[0])
            body = json.dumps({"error_code": exc.error_code}).encode()
            self._raise_upstream(status, path, body)


@needs_pinned_fs
class ImportRollbackResidueTests(RealRestoreBase):
    def _album_with_art(self, folder="Artist/Album", count=2):
        album, paths = self._add_wav_album(count=count, folder=folder)
        art = os.path.join(self.music, folder, "cover.jpg")
        Path(art).write_bytes(_image())
        album.artpath = art
        album.store()
        self.lib._connection().commit()
        return album, paths, art

    def test_rollback_quarantines_art_prunes_empty_folders_and_reports_them(self):
        album, paths, art = self._album_with_art()
        art_sha = _sha(art)
        other, other_paths = self._add_wav_album(count=1, folder="Artist/Other")  # existed before: untouched
        item_ids = sorted(i.id for i in album.items())
        body = self._post("/webmanager/import/rollback",
                          {"album_id": album.id, "item_ids": item_ids, "move_files": True}).get_json()
        album_dir = os.path.join(self.music, "Artist", "Album")
        self.assertFalse(os.path.exists(album_dir))
        self.assertTrue(os.path.isdir(os.path.join(self.music, "Artist")))  # still holds "Other"
        self.assertTrue(os.path.isfile(other_paths[0]))
        self.assertEqual(body["pruned_dirs"], [album_dir])
        self.assertEqual(body["quarantine_dir"], os.path.join(self.quarantine, body["quarantine_id"]))
        self.assertTrue(body["art"]["quarantine_path"].startswith(body["quarantine_dir"]))
        self.assertEqual(_sha(body["art"]["quarantine_path"]), art_sha)

        undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]})
        self.assertEqual(undo.status_code, 200, undo.get_json())
        self.assertEqual(_sha(art), art_sha)
        self.assertEqual(os.path.normcase(os.path.normpath(os.fsdecode(self.lib.get_album(album.id).artpath))),
                         os.path.normcase(os.path.normpath(art)))
        for path in paths:
            self.assertTrue(os.path.isfile(path))

    def test_a_folder_that_still_holds_a_file_is_never_removed(self):
        album, _paths, _art = self._album_with_art(folder="Keep/Album", count=1)
        stranger = os.path.join(self.music, "Keep", "Album", "notes.txt")
        Path(stranger).write_text("the operator's own file")
        body = self._post("/webmanager/import/rollback",
                          {"album_id": album.id, "item_ids": [i.id for i in album.items()],
                           "move_files": True}).get_json()
        self.assertEqual(body["pruned_dirs"], [])
        self.assertEqual(Path(stranger).read_text(), "the operator's own file")

    def test_art_shared_with_another_album_stays(self):
        album, _paths, art = self._album_with_art(folder="Shared/Album", count=1)
        other, _ = self._add_wav_album(count=1, folder="Shared/Other")
        other.artpath = art
        other.store()
        self.lib._connection().commit()
        body = self._post("/webmanager/import/rollback",
                          {"album_id": album.id, "item_ids": [i.id for i in album.items()],
                           "move_files": True}).get_json()
        self.assertIsNone(body["art"])
        self.assertTrue(os.path.isfile(art))

    def test_in_place_rollback_moves_and_prunes_nothing(self):
        album, paths, art = self._album_with_art(folder="InPlace/Album", count=1)
        body = self._post("/webmanager/import/rollback",
                          {"album_id": album.id, "item_ids": [i.id for i in album.items()],
                           "move_files": False}).get_json()
        self.assertEqual((body["pruned_dirs"], body["art"], body["quarantine_dir"]), ([], None, ""))
        self.assertTrue(os.path.isfile(art) and os.path.isfile(paths[0]))

    def test_backend_rollback_and_preview_name_the_quarantine(self):
        album, paths, art = self._album_with_art(folder="B/Album")
        self.adapter = _NotFoundBridge(self.client)
        item_ids = sorted(i.id for i in album.items())
        tx = self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "mb_albumid": REL,
            "engine_result": {"album_id": album.id, "item_ids": item_ids, "move_files": True}})
        preview = cw.preview_import_rollback(tx["id"], adapter=self.adapter, store=self.store)
        self.assertEqual((preview["items"], preview["membership_matches"]), (2, True))
        self.assertEqual(sorted(os.path.normcase(p) for p in preview["files"]),
                         sorted(os.path.normcase(p) for p in paths))
        self.assertEqual(os.path.normcase(preview["art"]), os.path.normcase(art))
        self.assertEqual(preview["quarantine_root"], os.path.abspath(self.quarantine))
        self.assertTrue(os.path.isdir(os.path.dirname(art)))  # the preview changed nothing

        res = cw.rollback_import_folder(tx["id"], adapter=self.adapter, store=self.store)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["quarantine_dir"].startswith(os.path.abspath(self.quarantine)))
        self.assertEqual((res["files_quarantined"], res["art_quarantined"]), (2, True))
        stored = self.store.get(tx["id"])["metadata"]
        # Recorded with the rollback: its follow-up is still to run (N11).
        self.assertEqual(stored["rollback_followup"], {"pending": True})
        key = cw._recent_import_key(stored, stored["rollback_result"]["removed"])
        self.assertEqual(key["mb_albumid"], REL)
        self.assertEqual(os.path.normcase(key["aldir"]), os.path.normcase(os.path.dirname(art)))
        logs = "\n".join(self.store.get(tx["id"])["logs"])
        self.assertIn(res["quarantine_dir"], logs)
        replay = cw.rollback_import_folder(tx["id"], adapter=self.adapter, store=self.store)
        self.assertEqual(replay["status"], "Rolled Back")

    # --- security review of #893 (F1-F3, F5) ---------------------------------

    def _album_under(self, base, folder, count=1):
        music, self.music = self.music, base
        try:
            return self._add_wav_album(count=count, folder=folder)
        finally:
            self.music = music

    def _rollback(self, album):
        res = self._post("/webmanager/import/rollback",
                         {"album_id": album.id, "item_ids": sorted(i.id for i in album.items()),
                          "move_files": True})
        self.assertEqual(res.status_code, 200, res.get_json())
        return res.get_json()

    def _link(self, link, target):
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")

    def test_f1_prune_never_removes_an_allowed_or_import_root(self):
        downloads = os.path.join(self.td, "downloads")
        for name, allowed, imports in (("import-root", [self.td], [downloads]),
                                       ("nested-allowed-root", [self.td, downloads], None)):
            with self.subTest(name):
                ops_mod.set_allowed_roots(allowed)
                ops_mod.set_import_roots(imports)
                album, paths = self._album_under(downloads, f"Al-{name}")
                body = self._rollback(album)
                self.assertEqual(body["pruned_dirs"], [os.path.dirname(paths[0])])
                self.assertTrue(os.path.isdir(downloads), "an empty import/allowed root was removed")

    def test_n1_a_dry_run_flag_that_is_not_a_bool_is_refused_and_changes_nothing(self):
        album, paths, art = self._album_with_art(folder="DryRun/Album", count=1)
        for value in ("true", 1, "yes", None, []):
            with self.subTest(value=value):
                res = self._post("/webmanager/import/rollback",
                                 {"album_id": album.id, "item_ids": [i.id for i in album.items()],
                                  "move_files": True, "dry_run": value})
                self.assertEqual((res.status_code, res.get_json().get("error_code")), (400, "INVALID_DRY_RUN"))
                self.assertTrue(os.path.isfile(paths[0]) and os.path.isfile(art))
                self.assertIsNotNone(self.lib.get_album(album.id))
        self.assertFalse(os.path.isdir(self.quarantine) and os.listdir(self.quarantine))

    def test_f2_undo_restores_a_cover_moved_just_before_a_crash(self):
        album, _paths, art = self._album_with_art(folder="Crash/Album", count=1)
        art_sha = _sha(art)
        body = self._rollback(album)
        manifest = self._read_manifest(body["quarantine_id"])
        manifest["status"] = "applying"
        manifest["art"]["file_moved"] = False  # the crash hit before this was persisted
        self._manifest(body["quarantine_id"]).write_text(json.dumps(manifest), encoding="utf-8")
        undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]})
        self.assertEqual(undo.status_code, 200, undo.get_json())
        self.assertTrue(os.path.isfile(art), "the quarantined cover was not put back")
        self.assertEqual(_sha(art), art_sha)

    def test_n3_undo_keeps_an_intact_original_beside_a_partial_quarantine_copy(self):
        album, paths, art = self._album_with_art(folder="Partial/Album", count=2)
        shas = {p: _sha(p) for p in paths + [art]}
        body = self._rollback(album)
        manifest = self._read_manifest(body["quarantine_id"])
        manifest["status"] = "applying"
        partials = []
        # A crash mid-copy: the original is still whole, the quarantine copy is
        # truncated and the record never said file_moved.
        for record in [manifest["items"][0], manifest["art"]]:
            original, qpath = record["original_path"], record["quarantine_path"]
            data = Path(qpath).read_bytes()
            os.makedirs(os.path.dirname(original), exist_ok=True)
            Path(original).write_bytes(data)
            Path(qpath).write_bytes(data[: len(data) // 2])
            record["file_moved"] = False
            partials.append(qpath)
        self._manifest(body["quarantine_id"]).write_text(json.dumps(manifest), encoding="utf-8")
        undo = self._post("/webmanager/import/rollback/undo", {"quarantine_id": body["quarantine_id"]})
        self.assertEqual(undo.status_code, 200, undo.get_json())
        for path, sha in shas.items():
            self.assertEqual(_sha(path), sha)
        for qpath in partials:
            self.assertTrue(os.path.isfile(qpath), "the partial quarantine copy should be left in place")

    def test_qa_n2_a_cover_shared_while_the_rollback_waits_for_the_lock_stays(self):
        album, paths, art = self._album_with_art(folder="Race/Album", count=1)
        other, _ = self._add_wav_album(count=1, folder="Race/Other")
        real_lock, lib = ops_mod.mutation_lock, self.lib

        class _ShareThenLock:
            """Another writer points a second album at the cover just before
            the rollback gets the lock."""
            def __enter__(self_inner):
                other.artpath = art
                other.store()
                lib._connection().commit()
                return real_lock.__enter__()

            def __exit__(self_inner, *exc):
                return real_lock.__exit__(*exc)

        with mock.patch.object(ops_mod, "mutation_lock", _ShareThenLock()):
            res = self._post("/webmanager/import/rollback",
                             {"album_id": album.id, "item_ids": [i.id for i in album.items()],
                              "move_files": True})
        self.assertEqual((res.status_code, res.get_json().get("error_code")), (409, "ART_CHANGED"))
        self.assertTrue(os.path.isfile(art) and os.path.isfile(paths[0]))
        self.assertIsNotNone(self.lib.get_album(album.id))

    def test_qa_n1_a_refused_rollback_is_reported_and_is_not_recovery_required(self):
        album, paths, _art = self._album_with_art(folder="Gone/Album", count=2)
        self.adapter = _RealErrorsBridge(self.client)
        item_ids = sorted(i.id for i in album.items())
        tx = self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "mb_albumid": REL,
            "engine_result": {"album_id": album.id, "item_ids": item_ids, "move_files": True}})
        os.remove(paths[0])  # one imported file disappeared
        preview = cw.preview_import_rollback(tx["id"], adapter=self.adapter, store=self.store)
        self.assertFalse(preview["plan_exact"])
        self.assertEqual(preview["refusal_code"], "ITEM_PATH_INVALID")
        self.assertIn("missing", preview["refusal_message"])
        res = cw.rollback_import_folder(tx["id"], adapter=self.adapter, store=self.store)
        self.assertFalse(res["ok"])
        self.assertEqual((res["code"], res["refusal_code"], res["mutated"]),
                         ("rollback_refused", "ITEM_PATH_INVALID", False))
        self.assertEqual(self.store.get(tx["id"])["status"], "Completed")
        self.assertTrue(os.path.isfile(paths[1]))
        self.assertIsNotNone(self.lib.get_album(album.id))

    def test_b1_a_refused_rollback_can_be_retried_with_the_same_key(self):
        album, paths, _art = self._album_with_art(folder="Retry/Album", count=2)
        self.adapter = _RealErrorsBridge(self.client)
        item_ids = sorted(i.id for i in album.items())
        tx = self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "mb_albumid": REL,
            "engine_result": {"album_id": album.id, "item_ids": item_ids, "move_files": True}})
        saved = Path(paths[0]).read_bytes()
        os.remove(paths[0])
        res = cw.rollback_import_folder(tx["id"], adapter=self.adapter, store=self.store)
        self.assertEqual(res.get("refusal_code"), "ITEM_PATH_INVALID", res)
        Path(paths[0]).write_bytes(saved)  # the operator put the file back
        again = cw.rollback_import_folder(tx["id"], adapter=self.adapter, store=self.store)
        self.assertTrue(again["ok"], again)
        self.assertEqual(self.store.get(tx["id"])["status"], "Rolled Back")
        self.assertIsNone(self.lib.get_album(album.id))

    def test_f3_a_symlinked_cover_is_not_quarantined(self):
        album, _paths = self._add_wav_album(count=1, folder="Link/Album")
        target = os.path.join(self.music, "elsewhere.jpg")
        Path(target).write_bytes(_image())
        link = os.path.join(self.music, "Link", "Album", "cover.jpg")
        self._link(link, target)
        album.artpath = link
        album.store()
        self.lib._connection().commit()
        body = self._rollback(album)
        self.assertIsNone(body["art"])
        self.assertTrue(os.path.islink(link) and os.path.isfile(target))

    def test_f3_a_cover_another_album_reaches_through_an_alias_stays(self):
        album, _paths, art = self._album_with_art(folder="Alias/Album", count=1)
        other, _ = self._add_wav_album(count=1, folder="Alias/Other")
        alias = os.path.join(self.music, "Alias", "Other", "cover.jpg")
        self._link(alias, art)
        other.artpath = alias
        other.store()
        self.lib._connection().commit()
        body = self._rollback(album)
        self.assertIsNone(body["art"])
        self.assertTrue(os.path.isfile(art))

    def test_f5_preview_lists_exactly_what_the_rollback_prunes_and_quarantines(self):
        self.adapter = _NotFoundBridge(self.client)
        cases = []
        album, paths, art = self._album_with_art(folder="Deep/Artist/Album")
        cases.append((album, True))
        shared, _p, shared_art = self._album_with_art(folder="Shared2/Album", count=1)
        other, _ = self._add_wav_album(count=1, folder="Shared2/Other")
        other.artpath = shared_art
        other.store()
        self.lib._connection().commit()
        cases.append((shared, False))
        for album, art_moves in cases:
            item_ids = sorted(i.id for i in album.items())
            tx = self.store.create(operation_type="Import", status="Completed", metadata={
                "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "mb_albumid": REL,
                "engine_result": {"album_id": album.id, "item_ids": item_ids, "move_files": True}})
            preview = cw.preview_import_rollback(tx["id"], adapter=self.adapter, store=self.store)
            folder = os.path.dirname(os.fsdecode(album.items()[0].path))
            self.assertTrue(os.path.isdir(folder))  # the preview changed nothing
            body = self._rollback(album)
            self.assertEqual(sorted(preview["folders_removed_if_empty"]), sorted(body["pruned_dirs"]))
            self.assertEqual(bool(preview["art"]), art_moves)
            self.assertEqual(bool(body["art"]), art_moves)
            if art_moves:  # the ancestors left empty are listed, not just the album folder
                self.assertIn(os.path.join(self.music, "Deep"), preview["folders_removed_if_empty"])
        self.assertFalse(os.path.exists(os.path.join(self.music, "Deep")))


# ---------------------------------------------------------------------------
# Q1b-D13 and the preview route
# ---------------------------------------------------------------------------

class RecentImportRollbackTests(unittest.TestCase):
    def setUp(self):
        import backend.ai_service as ai
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "recent_imports.json"
        patcher = mock.patch.object(ai, "_RECENT_IMPORTS_FILE", self.file)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ai = ai

    def _entries(self):
        return json.loads(self.file.read_text())

    def test_only_the_newest_matching_row_goes(self):
        self.file.write_text(json.dumps([
            {"album": "B", "mb_albumid": REL, "aldir": "/music/A/B"},
            {"album": "B", "mb_albumid": REL, "aldir": "/music/A/B"},
            {"album": "C", "mb_albumid": REL, "aldir": "/music/A/C"}]))
        self.assertTrue(self.ai._forget_recent_import("", REL, "/music/A/B"))
        self.assertEqual(len(self._entries()), 2)
        self.assertFalse(self.ai._forget_recent_import("", REL, "/music/A/X"))
        self.assertFalse(self.ai._forget_recent_import("", "", "/music/A/B"))

    def test_qa_n4_the_rolled_back_transactions_own_row_goes_not_the_newest(self):
        self.ai._record_recent_import("A", "B", 2020, 2, REL, "/music/A/B", transaction_id="txn_1_aaaaaaaaaaaa")
        self.ai._record_recent_import("A", "B", 2020, 2, REL, "/music/A/B", transaction_id="txn_2_bbbbbbbbbbbb")
        self.assertTrue(self.ai._forget_recent_import("txn_1_aaaaaaaaaaaa", REL, "/music/A/B"))
        self.assertEqual([e["transaction_id"] for e in self._entries()], ["txn_2_bbbbbbbbbbbb"])
        # The legacy key never removes a row that belongs to another transaction.
        self.assertFalse(self.ai._forget_recent_import("txn_3_cccccccccccc", REL, "/music/A/B"))
        self.assertEqual(len(self._entries()), 1)

    def _store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return TransactionStore(tmp.name)

    def _rolled_back(self, store, followup=None, keyed=True):
        """A transaction whose rollback is recorded; ``followup`` is the mark
        the rollback wrote with it (None: a rollback from before #893)."""
        meta = {"mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "mb_albumid": REL,
                "engine_result": {"album_id": 9, "item_ids": [31], "move_files": True},
                "rollback_result": {"removed": [{"item_id": 31, "original_path": "/music/A/B/01.flac"}]}}
        if keyed:
            meta["history_keyed"] = True
        if followup is not None:
            meta["rollback_followup"] = followup
        return store.create(operation_type="Import", status="Rolled Back", metadata=meta)["id"]

    def _route(self, store, tid):
        import routes_maintenance as rm
        real = cw.rollback_import_folder
        with mock.patch.object(rm, "transactions", store), \
                mock.patch.object(cw, "rollback_import_folder", side_effect=lambda op: real(op, store=store)):
            return rm._rollback_import_and_history(tid)

    def test_qa_n4_a_crash_before_the_history_cleanup_heals_on_replay(self):
        store = self._store()
        # The rollback was recorded with its follow-up pending, then the
        # process died before the History row was cleaned.
        tid = self._rolled_back(store, followup={"pending": True})
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id=tid)
        first = self._route(store, tid)
        # A repeated rollback is refused and changes nothing in the library,
        # but the interrupted follow-up finishes.
        self.assertEqual(first["code"], "rollback_not_eligible")
        self.assertEqual(self._entries(), [])
        followup = store.get(tid)["metadata"]["rollback_followup"]
        self.assertTrue(followup["done"])
        self.assertEqual(followup["history"], "done")
        again = self._route(store, tid)
        self.assertEqual(again["code"], "rollback_not_eligible")
        self.assertIs(again["returned_to_review"], False)
        self.assertNotIn("review_requeue", again)

    def test_n11_a_rollback_from_before_the_mark_is_not_an_interrupted_followup(self):
        # RR06 was rolled back by the old code (its own row already gone);
        # RR07 re-imported the same release into the same folder.
        store = self._store()
        tid = self._rolled_back(store, followup=None, keyed=False)
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B")
        res = self._route(store, tid)
        self.assertEqual(res["code"], "rollback_not_eligible")
        self.assertEqual(len(self._entries()), 1, "a later import's row was removed")
        self.assertNotIn("rollback_followup", store.get(tid)["metadata"])

    def test_n11_a_keyed_transaction_never_uses_the_legacy_key(self):
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True})
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B")  # someone else's legacy row
        self._route(store, tid)
        self.assertEqual(len(self._entries()), 1)
        followup = store.get(tid)["metadata"]["rollback_followup"]
        self.assertEqual((followup["history"], followup["done"]), ("not_applicable", True))

    def test_n11_a_legacy_transaction_falls_back_to_release_and_folder(self):
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True}, keyed=False)
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B")
        self._route(store, tid)
        self.assertEqual(self._entries(), [])

    def test_r3_a_followup_another_request_holds_is_not_run_twice(self):
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True, "claim": "other", "claimed_at": time.time()})
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id=tid)
        self._route(store, tid)
        self.assertEqual(len(self._entries()), 1)
        self.assertEqual(store.get(tid)["metadata"]["rollback_followup"]["claim"], "other")

    def test_r3_a_stale_claim_from_a_crash_is_taken_over(self):
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True, "claim": "dead", "claimed_at": time.time() - 3600})
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id=tid)
        self._route(store, tid)
        self.assertEqual(self._entries(), [])

    def test_r3_concurrent_requests_run_the_followup_once(self):
        import routes_maintenance as rm
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True})
        calls, gate = [], threading.Barrier(2)
        real_forget = rm._recent_import_target

        def slow_forget(*args):
            calls.append(args)
            time.sleep(0.2)
            return real_forget(*args)

        def worker():
            gate.wait()
            rm._rollback_import_and_history(tid)

        real = cw.rollback_import_folder
        with mock.patch.object(rm, "_recent_import_target", side_effect=slow_forget), \
                mock.patch.object(rm, "transactions", store), \
                mock.patch.object(cw, "rollback_import_folder", side_effect=lambda op: real(op, store=store)):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(10)
        self.assertEqual(len(calls), 1)

    def test_r4_a_transient_history_failure_stays_retryable(self):
        import routes_maintenance as rm
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True})
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id=tid)
        with mock.patch.object(rm, "_forget_recent_import_target", side_effect=OSError("disk busy")):
            self._route(store, tid)
        followup = store.get(tid)["metadata"]["rollback_followup"]
        self.assertEqual((followup["history"], followup.get("done"), followup["pending"]), ("failed", False, True))
        self.assertEqual(len(self._entries()), 1)
        self._route(store, tid)
        followup = store.get(tid)["metadata"]["rollback_followup"]
        self.assertEqual((followup["history"], followup["done"]), ("done", True))
        self.assertEqual(self._entries(), [])

    # --- #893 external review F5/F6, QA F7, security I1 ---------------------

    def _legacy_rows(self, n=2):
        for k in range(n):
            self.ai._record_recent_import("A", f"B{k}", 2020, 1, REL, "/music/A/B")

    def test_f6_a_torn_history_file_stays_intact_and_the_step_stays_pending(self):
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True})
        self.file.write_text('[{"album": "B", "transaction_id": ')  # a torn write
        before = self.file.read_bytes()
        self._route(store, tid)
        self.assertEqual(self.file.read_bytes(), before)
        followup = store.get(tid)["metadata"]["rollback_followup"]
        self.assertEqual((followup["history"], followup["pending"], followup.get("done")), ("failed", True, False))

    def test_f6_a_write_that_fails_half_way_keeps_the_original_history(self):
        import builtins
        import io
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True})
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id=tid)
        before = self.file.read_bytes()
        real_open = builtins.open

        class _Torn:
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.fh.close()
                return False

            def write(self, text):
                self.fh.write(text[: len(text) // 2])
                self.fh.flush()
                raise OSError("disk full")

            def __getattr__(self, name):
                return getattr(self.fh, name)

        def torn_open(file, mode="r", *args, **kwargs):
            fh = real_open(file, mode, *args, **kwargs)
            return _Torn(fh) if ("w" in mode or "x" in mode) and "recent_imports" in str(file) else fh

        with mock.patch.object(builtins, "open", torn_open), mock.patch.object(io, "open", torn_open):
            self._route(store, tid)
        self.assertEqual(self.file.read_bytes(), before)
        followup = store.get(tid)["metadata"]["rollback_followup"]
        self.assertEqual((followup["history"], followup["pending"]), ("failed", True))
        self._route(store, tid)
        self.assertEqual(self._entries(), [])

    def test_f5_a_crash_after_the_delete_never_removes_a_second_legacy_row(self):
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True}, keyed=False)
        self._legacy_rows(2)
        real_update = store.update

        def crash_on_history_record(op, **updates):
            followup = (updates.get("metadata") or {}).get("rollback_followup") or {}
            if followup.get("history") in ("done", "not_applicable"):
                raise RuntimeError("crash before the result was recorded")
            return real_update(op, **updates)

        with mock.patch.object(store, "update", side_effect=crash_on_history_record):
            with self.assertRaises(RuntimeError):
                self._route(store, tid)
        self.assertEqual(len(self._entries()), 1)
        store.mutate(tid, lambda tx: {"metadata": {"rollback_followup": {
            **tx["metadata"]["rollback_followup"], "claimed_at": 0}}})  # the lease ran out
        self._route(store, tid)
        self.assertEqual(len(self._entries()), 1, "the retry removed a second row")
        self.assertTrue(store.get(tid)["metadata"]["rollback_followup"]["done"])

    def test_f5_qa_f7_a_worker_that_outlives_its_lease_writes_nothing(self):
        import routes_maintenance as rm
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True}, keyed=False)
        self._legacy_rows(2)
        paused, resume, requeues = threading.Event(), threading.Event(), []
        real_step = rm._followup_step

        def pause_first(*args, **kwargs):
            if threading.current_thread().name == "stale" and not paused.is_set():
                paused.set()
                resume.wait(10)
            return real_step(*args, **kwargs)

        def requeue(op, meta):
            requeues.append(threading.current_thread().name)
            return rm._review_requeue_result("not_requeued", "already_in_review", "")

        real = cw.rollback_import_folder
        with mock.patch.object(rm, "_followup_step", side_effect=pause_first), \
                mock.patch.object(rm, "_requeue_rolled_back_import", side_effect=requeue), \
                mock.patch.object(rm, "transactions", store), \
                mock.patch.object(cw, "rollback_import_folder", side_effect=lambda op: real(op, store=store)):
            stale = threading.Thread(target=rm._rollback_import_and_history, args=(tid,), name="stale")
            stale.start()
            self.assertTrue(paused.wait(10))
            store.mutate(tid, lambda tx: {"metadata": {"rollback_followup": {
                **tx["metadata"]["rollback_followup"], "claimed_at": 0}}})  # its lease ran out
            rm._rollback_import_and_history(tid)  # takes the follow-up over and finishes it
            resume.set()
            stale.join(10)
        self.assertEqual(len(self._entries()), 1)
        self.assertEqual(requeues, ["MainThread"])
        self.assertTrue(store.get(tid)["metadata"]["rollback_followup"]["done"])

    def test_i1_a_corrupt_claim_time_counts_as_expired(self):
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": True, "claim": "x", "claimed_at": "garbage"})
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id=tid)
        self._route(store, tid)
        self.assertEqual(self._entries(), [])

    # --- #893 external review F7: the import's own bookkeeping vs a rollback -

    def test_f7_bookkeeping_after_a_rollback_won_the_race_writes_nothing(self):
        store = self._store()
        tid = self._rolled_back(store, followup={"pending": False, "done": True})
        ran = cw.while_import_stands(
            tid, lambda: self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id=tid),
            store=store)
        self.assertFalse(ran)
        self.assertFalse(self.file.exists() and self._entries(), "a stale History row was added")

    def test_f7_a_rollback_waits_for_bookkeeping_already_running(self):
        store = self._store()
        tid = store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "history_keyed": True})["id"]
        inside, order = threading.Event(), []

        def bookkeeping():
            inside.set()
            time.sleep(0.3)  # the import pauses right after Completed
            self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id=tid)
            order.append("bookkeeping")

        worker = threading.Thread(target=cw.while_import_stands, args=(tid, bookkeeping), kwargs={"store": store})
        worker.start()
        self.assertTrue(inside.wait(5))
        claimed = store.transition(tid, "Completed", "Running")  # what a rollback's claim does
        order.append("rollback claimed")
        worker.join(5)
        self.assertIsNotNone(claimed)
        self.assertEqual(order, ["bookkeeping", "rollback claimed"])
        self.assertEqual(len(self._entries()), 1)  # the rollback's follow-up now removes it

    def test_f7_every_confirmed_import_caller_fences_its_bookkeeping(self):
        import inspect
        import backend.ai_service as ai
        import backend.import_service as imp
        # A History row that carries the transaction id fences itself, after
        # its Beets reads (N3); each confirmed-import caller fences its Review
        # cleanup.
        self.assertIn("composite_workflows.while_import_stands(transaction_id, write)",
                      inspect.getsource(ai._record_recent_import_for_album))
        self.assertGreaterEqual(inspect.getsource(imp).count("composite_workflows.while_import_stands("), 2)
        # The post-apply half of _ai_import_folder lives in its own function (#894 review).
        self.assertGreaterEqual((inspect.getsource(ai._ai_import_folder)
                                 + inspect.getsource(ai._ai_import_folder_after_apply)).count(
            "composite_workflows.while_import_stands("), 1)

    # --- #893 round 2: N7, N6, N5, N3 -------------------------------------

    def test_n7_a_corrupt_history_is_set_aside_and_recording_goes_on(self):
        self.file.write_text('[{"album": "torn"')
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id="txn_1_aaaaaaaaaaaa")
        self.assertEqual([e["album"] for e in self._entries()], ["B"])
        aside = list(self.file.parent.glob("recent_imports.json.corrupt-*"))
        self.assertEqual(len(aside), 1)
        self.assertEqual(aside[0].read_text(), '[{"album": "torn"')
        # A rollback's fenced step still refuses a torn read, and retries.
        self.file.write_text('[{"album": "torn"')
        with self.assertRaises(self.ai.RecentImportsUnreadable):
            self.ai._recent_import_target("txn_1_aaaaaaaaaaaa")
        self.assertEqual(self.file.read_text(), '[{"album": "torn"')

    def test_n_d_a_second_corrupt_history_never_replaces_the_first(self):
        with mock.patch.object(self.ai.time, "time", return_value=1_800_000_000):
            for torn in ('[{"album": "first"', '[{"album": "second"'):
                self.file.write_text(torn)
                self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B")
        kept = sorted(p.read_text() for p in self.file.parent.glob("recent_imports.json.corrupt-*"))
        self.assertEqual(kept, ['[{"album": "first"', '[{"album": "second"'])

    def test_r3_10_a_corrupt_history_is_set_aside_without_hard_links(self):
        self.file.write_text('[{"album": "torn"')
        with mock.patch.object(self.ai.os, "link", side_effect=OSError(1, "Operation not permitted")):
            self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B")
        self.assertEqual([e["album"] for e in self._entries()], ["B"])
        aside = list(self.file.parent.glob("recent_imports.json.corrupt-*"))
        self.assertEqual([p.read_text() for p in aside], ['[{"album": "torn"'])

    def test_n6_the_pinned_row_must_match_in_full(self):
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id="txn_1_aaaaaaaaaaaa")
        target = self.ai._recent_import_target("txn_1_aaaaaaaaaaaa")
        self.assertEqual(target["row"], self._entries()[0])
        forged = dict(target, row=dict(target["row"], transaction_id="txn_2_bbbbbbbbbbbb"))
        self.ai._forget_recent_import_target(forged)
        self.assertEqual(len(self._entries()), 1)
        self.ai._forget_recent_import_target(target)
        self.assertEqual(self._entries(), [])

    def test_n5_clearing_history_waits_for_a_recorder(self):
        import routes_import as ri
        from app import app
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B")
        self.assertIs(ri._recent_imports_lock, self.ai._recent_imports_lock)
        patcher = mock.patch.object(ri, "_RECENT_IMPORTS_FILE", self.file)
        patcher.start()
        self.addCleanup(patcher.stop)
        done = threading.Event()

        def clear():
            with app.app_context():
                ri.clear_recent_imports()
            done.set()

        with self.ai._recent_imports_lock:
            worker = threading.Thread(target=clear)
            worker.start()
            self.assertFalse(done.wait(0.3), "the clear did not wait for the History lock")
        worker.join(5)
        self.assertTrue(done.is_set())
        self.assertEqual(self._entries(), [])

    def test_n3_history_reads_beets_before_it_takes_the_store_lock(self):
        store = self._store()
        tid = store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "history_keyed": True})["id"]
        held = []

        def read(*_a, **_k):
            held.append(store._lock._is_owned())
            return {"albumartist": "A", "album": "B", "year": 2020, "mb_albumid": REL}

        real_write, wrote = self.ai._record_recent_import, []

        def write(*args, **kwargs):
            wrote.append(store._lock._is_owned())  # the write itself is fenced (F7)
            return real_write(*args, **kwargs)

        with mock.patch.object(cw, "get_album", side_effect=read), \
                mock.patch.object(cw, "find_all_items_by_album_id", return_value=[{"path": "/music/A/B/01.flac"}]), \
                mock.patch.object(cw, "get_default_store", return_value=store), \
                mock.patch.object(self.ai, "_record_recent_import", side_effect=write):
            self.ai._record_recent_import_for_album(7, [], mb_albumid=REL, transaction_id=tid)
        self.assertEqual((held, wrote), ([False], [True]))
        self.assertEqual(self._entries()[0]["transaction_id"], tid)

    def test_route_rollback_runs_the_followup_once(self):
        import routes_maintenance as rm
        store = self._store()
        tx = store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "history_keyed": True})
        self.ai._record_recent_import("A", "B", 2020, 1, REL, "/music/A/B", transaction_id=tx["id"])

        def ran(op):  # what a real rollback records
            store.update(op, status="Rolled Back", metadata={"rollback_followup": {"pending": True}})
            return {"ok": True, "operation_id": op, "status": "Rolled Back"}

        with mock.patch.object(rm, "transactions", store), \
                mock.patch.object(cw, "rollback_import_folder", side_effect=ran):
            rm._rollback_import_and_history(tx["id"])
            rm._rollback_import_and_history(tx["id"])
        self.assertEqual(self._entries(), [])
        self.assertTrue(store.get(tx["id"])["metadata"]["rollback_followup"]["done"])
        self.assertIs(rm._ENGINE_FAMILIES[cw.CONFIRMED_IMPORT_FAMILY][1], rm._rollback_import_and_history)


class ReviewRequeueTests(unittest.TestCase):
    """Orchestrator decision (option a): an import rollback puts its source
    folder back in Review only when the import copied, the folder still exists
    under an allowed downloads root, and Review has no row for it yet."""

    def setUp(self):
        import backend.pending_review_store as prs
        import routes_maintenance as rm
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.downloads = self.tmp / "downloads"
        self.source = self.downloads / "21 Savage - The Slaughter Tape"
        self.source.mkdir(parents=True)
        self.queue = self.tmp / "ai_pending_review.json"
        self.store = TransactionStore(str(self.tmp / "transactions"))
        for p in (mock.patch.object(prs, "_AI_PENDING_FILE", self.queue),
                  mock.patch.object(prs, "_library_album_ids_for_folder", return_value=[]),
                  mock.patch.object(prs, "_record_ai_review_decision"),
                  mock.patch.object(rm, "DOWNLOADS_ALLOWED_ROOTS", [self.downloads], create=True),
                  mock.patch.object(rm, "transactions", self.store),
                  mock.patch.object(rm, "_recent_import_target", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        self.rm = rm

    def _rollback(self, ran=True, **meta):
        tx = self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "source_folder": str(self.source), **meta})
        def rollback(op):  # what a real rollback records (ran) or a replay returns
            if ran:
                self.store.update(op, status="Rolled Back", metadata={"rollback_followup": {"pending": True}})
            return {"ok": True, "operation_id": op, "status": "Rolled Back"}

        with mock.patch.object(cw, "rollback_import_folder", side_effect=rollback):
            res = self.rm._rollback_import_and_history(tx["id"])
        # The frontend contract (#895): returned_to_review mirrors the requeue outcome.
        self.assertIs(res["returned_to_review"], res["review_requeue"]["status"] == "requeued")
        self.assertEqual(res["review_return_reason"], res["review_requeue"]["reason"])
        return res["review_requeue"], tx["id"]

    def _rows(self):
        return json.loads(self.queue.read_text()) if self.queue.exists() else []

    def test_copy_mode_source_present_is_requeued_once(self):
        requeue, tx_id = self._rollback()
        self.assertEqual((requeue["status"], requeue["reason"]), ("requeued", "requeued"))
        rows = self._rows()
        self.assertEqual([os.path.normcase(r["path"]) for r in rows], [os.path.normcase(str(self.source))])
        self.assertEqual(rows[0]["evidence"]["requeued_after_rollback"], tx_id)
        self.assertTrue(any("back in the Review queue" in line for line in self.store.get(tx_id)["logs"]))
        # Idempotent: a replay of the rollback, or a second run, adds no second row.
        self.assertEqual(self._rollback(ran=False)[0]["reason"], "already_rolled_back")
        self.assertEqual(self._rollback()[0]["reason"], "already_in_review")
        self.assertEqual(len(self._rows()), 1)

    def test_failed_rollback_reports_not_returned(self):
        with mock.patch.object(cw, "rollback_import_folder",
                               return_value={"ok": False, "code": "rollback_unverified"}):
            res = self.rm._rollback_import_and_history("txn_1_abcdefabcdef")
        self.assertIs(res["returned_to_review"], False)
        self.assertEqual(self._rows(), [])

    def test_existing_review_row_is_left_alone(self):
        self.queue.write_text(json.dumps([{"path": str(self.source), "folder_name": self.source.name,
                                           "suggestion": {"note": "keep me"}, "added_at": 1}]))
        requeue, _ = self._rollback()
        self.assertEqual((requeue["status"], requeue["reason"]), ("not_requeued", "already_in_review"))
        rows = self._rows()  # the queue's own loader may normalize origin fields; the row is kept
        self.assertEqual((len(rows), rows[0]["suggestion"]["note"]), (1, "keep me"))
        self.assertNotIn("requeued_after_rollback", rows[0].get("evidence") or {})

    def test_move_and_in_place_imports_are_not_requeued(self):
        self.assertEqual(self._rollback(use_move=True)[0]["reason"], "move_mode")
        self.assertEqual(self._rollback(in_place=True)[0]["reason"], "in_place")
        self.assertEqual(self._rows(), [])

    def test_missing_source_and_outside_downloads_are_not_requeued(self):
        outside = self.tmp / "elsewhere" / "Album"
        outside.mkdir(parents=True)
        self.assertEqual(self._rollback(source_folder=str(outside))[0]["reason"], "outside_downloads")
        self.assertEqual(self._rollback(source_folder=str(self.downloads))[0]["reason"], "outside_downloads")
        self.source.rmdir()
        requeue, _ = self._rollback()
        self.assertEqual((requeue["status"], requeue["reason"]), ("not_requeued", "source_missing"))
        self.assertIn("re-run Import Source", requeue["message"])
        self.assertEqual(self._rows(), [])


class RollbackPreviewRouteTests(_RouteEnvBase):
    def test_preview_is_read_only_and_matches_the_verdict(self):
        tx = self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY,
            "engine_result": {"album_id": 9, "item_ids": [31], "move_files": True}})
        ad = mock.MagicMock()
        ad.get_album.return_value = {"id": 9, "album": "B", "albumartist": "A", "artpath": "/music/A/B/cover.jpg"}
        ad.find_all_items_by_album_id.return_value = [{"id": 31, "path": "/music/A/B/01.flac"}]
        ad.preview_rollback_import.return_value = {
            "dry_run": True, "files": ["/music/A/B/01.flac"], "art": "/music/A/B/cover.jpg",
            "quarantine_root": "/config/webmanager-quarantine", "pruned_dirs": ["/music/A/B", "/music/A"]}
        before = json.dumps(self.store.get(tx["id"]), sort_keys=True)
        with mock.patch.object(cw, "beets_adapter", ad):
            resp = self.client.get(f"/api/transactions/{tx['id']}/rollback-preview")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertTrue(body["rollback"]["allowed"])
        self.assertNotIn("operations", body["rollback"])
        self.assertEqual(body["preview"]["files"], ["/music/A/B/01.flac"])
        self.assertEqual(body["preview"]["quarantine_root"], "/config/webmanager-quarantine")
        self.assertEqual(body["preview"]["folders_removed_if_empty"], ["/music/A/B", "/music/A"])
        self.assertTrue(body["preview"]["plan_exact"])
        ad.preview_rollback_import.assert_called_once_with(9, [31], move_files=True)
        for name in ("remove", "rollback_import", "run_import", "modify"):
            getattr(ad, name).assert_not_called()
        stored = self.store.get(tx["id"])
        self.assertEqual(json.dumps({k: v for k, v in stored.items() if k != "updated_at"}, sort_keys=True),
                         json.dumps({k: v for k, v in json.loads(before).items() if k != "updated_at"},
                                    sort_keys=True))

    def test_rollback_post_response_carries_returned_to_review(self):
        tx = self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "source_folder": "/nowhere/A", "use_move": True,
            "engine_result": {"album_id": 9, "item_ids": [31], "move_files": True}})
        ran = {"ok": True, "status": "Rolled Back", "operation_id": tx["id"]}
        with mock.patch.object(cw, "rollback_import_folder", return_value=ran):
            resp = self.client.post(f"/api/transactions/{tx['id']}/rollback")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200, body)
        self.assertIs(body["returned_to_review"], False)
        self.assertEqual(body["review_return_reason"], "already_rolled_back")

    def test_n9_preview_reports_the_refusal_when_the_album_is_gone(self):
        tx = self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY,
            "engine_result": {"album_id": 9, "item_ids": [31], "move_files": True}})
        ad = mock.MagicMock()
        ad.get_album.return_value = None
        preview = cw.preview_import_rollback(tx["id"], adapter=ad, store=self.store)
        self.assertFalse(preview["album_present"])
        self.assertEqual(preview["refusal_code"], "ALBUM_NOT_FOUND")
        self.assertIn("changes nothing", preview["refusal_message"])
        ad.preview_rollback_import.assert_not_called()

    def test_n10_a_refused_rollback_answers_409(self):
        tx = self.store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY,
            "engine_result": {"album_id": 9, "item_ids": [31], "move_files": True}})
        refused = {"ok": False, "code": "rollback_refused", "status": "Completed", "mutated": False,
                   "refusal_code": "ART_CHANGED", "error": "x"}
        with mock.patch.object(cw, "rollback_import_folder", return_value=refused):
            resp = self.client.post(f"/api/transactions/{tx['id']}/rollback")
        self.assertEqual(resp.status_code, 409, resp.get_json())

    def test_other_families_get_the_verdict_and_no_preview(self):
        tx = self.store.create(operation_type="Import", status="Completed")
        body = self.client.get(f"/api/transactions/{tx['id']}/rollback-preview").get_json()
        self.assertIsNone(body["preview"])
        self.assertFalse(body["rollback"]["allowed"])
        self.assertEqual(self.client.get("/api/transactions/txn_1_000000000000/rollback-preview").status_code, 404)


if __name__ == "__main__":
    unittest.main()
