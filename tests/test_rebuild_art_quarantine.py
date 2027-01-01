"""Rebuild Album Art / force repair replaces art by MBID only (#1060).

On 93680b9e the force path "quarantined" the current art with
plan/apply_album_artwork, whose apply ignores ``mode`` and runs the engine's
fetchart+embedart (any configured source, name searches included); it passed
a trash folder nothing ever wrote to; and it read a ``files_restored`` the
artwork rollback never returns. Each test below fails on that commit.
Temp stores and fake adapters only.
"""
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import app as app_module  # noqa: F401  (wires the route modules)
import routes_library
import backend.artwork_service as aws
import backend.composite_workflows as cw
from backend.transaction_engine import TransactionStore

REL = "aaaaaaaa-1111-4111-8111-111111111111"
RG = "bbbbbbbb-2222-4222-8222-222222222222"


def _album():
    return SimpleNamespace(id=7, albumartist="112", artist="112", album="Forever",
                           mb_albumid=REL, mb_releasegroupid=RG, artpath=b"/music/112/Forever/cover.jpg")


def _forbidden(*_a, **_kw):
    raise AssertionError("fetchart/embedart artwork family used")


class ForceRepairTests(unittest.TestCase):
    def _repair(self, replace):
        entry = {"album_id": 7, "has_local_art": True, "actionable": True}
        log = []
        with mock.patch.object(aws.lib, "get_album", return_value=_album()), \
                mock.patch.object(aws, "_album_art_repair_entry", return_value=entry), \
                mock.patch.object(aws, "_album_art_status", return_value={}), \
                mock.patch.object(aws, "_download_album_art_bytes", return_value=(b"img", {})), \
                mock.patch.object(aws, "_validate_album_art_bytes"), \
                mock.patch.object(aws.composite_workflows, "replace_album_art", side_effect=replace) as rep, \
                mock.patch.object(aws.composite_workflows, "plan_album_artwork", side_effect=_forbidden), \
                mock.patch.object(aws.composite_workflows, "apply_album_artwork", side_effect=_forbidden), \
                mock.patch.object(aws.composite_workflows, "rollback_album_artwork", side_effect=_forbidden):
            return aws._repair_album_art(7, log, force=True), rep, log

    def test_force_replaces_through_album_art_replace_only(self):
        result, rep, log = self._repair(lambda *a, **k: {
            "ok": True, "artpath": "/music/112/Forever/cover.jpg", "art_id": "q1", "operation_id": "tx1",
            "previous_artpath": "/music/112/Forever/cover.jpg"})
        self.assertEqual(result["status"], "saved")
        self.assertEqual(result["quarantine_art_id"], "q1")
        self.assertEqual(result["operation_id"], "tx1")
        self.assertEqual(rep.call_args.kwargs["source"], "coverartarchive")
        self.assertEqual(rep.call_args.kwargs["expected_mb_releasegroupid"], RG)
        self.assertTrue(any("engine quarantine q1" in line for line in log), log)
        self.assertNotIn("restored_current_art", result)

    def test_caa_miss_keeps_current_art_and_claims_no_restore(self):
        result, rep, log = self._repair(lambda *a, **k: {"ok": False, "code": "invalid_image",
                                                         "mutated": False, "error": "x"})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(rep.call_count, 2)  # release, then release group
        for key in ("restored_current_art", "quarantined_count", "quarantine_art_id"):
            self.assertNotIn(key, result)
        self.assertIn("  current art kept (nothing was replaced)", log)


    def test_unverified_write_stops_and_reports_unknown(self):
        # #1060 QA B2: Beets wrote but the artpath did not verify. No second
        # write, and never "current art kept".
        result, rep, log = self._repair(lambda *a, **k: {
            "ok": False, "status": "Recovery Required", "operation_id": "tx7",
            "artpath": "/music/x/cover.jpg", "verification_problems": ["artpath"]})
        self.assertEqual(rep.call_count, 1)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["operation_id"], "tx7")
        self.assertIn("tx7", result["error"])
        self.assertNotIn("  current art kept (nothing was replaced)", log)

    def test_no_previous_cover_claims_no_quarantine(self):
        result, _rep, log = self._repair(lambda *a, **k: {
            "ok": True, "artpath": "/music/112/Forever/cover.jpg", "art_id": "q2", "operation_id": "tx2",
            "previous_artpath": ""})
        self.assertEqual(result["status"], "saved")
        self.assertEqual(result["quarantine_art_id"], "")
        self.assertFalse(any("engine quarantine" in line for line in log), log)


class ArtworkFamilyModeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TransactionStore(root=tmp.name)

    def test_move_or_quarantine_mode_never_runs_fetchart(self):
        for mode in ("quarantine", "move"):
            ad = mock.Mock()
            ad.fetch_album_art.side_effect = _forbidden
            op = cw.plan_album_artwork({"mode": mode, "album_id": 7, "candidates": []},
                                       store=self.store)["operation_id"]
            res = cw.apply_album_artwork(op, adapter=ad, store=self.store)
            self.assertFalse(res["ok"])
            self.assertIs(res["mutated"], False)
            ad.fetch_album_art.assert_not_called()
            self.assertEqual(self.store.get(op)["status"], "Preview")

    def test_replace_result_names_the_engine_quarantine(self):
        ad = mock.Mock()
        ad.get_album.return_value = {"id": 7, "artpath": "/music/a/cover.jpg", "mb_releasegroupid": RG}
        ad.set_album_art.return_value = {"result": {"art_id": "q9", "artpath": "/music/a/cover.jpg",
                                                    "old_artpath": "/music/a/old.jpg"}}
        res = cw.replace_album_art(7, b"img", adapter=ad, store=self.store, source="coverartarchive")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["art_id"], "q9")
        self.assertEqual(res["previous_artpath"], "/music/a/old.jpg")


class RebuildSummaryTests(unittest.TestCase):
    def test_summary_reports_engine_quarantine_not_a_trash_folder(self):
        jobs = []
        results = [
            {"status": "saved", "saved_path": "/music/a/cover.jpg", "quarantine_art_id": "q1", "source": "coverartarchive"},
            {"status": "failed", "error": "No Cover Art Archive art for this release"},
            {"status": "unknown", "error": "check transaction tx7", "operation_id": "tx7"},
        ]
        albums = [SimpleNamespace(id=1), SimpleNamespace(id=2), SimpleNamespace(id=3)]
        with app_module.app.test_request_context("/api/rebuild-album-art", method="POST", json={"confirmed": True}), \
                mock.patch.object(routes_library, "_start_job", side_effect=lambda fn, **kw: jobs.append(fn) or ("", 202)), \
                mock.patch.object(routes_library.lib, "albums", return_value=albums), \
                mock.patch.object(routes_library, "_album_art_status", return_value={}), \
                mock.patch.object(routes_library, "_album_art_repair_entry", return_value={"actionable": True}), \
                mock.patch.object(routes_library, "_repair_album_art", side_effect=results) as repair, \
                mock.patch.object(routes_library, "_art_repair_build_report", return_value={}), \
                mock.patch.object(routes_library, "_art_repair_save_last"), \
                mock.patch.object(routes_library, "_invalidate_lib_cache"), \
                mock.patch.object(routes_library.time, "sleep"):
            routes_library.rebuild_album_art()
            log = []
            summary = jobs[0](log)
        self.assertEqual(repair.call_args.kwargs, {"force": True})
        self.assertEqual((summary["rebuilt"], summary["failed"], summary["unknown"], summary["quarantined"]),
                         (1, 1, 1, 1))
        for key in ("trash_root", "restored", "restored_items", "removed_existing"):
            self.assertNotIn(key, summary)
        self.assertIn("1 kept their current art", log[-1])


if __name__ == "__main__":
    unittest.main()
