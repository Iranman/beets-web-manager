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


if __name__ == "__main__":
    unittest.main()
