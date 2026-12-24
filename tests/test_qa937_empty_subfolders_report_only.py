"""QA #937: a folder holding only empty subfolders is one report-only issue.
Every apply route (apply-issue, apply-safe, Clean All's release-group merge)
must leave it on disk and never reach the folder-cleanup engine."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backend.cleanup_service as cs

RG = "e7cf6b26-44f9-3b52-b8f8-bf140d8e85be"
routes = maint = flask_app = None


def setUpModule():
    global routes, maint, flask_app
    import app
    import backend.maintenance_service as maint
    import routes_cleanup as routes
    flask_app = app.app


class EmptySubfoldersReportOnlyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "music"
        self.artist = self.root / "Artist"
        self.artist.mkdir(parents=True)
        self.engine_plan = mock.Mock(side_effect=AssertionError("engine plan called"))
        self.engine_apply = mock.Mock(side_effect=AssertionError("engine apply called"))
        cache = Path(tmp.name).resolve() / "cache"
        patches = [
            mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}),
            mock.patch.object(cs, "MUSIC_ROOT", self.root),
            mock.patch.object(cs, "METADATA_CACHE_ROOT", cache),
            mock.patch.object(cs, "_album_cleanup_db_index", return_value={}),
            mock.patch.object(cs, "_folder_cleanup_db_items", return_value=[]),
            mock.patch.object(cs, "_album_cleanup_save_report"),
            mock.patch.object(cs.composite_workflows, "plan_folder_cleanup", self.engine_plan),
            mock.patch.object(cs.composite_workflows, "apply_folder_cleanup", self.engine_apply),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _make(self, name="Album (2020)", subs=("CD1",)):
        for sub in subs:
            (self.artist / name / sub).mkdir(parents=True, exist_ok=True)
        return self.artist / name

    def _issues(self, name):
        plan = cs._album_folder_cleanup_plan(self.root)
        return [i for i in plan["issues"] if any(Path(p).name == name for p in i["current_folders"])]

    def _assert_engine_untouched(self):
        self.engine_plan.assert_not_called()
        self.engine_apply.assert_not_called()

    def _run_route_job(self, path, body):
        with mock.patch.object(routes, "MUSIC_ROOT", self.root), \
                mock.patch.object(routes, "METADATA_CACHE_ROOT", self.root.parent / "cache"), \
                mock.patch.object(routes, "_album_cleanup_running_job", return_value=None), \
                mock.patch.object(routes, "_album_cleanup_save_report"), \
                mock.patch.object(routes, "jobs") as jobs:
            jobs.start_python.return_value.job_id = "qa-job"
            resp = flask_app.test_client().post(path, json=body)
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
            fn = jobs.start_python.call_args[0][0]
            return fn([], None, None)

    def test_apply_issue_route_blocks_and_keeps_folder(self):
        folder = self._make()
        issue = self._issues("Album (2020)")[0]
        report = self._run_route_job("/api/clean/album-folders/apply-issue",
                                     {"issue_id": issue["id"], "confirmed": True})
        self.assertEqual(report["issues"][0]["status"], "Blocked")
        self.assertEqual(report["summary"]["completed"], 0)
        self.assertEqual(report["operations"], [])
        self.assertTrue((folder / "CD1").is_dir())
        self._assert_engine_untouched()

    def test_apply_safe_route_selects_nothing(self):
        folder = self._make()
        report = self._run_route_job("/api/clean/album-folders/apply-safe", {})
        self.assertEqual(report["summary"]["completed"], 0, report["summary"])
        self.assertEqual(report["summary"]["safe_issues_selected"], 0, report["summary"])
        self.assertTrue((folder / "CD1").is_dir())
        self._assert_engine_untouched()

    def test_clean_all_release_group_merge_selects_nothing(self):
        folder = self._make()
        with mock.patch.object(maint, "MUSIC_ROOT", self.root), \
                mock.patch.object(maint, "_running_job_of_type", return_value=None), \
                mock.patch.object(maint, "_album_cleanup_save_report"), \
                mock.patch.object(maint, "_maintenance_save_last_report"):
            report = maint._maintenance_release_group_merge([])
        self.assertEqual(report["summary"]["completed"], 0, report["summary"])
        self.assertEqual(report["summary"]["safe_issues_selected"], 0, report["summary"])
        self.assertTrue((folder / "CD1").is_dir())
        self._assert_engine_untouched()

    def test_file_appearing_between_plan_and_apply_is_still_refused(self):
        folder = self._make()
        issue = self._issues("Album (2020)")[0]
        (folder / "CD1" / "01 late.flac").write_bytes(b"x")
        applied = cs._album_cleanup_apply_issue(issue, self.root, self.root.parent / "trash", [], {}, [])
        self.assertEqual(applied["status"], "Blocked")
        self.assertTrue((folder / "CD1" / "01 late.flac").is_file())
        self._assert_engine_untouched()

    def test_deeply_nested_empty_dirs_are_one_issue(self):
        deep = "/".join(f"L{i}" for i in range(8))
        self._make(subs=(deep,))
        issues = self._issues("Album (2020)")
        self.assertEqual([i["issue_types"] for i in issues], [["empty_subfolders_only"]])
        self.assertEqual(len(issues[0]["empty_subfolders"]), 8)
        self.assertFalse(issues[0]["safe"])

    def test_many_subfolders_keep_reason_bounded(self):
        self._make(subs=[f"D{i:04d}" for i in range(300)])
        issue = self._issues("Album (2020)")[0]
        self.assertIn("(+295 more)", issue["risk_reason"])
        self.assertLess(len(issue["risk_reason"]), 300)

    def test_hidden_file_deep_inside_is_not_report_only(self):
        folder = self._make(subs=("CD1/Scans/deep",))
        (folder / "CD1" / "Scans" / "deep" / ".DS_Store").write_bytes(b"x")
        issues = self._issues("Album (2020)")
        self.assertFalse([i for i in issues if "empty_subfolders_only" in i["issue_types"]], issues)
        self.assertFalse([i for i in issues if i["safe"]], issues)

    def test_unreadable_subfolder_gets_no_issue(self):
        self._make()

        def walk(top, onerror=None, **_):
            onerror(PermissionError(13, "denied", str(top)))
            return iter(())
        with mock.patch.object(cs.os, "walk", side_effect=walk):
            issues = self._issues("Album (2020)")
        self.assertEqual(issues, [])

    def test_symlinked_subfolder_gets_no_issue(self):
        folder = self._make(subs=())
        folder.mkdir(parents=True)
        try:
            os.symlink(self.artist, folder / "CD1", target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks not permitted here: {exc}")
        self.assertEqual(self._issues("Album (2020)"), [])

    def test_beside_real_duplicates_the_group_excludes_it(self):
        empty = self._make()
        for name in ("Album (2020) [WEB]", "Album (2020) [CD]"):
            (self.artist / name).mkdir()
            (self.artist / name / "01 a.flac").write_bytes(name.encode())
        plan = cs._album_folder_cleanup_plan(self.root)
        mine = [i for i in plan["issues"] if str(empty) in i["current_folders"]]
        self.assertEqual([i["issue_types"] for i in mine], [["empty_subfolders_only"]])
        self.assertEqual(mine[0]["current_folders"], [str(empty)])

    def test_truly_empty_folder_still_safe(self):
        (self.artist / "Album (2020)").mkdir()
        issues = self._issues("Album (2020)")
        self.assertEqual([(i["issue_types"], i["safety"]) for i in issues], [(["empty_folder"], "Safe")])


if __name__ == "__main__":
    unittest.main()
