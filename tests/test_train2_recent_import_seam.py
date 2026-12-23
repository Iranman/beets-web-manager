"""Train 2 seam: a History row written with #889's album_id and
mb_releasegroupid through train 1's fenced, transaction-keyed write is the
row an import rollback removes, and only that row."""
from unittest import mock

import backend.composite_workflows as cw
from tests.test_wb01_import_transaction_audit import REL, RecentImportRollbackTests

RGID = "22222222-2222-2222-2222-222222222222"


class Train2RecentImportSeamTests(RecentImportRollbackTests):
    def _record(self, store, tid, album_id):
        album = {"albumartist": "A", "album": "B", "year": 2020, "mb_albumid": REL,
                 "mb_releasegroupid": RGID.upper()}
        log = []
        with mock.patch.object(cw, "get_album", return_value=album), \
                mock.patch.object(cw, "find_all_items_by_album_id", return_value=[{"path": "/music/A/B/01.flac"}]), \
                mock.patch.object(cw, "get_default_store", return_value=store):
            self.ai._record_recent_import_for_album(album_id, log, mb_albumid=REL, transaction_id=tid)
        return log

    def test_fenced_row_carries_889_fields_and_rollback_removes_only_it(self):
        store = self._store()
        mine = store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "history_keyed": True, "mb_albumid": REL})["id"]
        other = store.create(operation_type="Import", status="Completed", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "history_keyed": True, "mb_albumid": REL})["id"]
        self._record(store, other, 8)
        self._record(store, mine, 9)
        rows = self._entries()
        self.assertEqual([(r["transaction_id"], r["album_id"], r["mb_releasegroupid"]) for r in rows],
                         [(mine, 9, RGID), (other, 8, RGID)])
        # The rollback is recorded with its follow-up pending; the route's
        # follow-up removes the History row.
        store.transition(mine, "Completed", "Rolled Back")
        store.mutate(mine, lambda tx: {"metadata": {"rollback_followup": {"pending": True},
                                                    "rollback_result": {"removed": []}}})
        self._route(store, mine)
        self.assertEqual([r["transaction_id"] for r in self._entries()], [other])
        self.assertEqual(store.get(mine)["metadata"]["rollback_followup"]["history"], "done")

    def test_a_rolled_back_import_writes_no_row(self):
        store = self._store()
        tid = store.create(operation_type="Import", status="Rolled Back", metadata={
            "mutation_family": cw.CONFIRMED_IMPORT_FAMILY, "history_keyed": True})["id"]
        log = self._record(store, tid, 9)
        self.assertTrue(not self.file.exists() or self._entries() == [])
        self.assertTrue(any("rolled back meanwhile" in line for line in log), log)


def load_tests(loader, tests, pattern):
    return loader.loadTestsFromTestCase(Train2RecentImportSeamTests)
