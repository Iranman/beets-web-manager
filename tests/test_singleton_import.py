"""Community C3: singleton import (``beet import -s``).

End to end in a fresh interpreter (tests/fixtures/singleton_import/driver.py):
real embedded Beets, real webmanager plugin, real musicbrainz plugin answered
from synthetic recordings, synthetic WAV files, AcoustID stubbed at its one
network call. Plus the route and the plugin's human-only pin rule."""

import json
import os
import site
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "tests" / "fixtures" / "singleton_import" / "driver.py"
A, B, C, D, E, F = (f"11111111-0000-4000-8000-00000000000{n}" for n in range(1, 7))
ART = "aaaaaaaa-0000-4000-8000-000000000001"


def _beets_available() -> bool:
    try:
        import beetsplug.musicbrainz  # noqa: F401
    except ImportError:
        return False
    return True


@unittest.skipUnless(_beets_available(), "needs beets==2.14.1 (requirements.txt)")
class SingletonImportEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BEETS_", "BEETSDIR"))}
        env.update({"BWM_ROOT": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONUSERBASE": os.environ.get("PYTHONUSERBASE") or site.getuserbase()})
        proc = subprocess.run([sys.executable, str(DRIVER)], cwd=str(ROOT), env=env,
                              capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr[-4000:])
        cls.out = json.loads(proc.stdout.strip().splitlines()[-1])

    def _statuses(self, key):
        return [(Path(r["path"]).name, r["status"], r["reason_code"]) for r in self.out[key]["results"]]

    def test_one_song_follows_the_users_singleton_template_and_keeps_ids(self):
        self.assertTrue(self.out["status_ok"])
        self.assertEqual(self._statuses("one"), [("lonely.wav", "imported", None)])
        items = {i["title"]: i for i in self.out["items"]}
        # Rolled back at the end, so read the imported path from the result.
        lib_path = self.out["one"]["results"][0]["library_path"]
        self.assertEqual(Path(lib_path).relative_to(self.out["music_root"]).parts,
                         ("Loose Tracks", "Solo Artist", "Lonely Song.wav"))
        other = items["Other Tune"]
        self.assertIsNone(other["album_id"])
        self.assertEqual((other["mb_trackid"], other["mb_artistid"]), (B, ART))

    def test_unrelated_songs_in_one_folder_each_get_their_own_outcome(self):
        self.assertEqual(self._statuses("mixed"), [
            ("b.wav", "imported", None), ("c.wav", "imported", None),
            ("d.wav", "review", "belongs_to_library_album"), ("e.wav", "review", "identity_unconfirmed")])
        tx_ids = {r["transaction_id"] for r in self.out["mixed"]["results"] if r["status"] == "imported"}
        self.assertEqual(len(tx_ids), 2, "one reversible transaction per file")

    def test_track_of_a_library_album_never_creates_an_album_and_offers_attach(self):
        self.assertEqual(self.out["albums"], [["Held Album", "22222222-0000-4000-8000-0000000000aa"]])
        row = next(r for r in self.out["reviews"] if r["path"].endswith("d.wav"))
        self.assertTrue(row["missing_track_review"])
        self.assertEqual(row["existing_album_ids"], [1])
        self.assertEqual(row["attach"]["existing_album_id"], 1)
        self.assertEqual(row["attach"]["mb_releasegroupid"], "22222222-0000-4000-8000-0000000000aa")
        self.assertTrue(row["attach"]["selected_source_files"][0].endswith("d.wav"))

    def test_duplicate_recording_is_not_imported_twice(self):
        res = self.out["again"]["results"][0]
        self.assertEqual(res["status"], "duplicate")
        self.assertEqual(res["existing_item_id"], self.out["one"]["results"][0]["item_id"])

    def test_tags_that_disagree_go_to_review_until_a_human_confirms_the_recording(self):
        self.assertEqual(self._statuses("badtag_auto"), [("track01.wav", "review", "identity_unconfirmed")])
        human = self.out["badtag_human"]["results"][0]
        self.assertEqual(human["status"], "imported")
        self.assertTrue(human["confirmed_fingerprint_primary"])
        items = {i["title"]: i for i in self.out["items"]}
        self.assertEqual(items["Real Name"]["mb_trackid"], F)  # Beets wrote the MusicBrainz title
        self.assertFalse(any(r["path"].endswith("track01.wav") for r in self.out["reviews"]),
                         "the imported file's Review row is cleared")

    def test_rollback_removes_the_item_and_its_copy_and_keeps_the_source(self):
        self.assertEqual(self.out["tx_before"], {"status": "Completed", "source": "singleton_import"})
        self.assertEqual(self.out["tx_family"], "recover_import_v1")
        self.assertTrue(self.out["rollback_available"])
        self.assertEqual(self.out["rollback"], {"ok": True, "status": "Rolled Back"})
        self.assertIsNone(self.out["after_rollback_item"])
        self.assertFalse(self.out["after_rollback_file"])
        self.assertTrue(self.out["source_left"])
        self.assertEqual(self.out["stats_after"], {"albums": 1, "items": 4})

    def test_only_the_recorded_musicbrainz_lookups_are_made(self):
        self.assertEqual(self.out["requests"],
                         [f"https://musicbrainz.org/ws/2/recording/{r}" for r in (A, B, C, F)])


class PinnedSingletonRuleTests(unittest.TestCase):
    def _task(self, path):
        cand = types.SimpleNamespace(info=types.SimpleNamespace(track_id=F))
        return types.SimpleNamespace(item=types.SimpleNamespace(path=path.encode()), is_album=False,
                                     candidates=[cand]), cand

    def test_only_the_human_path_with_matching_fingerprint_evidence_pins(self):
        from beetsplug.webmanager.operations import _pinned_singleton_match as pin
        path = os.path.abspath("x.wav")
        task, cand = self._task(path)
        self.assertIs(pin(task, F, True, {path: [F]}), cand)
        self.assertIsNone(pin(task, F, False, {path: [F]}), "never on the automatic path")
        self.assertIsNone(pin(task, F, True, {}), "never without fingerprint evidence")
        self.assertIsNone(pin(task, F, True, {path: [A]}), "evidence must name the pinned recording")
        self.assertIsNone(pin(task, F, True, {path: [F, A]}), "ambiguous evidence does not pin")


class CleanAllRootRepairTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "the scan matches POSIX item paths, as in the container")
    def test_flat_singleton_folder_is_not_a_shallow_album(self):
        import backend.library_service as ls
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Singles").mkdir()
            (root / "Singles" / "Solo Artist - Song.mp3").write_bytes(b"x")
            (root / "Shallow (2001)").mkdir()
            (root / "Shallow (2001)" / "01.mp3").write_bytes(b"x")
            items = [types.SimpleNamespace(id=1, album_id=None, path=str(root / "Singles" / "Solo Artist - Song.mp3")),
                     types.SimpleNamespace(id=2, album_id=7, path=str(root / "Shallow (2001)" / "01.mp3"))]
            with mock.patch.object(ls, "lib", types.SimpleNamespace(items=lambda q: items)):
                scan = ls._root_folder_repair_scan(root)
        self.assertEqual([f["name"] for f in scan["shallow_folders"]], ["Shallow (2001)"])
        self.assertEqual(scan["orphaned_folders"], [])


class SingletonRouteTests(unittest.TestCase):
    def test_post_import_with_singletons_starts_the_singleton_job(self):
        import app as app_module
        import routes_import
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "loose"
            src.mkdir()
            start = mock.Mock(return_value=types.SimpleNamespace(job_id="job-s"))
            with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}), \
                    mock.patch.object(routes_import, "_resolve_import_source_path", return_value=(src, None)), \
                    mock.patch.object(routes_import, "DOWNLOADS_ALLOWED_ROOTS", [Path(td)]), \
                    mock.patch.object(routes_import.jobs, "start_python", start):
                res = app_module.app.test_client().post(
                    "/api/import", json={"path": str(src), "singletons": True, "search_id": F},
                    headers={"Origin": "http://localhost", "X-Beets-CSRF": "1"})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertEqual(res.get_json(), {"ok": True, "job_id": "job-s", "singletons": True})
        self.assertEqual(start.call_args.kwargs["metadata"]["type"], "singleton-import")

    def test_singleton_source_outside_downloads_is_refused(self):
        import app as app_module
        import routes_import
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as other:
            start = mock.Mock()
            with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_DISABLED": "1"}), \
                    mock.patch.object(routes_import, "_resolve_import_source_path", return_value=(Path(other), None)), \
                    mock.patch.object(routes_import, "DOWNLOADS_ALLOWED_ROOTS", [Path(td)]), \
                    mock.patch.object(routes_import.jobs, "start_python", start):
                res = app_module.app.test_client().post(
                    "/api/import", json={"path": other, "singletons": True},
                    headers={"Origin": "http://localhost", "X-Beets-CSRF": "1"})
        self.assertEqual(res.status_code, 400)
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
