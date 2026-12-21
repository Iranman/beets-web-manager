"""WB-01 Q1b-D06: a mixed multi-edition release folder is one Review decision.

Real-media layout (112 "Part III", 33 audio files): 2 loose files at the top,
``12'' Vinyl 01`` (7), ``12'' Vinyl 02`` (5), ``CD 01`` (16), ``CD 02`` (3).
The import preview showed it as "5 new folders eligible for Import All" and the
batch would have handed Beets each vinyl folder (and the rest) as its own
album. Synthetic placeholder files only; nothing is imported."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

from backend.matching.edition_layout import classify_layout, medium_kind  # noqa: E402

PART_III = {"": 2, "12'' Vinyl 01": 7, "12'' Vinyl 02": 5, "CD 01": 16, "CD 02": 3}


def setUpModule():
    global APP, ai, ii, patch_app_family
    tmp = Path(tempfile.mkdtemp(prefix="bwm_wb01_edition_env_"))
    os.environ.setdefault("BEETSDIR", str(tmp / "config"))
    os.environ.setdefault("LIB_PATH", str(tmp / "config" / "musiclibrary.blb"))
    os.environ.setdefault("AI_BATCH_STATE_DIR", str(tmp / "ai_batch_jobs"))
    os.environ.setdefault("METADATA_CACHE_DIR", str(tmp / "cache"))
    os.environ.setdefault("BEETS_TRANSACTION_DIR", str(tmp / "transactions"))
    os.environ["BEETS_WEB_AUTH_DISABLED"] = "1"
    (tmp / "config").mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT))
    import app as APP  # noqa: N811
    import backend.ai_service as ai
    import backend.import_identity as ii
    try:
        from _app_family import patch_app_family
    except ImportError:  # pragma: no cover
        from tests._app_family import patch_app_family


class LayoutRuleTests(unittest.TestCase):
    def test_part_iii_is_mixed(self):
        layout = classify_layout(2, {k: v for k, v in PART_III.items() if k})
        self.assertTrue(layout["mixed"])
        self.assertEqual(layout["kinds"], ["disc", "vinyl"])
        self.assertEqual([p["name"] for p in layout["parts"]], ["12'' Vinyl 01", "12'' Vinyl 02", "CD 01", "CD 02"])
        self.assertIn("several editions or media", layout["reason"])
        self.assertIn("2 audio file(s) at the top level", layout["reason"])

    def test_plain_multi_disc_album_is_not_mixed(self):
        self.assertFalse(classify_layout(0, {"CD 1": 12, "CD 2": 11})["mixed"])
        self.assertFalse(classify_layout(0, {"Disc 01": 9})["mixed"])

    def test_cd_folders_beside_loose_files_are_mixed(self):
        self.assertTrue(classify_layout(1, {"CD 1": 12, "CD 2": 11})["mixed"])

    def test_vinyl_sides_beets_does_not_merge_are_mixed(self):
        self.assertTrue(classify_layout(0, {"Vinyl 1": 6, "Vinyl 2": 6})["mixed"])
        self.assertTrue(classify_layout(0, {"Side A": 5, "Side B": 5})["mixed"])

    def test_artist_folder_with_album_subfolders_is_not_mixed(self):
        # Loose singles next to normal album folders: not media of one release.
        self.assertFalse(classify_layout(3, {"Forever (1999)": 9, "Part III (2001)": 21})["mixed"])
        self.assertFalse(classify_layout(0, {"Scans": 0, "CD 1": 0})["mixed"])

    def test_medium_names(self):
        self.assertEqual(medium_kind("CD 02"), "disc")
        self.assertEqual(medium_kind("12'' Vinyl 01"), "vinyl")
        self.assertEqual(medium_kind('12" Vinyl 02'), "vinyl")
        self.assertEqual(medium_kind("Vinyl Rip"), "")
        self.assertEqual(medium_kind("SACD 1"), "other")
        self.assertEqual(medium_kind("Forever (1999)"), "")
        # An album title containing a medium word is not a medium folder.
        self.assertEqual(medium_kind("21 Savage - The Slaughter Tape (2015)"), "")
        self.assertEqual(medium_kind("Sideshow 2"), "")


class _PartIII(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bwm_wb01_edition_", dir=os.getcwd())).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dl = self.tmp / "downloads"
        self.music = self.tmp / "music"
        self.dl.mkdir()
        self.music.mkdir()
        for name, value in (("_DOWNLOADS_ROOTS", [str(self.dl)]), ("DOWNLOADS_ALLOWED_ROOTS", [self.dl]),
                            ("TORRENT_SOURCE_ROOTS", [self.dl]), ("TORRENT_SOURCE_MOVE_ALLOWED", False),
                            ("PLAYLIST_DOWNLOAD_ALLOWED_ROOTS", []), ("MUSIC_ROOT", self.music),
                            ("DOWNLOADS_ROOT", self.dl),
                            ("_IMPORT_SOURCE_ALLOWED_ROOTS", (self.dl, self.music))):
            p = patch_app_family(APP, name, value)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"WEB_MANAGER_DATA_DIR": str(self.tmp / "data")})
        env.start()
        self.addCleanup(env.stop)
        self.part3 = self.dl / "112 - Part III (2001)"
        for sub, count in PART_III.items():
            folder = self.part3 / sub if sub else self.part3
            folder.mkdir(parents=True, exist_ok=True)
            for i in range(count):
                (folder / f"{i + 1:02d} Track.flac").write_bytes(b"x")
        (self.part3 / "folder.jpg").write_bytes(b"x")
        self.single = self.dl / "21 Savage - The Slaughter Tape (2015)"
        self.single.mkdir()
        for i in range(14):
            (self.single / f"{i + 1:02d} Song.flac").write_bytes(b"x")


class BatchUnitTests(_PartIII):
    def test_part_iii_is_one_batch_unit(self):
        found = ai._ai_batch_find_audio_dirs(str(self.dl), [])
        # Was 3 units (the parent with its CD folders, and each vinyl folder).
        self.assertEqual(found, [str(self.part3), str(self.single)])

    def test_stage_1_refuses_the_mixed_folder_before_beets(self):
        audio, conflict = ai._ai_batch_preimport_check(str(self.part3))
        self.assertEqual(audio, [])
        self.assertEqual(conflict["conflict"], "mixed_editions")
        self.assertIn("several editions or media", conflict["reason"])
        self.assertEqual(sorted(Path(p).name for p in conflict["paths"]),
                         ["12'' Vinyl 01", "12'' Vinyl 02", "CD 01", "CD 02"])
        self.assertEqual(conflict["edition_layout"]["root_audio_files"], 2)

    def test_a_normal_album_still_passes_stage_1(self):
        audio, conflict = ai._ai_batch_preimport_check(str(self.single))
        self.assertIsNone(conflict)
        self.assertEqual(len(audio), 14)


class MediumFalsePositiveTests(_PartIII):
    """F5: album titles that start with a medium word are albums, not media."""

    def make(self, rel, count=3):
        folder = self.dl / rel
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            (folder / f"{i + 1:02d} Song.flac").write_bytes(b"x")
        return folder

    def test_album_titles_are_not_medium_names(self):
        for name in ("Side B Sessions", "Side A Story", "Cd 2 Remixes", "Tape 2 Deluxe", "Vinyl 1 Rarities"):
            self.assertEqual(medium_kind(name), "", name)
        for name in ("CD 1", "Disc 02", "Vinyl 01", "12'' Vinyl 1", "Side A", "CD 02 FLAC", "Vinyl 1 [MP3]"):
            self.assertTrue(medium_kind(name), name)

    def test_a_lone_medium_like_title_stays_its_own_album(self):
        tape = self.make("Artist/Tape 2")
        lp1 = self.make("FKA twigs/LP1")
        sessions = self.make("Artist B/Side B Sessions")
        remixes = self.make("Artist C/Cd 2 Remixes")
        found = ai._ai_batch_find_audio_dirs(str(self.dl), [])
        for folder in (tape, lp1, sessions, remixes):
            self.assertIn(str(folder), found)
            self.assertNotIn(str(folder.parent), found)

    def test_a_lone_medium_like_subfolder_does_not_make_the_parent_mixed(self):
        self.assertFalse(classify_layout(4, {"LP1": 9})["mixed"])
        self.assertFalse(classify_layout(4, {"Tape 2": 9})["mixed"])

    def test_a_medium_folder_in_the_downloads_root_is_never_folded_into_it(self):
        vinyl = self.make("Vinyl 01")
        log = []
        found = ai._ai_batch_find_audio_dirs(str(self.dl), log)
        self.assertIn(str(vinyl), found)
        self.assertFalse(any("left in place" in line for line in log), log)

    def test_an_empty_medium_sibling_does_not_fold_a_lone_tape(self):
        # N2: an empty "Tape 2" must not pull "Tape 1" into a parent with its
        # own loose files (one unit, no mixed conflict, two albums as one).
        parent = self.make("EmptySib", 2)
        tape1 = self.make("EmptySib/Tape 1")
        (parent / "Tape 2").mkdir()
        found = ai._ai_batch_find_audio_dirs(str(self.dl), [])
        self.assertIn(str(tape1), found)
        self.assertIn(str(parent), found)

    def test_cd_folders_with_a_format_suffix_are_a_plain_multi_disc_album(self):
        # N4: "CD 01 [FLAC]" is a disc Beets merges, not another medium kind.
        self.assertEqual(medium_kind("CD 01 [FLAC]"), "disc")
        self.assertEqual(medium_kind("Disc 2 FLAC"), "disc")
        self.assertFalse(classify_layout(0, {"CD 01 [FLAC]": 9, "CD 02 [FLAC]": 8})["mixed"])
        two = self.dl / "TwoDisc"
        self.make("TwoDisc/CD 01 [FLAC]")
        self.make("TwoDisc/CD 02 [FLAC]")
        self.assertEqual([f for f in ai._ai_batch_find_audio_dirs(str(self.dl), []) if f.startswith(str(two))],
                         [str(two)])
        audio, conflict = ai._ai_batch_preimport_check(str(two))
        self.assertIsNone(conflict)
        self.assertEqual(len(audio), 6)

    def test_nested_format_folders_fold_into_their_release(self):
        nested = self.dl / "Nested"
        self.make("Nested/CD 01/FLAC")
        self.make("Nested/12'' Vinyl 01/FLAC")
        found = ai._ai_batch_find_audio_dirs(str(self.dl), [])
        self.assertIn(str(nested), found)
        self.assertFalse([f for f in found if f.startswith(str(nested) + os.sep)], found)


class PreviewTests(_PartIII):
    def test_preview_groups_the_editions(self):
        client = APP.app.test_client()
        with mock.patch("routes_import.composite_workflows.list_distinct_item_paths", return_value=[]), \
                mock.patch("routes_import._load_pending_reviews", return_value=[]):
            res = client.post("/api/import/preflight", json={"path": str(self.dl)})
        body = res.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["audio_files"], 47)
        self.assertEqual(len(body["edition_groups"]), 1, body["edition_groups"])
        group = body["edition_groups"][0]
        self.assertEqual(group["path"], str(self.part3))
        self.assertEqual(group["root_audio_files"], 2)
        # The five Part III rows are one Review decision, not Import All folders.
        self.assertEqual(body["edition_review_folders"], 5)
        marked = [r for r in body["folders"] if r.get("edition_group")]
        self.assertEqual(len(marked), 5)
        self.assertFalse(any(r.get("edition_group") for r in body["folders"] if r["path"] == str(self.single)))


if __name__ == "__main__":
    unittest.main()
