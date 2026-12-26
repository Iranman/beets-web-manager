"""Album cleanup's "empty folder" must mean what the engine's remove_empty
accepts: a real directory (not a symlink) with no entries at all. A folder
holding only an empty CD1/, or a symlinked album folder, used to be planned
Safe "Remove empty album folder" and then refused at apply on every run."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.cleanup_service as cs

RG = "e7cf6b26-44f9-3b52-b8f8-bf140d8e85be"


class EmptyFolderMatchesEngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.artist = self.root / "Artist"
        self.artist.mkdir()

    def _issues_for(self, name):
        with mock.patch.object(cs, "_album_cleanup_db_index", return_value={}):
            plan = cs._album_folder_cleanup_plan(self.root)
        return [i for i in plan["issues"] if any(Path(p).name == name for p in i["current_folders"])]

    def test_folder_with_only_an_empty_subfolder_is_not_planned_for_removal(self):
        name = f"Album (2020) {{{RG}}}"
        (self.artist / name / "CD1").mkdir(parents=True)
        rec = cs._album_cleanup_folder_record(self.artist / name, {"folders": {}})
        self.assertFalse(rec["is_empty"])
        self.assertEqual(self._issues_for(name), [])

    def test_symlinked_album_folder_is_not_planned(self):
        real = self.artist / "Real (2020)"
        real.mkdir()
        (real / "01 a.flac").write_bytes(b"a")
        name = f"Link (2020) {{{RG}}}"
        try:
            os.symlink(real, self.artist / name, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks not permitted here: {exc}")
        self.assertFalse(cs._album_cleanup_folder_record(self.artist / name, {"folders": {}})["is_empty"])
        self.assertEqual(self._issues_for(name), [])

    def test_truly_empty_folder_stays_safe_and_apply_rechecks_entries(self):
        name = "Album (2020)"
        folder = self.artist / name
        folder.mkdir()
        issues = self._issues_for(name)
        self.assertEqual([i["safety"] for i in issues], ["Safe"])
        (folder / "CD1").mkdir()  # appears between plan and apply
        with mock.patch.object(cs, "_folder_cleanup_db_items", return_value=[]):
            plan = cs._album_cleanup_apply_plan(issues[0], self.root)
        self.assertIn("folder is not empty", plan["blockers"])
        self.assertEqual(plan["actions"], [])

    def _engine(self):
        """Engine double with the real remove_empty rule: refuse any entry."""
        def plan(payload):
            src = payload["source"]
            if os.path.isdir(src) and os.listdir(src):
                return {"ok": False, "error": "Directory is not empty", "code": "folder_cleanup_not_empty"}
            return {"ok": True, "operation_id": src}

        def apply(op_id):
            os.rmdir(op_id)
            return {"ok": True}
        return plan, apply

    def test_empty_subfolder_beside_a_tracked_duplicate_is_not_a_noop_merge(self):
        target = self.artist / f"Album (2020) {{{RG}}}"
        target.mkdir()
        (target / "01 a.flac").write_bytes(b"a")
        (self.artist / "Album (2020)" / "CD1").mkdir(parents=True)
        db_index = {"folders": {str(target.resolve(strict=False)): {
            "albums": [{"mb_releasegroupid": RG, "mb_albumid": "", "album": "Album", "year": 2020}],
            "item_count": 1}}}
        plan_fc, apply_fc = self._engine()
        with mock.patch.object(cs, "MUSIC_ROOT", self.root), \
                mock.patch.object(cs, "METADATA_CACHE_ROOT", self.root.parent / (self.root.name + "-cache")), \
                mock.patch.object(cs, "_album_cleanup_db_index", return_value=db_index), \
                mock.patch.object(cs, "_folder_cleanup_db_items",
                                  side_effect=lambda f: [1] if Path(f).name == target.name else []), \
                mock.patch.object(cs.composite_workflows, "plan_folder_cleanup", side_effect=plan_fc), \
                mock.patch.object(cs.composite_workflows, "apply_folder_cleanup", side_effect=apply_fc):
            plan = cs._album_folder_cleanup_plan(self.root)
            self.assertFalse([i for i in plan["issues"] if i["safe"]], plan["issues"])
            report = cs._album_folder_cleanup_apply_safe(self.root, [])
        self.assertEqual(report["summary"]["completed"], 0, report["summary"])
        self.assertFalse([i for i in report["issues"] if i.get("status") == "Completed"])

    def test_lone_stamped_folder_with_only_an_empty_subfolder_gets_no_issue(self):
        name = f"Album (2020) {{{RG}}} {{Album MbId}}"
        (self.artist / name / "CD1").mkdir(parents=True)
        self.assertEqual(self._issues_for(name), [])


if __name__ == "__main__":
    unittest.main()
