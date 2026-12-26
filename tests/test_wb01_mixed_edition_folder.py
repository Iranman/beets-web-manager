"""WB-01 Q1b-D06: a mixed multi-edition release folder is one Review decision.

Real-media layout (112 "Part III", 33 audio files): 2 loose files at the top,
``12'' Vinyl 01`` (7), ``12'' Vinyl 02`` (5), ``CD 01`` (16), ``CD 02`` (3).
The import preview showed it as "5 new folders eligible for Import All" and the
batch would have handed Beets each vinyl folder (and the rest) as its own
album. Synthetic placeholder files only; nothing is imported."""
import importlib.util
import json
import os
import subprocess
import shutil
import sys
import time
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
        # Album folders only: each album is decided on its own.
        artist = classify_layout(0, {"Forever (1999)": 9, "Part III (2001)": 21})
        self.assertEqual(artist["action"], "descend")
        # Loose singles next to album folders: which files form an album is
        # ambiguous (INVARIANT D), so it is one unit that goes to Review.
        self.assertEqual(classify_layout(3, {"Forever (1999)": 9, "Part III (2001)": 21})["conflict"],
                         "ambiguous_layout")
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
    DL_NAME = "downloads"  # the approved downloads root's folder name

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bwm_wb01_edition_", dir=os.getcwd())).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dl = self.tmp / self.DL_NAME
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

    def test_a_lone_medium_like_subfolder_alone_is_not_a_grouping(self):
        # Nothing beside it: the subfolder is its own album (discovery descends).
        self.assertEqual(classify_layout(0, {"LP1": 9})["action"], "descend")
        self.assertFalse(classify_layout(0, {"Tape 2": 9})["mixed"])
        # Next to loose audio it is ambiguous (INVARIANT D, #894 item 3): Review.
        self.assertEqual(classify_layout(4, {"LP1": 9})["conflict"], "mixed_editions")

    def test_a_medium_folder_in_the_downloads_root_is_never_folded_into_it(self):
        vinyl = self.make("Vinyl 01")
        log = []
        found = ai._ai_batch_find_audio_dirs(str(self.dl), log)
        self.assertIn(str(vinyl), found)
        self.assertFalse(any("left in place" in line for line in log), log)

    def test_an_empty_medium_sibling_counts_for_nothing(self):
        # N2 / INVARIANT D: the empty "Tape 2" is ignored; loose files beside
        # "Tape 1" are one ambiguous unit (never two overlapping units, never
        # one unit that passes Stage 1).
        parent = self.make("EmptySib", 2)
        self.make("EmptySib/Tape 1")
        (parent / "Tape 2").mkdir()
        found = [f for f in ai._ai_batch_find_audio_dirs(str(self.dl), []) if f.startswith(str(parent))]
        self.assertEqual(found, [str(parent)])
        _audio, conflict = ai._ai_batch_preimport_check(str(parent))
        self.assertEqual(conflict["conflict"], "mixed_editions")
        self.assertEqual([Path(p).name for p in conflict["paths"]], ["Tape 1"])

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


def _make(base, rel, count=3):
    folder = base / rel
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (folder / f"{i + 1:02d} Song.flac").write_bytes(b"x")
    return folder


# INVARIANT D layout matrix (#894 review). Each entry: the files to create
# (folder -> audio count, 0 = empty folder) and the expected import units
# with the Stage 1 conflict each one gets ("" = imported normally). Paths are
# relative to the approved downloads root.
LAYOUTS = {
    "slaughter_tape": ({"21 Savage - The Slaughter Tape (2015)": 14},
                       {"21 Savage - The Slaughter Tape (2015)": ""}),
    "forever": ({"112 - Forever (2000)": 15}, {"112 - Forever (2000)": ""}),
    # N2/N3: Beets sorts "CD 2" before "CD1" and merges only names with the
    # first one's prefix ("CD ") plus a digit, so these are two albums.
    "cd1_cd_space2": ({"Double/CD1": 10, "Double/CD 2": 9}, {"Double": "ambiguous_layout"}),
    "cd1_cd2": ({"Double/CD1": 10, "Double/CD2": 9}, {"Double": ""}),
    "lower_cd1_upper_disc2": ({"Mixed/cd1": 5, "Mixed/DISC 2": 5}, {"Mixed": "ambiguous_layout"}),
    "cd1_disc2": ({"Mixed/CD1": 5, "Mixed/Disc 2": 5}, {"Mixed": "ambiguous_layout"}),
    "disc_n_of_m": ({"Set/Disc 1 of 2": 5, "Set/Disc 2 of 2": 5}, {"Set": ""}),
    "cd01_flac": ({"Rip/CD 01 [FLAC]": 5, "Rip/CD 02 [FLAC]": 5}, {"Rip": ""}),
    "cd1_cd2_bonus": ({"WithBonus/CD 1": 10, "WithBonus/CD 2": 9, "WithBonus/Bonus": 3},
                      {"WithBonus": "ambiguous_layout"}),
    "flac_mp3": ({"Editions/FLAC": 10, "Editions/MP3": 10}, {"Editions": "mixed_editions"}),
    "lp1_flac_mp3": ({"FKA/LP1/FLAC": 10, "FKA/LP1/MP3": 10}, {"FKA/LP1": "mixed_editions"}),
    "lone_cd1": ({"Artist A/CD 1": 9}, {"Artist A/CD 1": ""}),
    "lone_cd1_plus_loose": ({"LoneCD": 2, "LoneCD/CD 1": 9}, {"LoneCD": "mixed_editions"}),
    "lone_tape2": ({"Artist B/Tape 2": 12}, {"Artist B/Tape 2": ""}),
    "tapes_plus_singles": ({"Mixtapes": 2, "Mixtapes/Tape 1": 8, "Mixtapes/Tape 2": 8},
                           {"Mixtapes": "mixed_editions"}),
    "root_level_vinyl": ({"Vinyl 01": 6}, {"Vinyl 01": ""}),
    # N-h: two discs loose in the root are two units; each is one part of
    # a release whose other disc sits beside it, so each is refused.
    "root_level_cds": ({"CD1": 6, "CD2": 5}, {"CD1": "mixed_editions", "CD2": "mixed_editions"}),
    "nested_medium_format": ({"Nested/CD 01/FLAC": 10, "Nested/12'' Vinyl 01/FLAC": 6},
                             {"Nested": "mixed_editions"}),
    "empty_medium_sibling": ({"EmptySib": 2, "EmptySib/Tape 1": 3, "EmptySib/Tape 2": 0},
                             {"EmptySib": "mixed_editions"}),
    "artist_with_albums": ({"Artist C/Album One": 9, "Artist C/Album Two": 11},
                           {"Artist C/Album One": "", "Artist C/Album Two": ""}),
    "artist_singles_plus_albums": ({"Artist D": 3, "Artist D/Album One": 9},
                                   {"Artist D": "ambiguous_layout"}),
    "format_suffix_discs": ({"TwoDisc/CD 01 [FLAC]": 7, "TwoDisc/CD 02 [FLAC]": 6}, {"TwoDisc": ""}),
    # #894 item 1: anything nested inside a disc folder (Beets merges it all).
    "two_formats_inside_one_disc": ({"Album/CD 1/FLAC": 8, "Album/CD 1/MP3": 8, "Album/CD 2/FLAC": 6},
                                    {"Album": "mixed_editions"}),
    "format_per_disc": ({"PerDisc/CD 1/FLAC": 8, "PerDisc/CD 2/MP3": 6}, {"PerDisc": "mixed_editions"}),
    "albums_inside_a_disc": ({"Boxed/CD 1/Album A": 8, "Boxed/CD 1/Album B": 7, "Boxed/CD 2": 6},
                             {"Boxed": "ambiguous_layout"}),
    # #894 QA B2: Beets merges these ("merge_" = real Beets makes ONE album),
    # but they are not all plain disc folders, so they may be different
    # albums: refused as ambiguous, never imported as one.
    "merge_cd1_cd1_bonus": ({"Bonus/CD1": 5, "Bonus/CD1 (Bonus)": 3}, {"Bonus": "ambiguous_layout"}),
    "merge_cd_remixes": ({"Remixes/Cd 2 Remixes": 5, "Remixes/Cd 3 Remixes": 5}, {"Remixes": "ambiguous_layout"}),
    "merge_digital_media": ({"DM/Digital Media 1": 5, "DM/Digital Media 2": 5}, {"DM": "ambiguous_layout"}),
    "disc2_bonus": ({"DB/Disc 1": 5, "DB/Disc 2": 5, "DB/Disc 2 Bonus": 2}, {"DB": "ambiguous_layout"}),
    # ... and these plain disc sets stay one album (B2 / N-b).
    "cd_dash": ({"Dash/CD-1": 5, "Dash/CD-2": 5}, {"Dash": ""}),
    # #894 F2: titled disc folders Beets merges. Untagged, nothing proves they
    # are one album, so Stage 1 sends them to Review (TitledDiscTests prove
    # the tagged case imports as one album).
    "merge_titled_cd": ({"Titled/CD1 - Early Years": 4, "Titled/CD2 - Greatest Hits": 4},
                        {"Titled": "ambiguous_layout"}),
    "merge_album_paren_disc": ({"Paren/Album (Disc 1)": 4, "Paren/Album (Disc 2)": 4},
                               {"Paren": "ambiguous_layout"}),
    "merge_disc_dash_title": ({"Dash2/Disc 1 - Studio": 4, "Dash2/Disc 2 - Live": 4},
                              {"Dash2": "ambiguous_layout"}),
    "cd1_to_cd100": ({f"Hundred/CD{i}": 1 for i in range(1, 101)}, {"Hundred": ""}),
    "cd_underscore": ({"Under/CD_1": 5, "Under/CD_2": 5}, {"Under": ""}),
    # N-a: Beets' patterns are bytes (ASCII digits and case only), so these are
    # NOT disc folders to Beets: each is its own album, and its own unit.
    "arabic_indic_digits": ({"AI/CD\u0661": 4, "AI/CD\u0662": 4}, {"AI/CD\u0661": "", "AI/CD\u0662": ""}),
    "fullwidth_digits": ({"FW/CD\uff11": 4, "FW/CD\uff12": 4}, {"FW/CD\uff11": "", "FW/CD\uff12": ""}),
    "turkish_dotted_i": ({"TR/D\u0130SC 1": 4, "TR/D\u0130SC 2": 4},
                         {"TR/D\u0130SC 1": "", "TR/D\u0130SC 2": ""}),
}


class InvariantDTests(_PartIII):
    """One discovery rule; units never overlap; ambiguous groupings are ONE
    unit that Stage 1 refuses before Beets."""

    def build(self, files):
        for rel, count in files.items():
            _make(self.dl, rel, count)

    def check(self, name, files, expected):
        self.build(files)
        found = ai._ai_batch_find_audio_dirs(str(self.dl), [])
        mine = {str(Path(f).relative_to(self.dl)).replace(os.sep, "/"): f for f in found}
        self.assertEqual(sorted(mine), sorted(expected), name)
        for rel, conflict in expected.items():
            audio, refused = ai._ai_batch_preimport_check(mine[rel])
            self.assertEqual((refused or {}).get("conflict", ""), conflict, f"{name}: {rel} {refused}")
            if not conflict:
                self.assertTrue(audio, rel)
        for a in found:  # INVARIANT D: no unit holds another unit's files
            for b in found:
                self.assertFalse(a != b and Path(a) in Path(b).parents, (a, b))

    def test_layout_matrix(self):
        for name, (files, expected) in LAYOUTS.items():
            with self.subTest(layout=name):
                shutil.rmtree(self.dl)
                self.dl.mkdir()
                self.check(name, files, expected)

    @unittest.skipUnless(importlib.util.find_spec("beets"), "needs beets==2.14.1")
    def test_every_layout_against_real_beets_grouping(self):
        """N2/N3: for every unit of every matrix layout, real Beets
        (``albums_in_dir``) makes exactly ONE album from a unit Web Manager
        imports normally, and Beets really splits every disc-folder unit Web
        Manager refuses as ``ambiguous_layout``."""
        for name, (files, expected) in LAYOUTS.items():
            with self.subTest(layout=name):
                shutil.rmtree(self.dl)
                self.dl.mkdir()
                self.build(files)
                # What the code decides, not the matrix's expectation.
                units = {u: ((ai._ai_batch_preimport_check(u)[1] or {}).get("conflict", ""))
                         for u in ai._ai_batch_find_audio_dirs(str(self.dl), [])}
                proc = subprocess.run([sys.executable, str(ROOT / "tests" / "fixtures" / "embedded_layout" / "groups.py"),
                                       json.dumps(sorted(units))], capture_output=True, text=True, timeout=300)
                self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
                beets = json.loads(proc.stdout.strip().splitlines()[-1])
                for path, conflict in units.items():
                    if not conflict:
                        self.assertEqual(len(beets[path]), 1, (name, path, beets[path]))
                    elif conflict == "ambiguous_layout" and name.startswith(("cd1_", "lower_cd1")):
                        self.assertGreater(len(beets[path]), 1, (name, path, beets[path]))
                    elif name.startswith("merge_"):  # B2: refused although Beets merges it
                        self.assertEqual(len(beets[path]), 1, (name, path, beets[path]))

    def test_part_iii_and_slaughter_tape_in_one_scan(self):
        found = ai._ai_batch_find_audio_dirs(str(self.dl), [])
        self.assertEqual(found, [str(self.part3), str(self.single)])
        self.assertEqual(ai._ai_batch_preimport_check(str(self.part3))[1]["conflict"], "mixed_editions")
        self.assertIsNone(ai._ai_batch_preimport_check(str(self.single))[1])


class ApprovedRootBoundaryTests(_PartIII):
    """#894 F2/F3/F4: approved roots are discovery boundaries; hidden files
    are never counted."""

    def nest_root(self, rel):
        inner = self.dl / rel
        inner.mkdir(parents=True, exist_ok=True)
        p = patch_app_family(APP, "TORRENT_SOURCE_ROOTS", [self.dl, inner])
        p.start()
        self.addCleanup(p.stop)
        return inner

    def found(self, log=None):
        return [f for f in ai._ai_batch_find_audio_dirs(str(self.dl), log if log is not None else [])
                if Path(f) not in (self.part3, self.single)]

    def test_nested_approved_root_is_refused_as_a_source(self):  # F2
        from backend.serializers import _resolve_import_review_source_path
        inner = self.nest_root("Torrents")
        self.assertEqual(_resolve_import_review_source_path(str(inner), expected_type="dir"),
                         (None, "Refusing to operate on an approved root."))
        album = _make(inner, "Album", 3)
        _make(inner, "", 1)  # a stray file in the nested root
        self.assertEqual(self.found(), [str(album)])

    def test_contained_real_dir(self):
        from backend.serializers import _contained_real_dir
        self.assertEqual(_contained_real_dir(self.dl), self.dl)
        self.assertEqual(_contained_real_dir(self.part3), Path(os.path.realpath(self.part3)))
        self.assertIsNone(_contained_real_dir(self.tmp))  # holds the roots, is not under one
        self.assertIsNone(_contained_real_dir(self.tmp / "elsewhere"))

    def test_folder_holding_an_approved_root_is_never_a_unit(self):  # F3
        inner = self.nest_root("Box/Inbox")
        _make(self.dl, "Box", 2)  # loose audio next to the nested root
        album = _make(inner, "Album", 3)
        log = []
        self.assertEqual(self.found(log), [str(album)])
        self.assertTrue(any("holds an approved root" in line for line in log), log)

    def test_hidden_files_are_not_counted(self):  # F4
        mac = self.dl / "Mac"
        _make(mac, "CD1", 3)
        _make(mac, "CD2", 3)
        (mac / "._01 Song.flac").write_bytes(b"x")  # macOS resource fork
        _make(mac, ".AppleDouble", 2)
        self.assertEqual(self.found(), [str(mac)])
        unit = next(u for u in ai._ai_batch_discover_units(str(self.dl)) if u["path"] == str(mac))
        # Was mixed_editions in discovery (the dot-file counted as loose audio)
        # while Stage 1 skipped it: the two disagreed.
        self.assertEqual((unit["layout"]["conflict"], unit["layout"]["root_audio_files"]), ("", 0))
        _audio, refused = ai._ai_batch_preimport_check(str(mac))
        self.assertIsNone(refused)
        self.assertIsNone(ii.folder_edition_layout(str(mac)))


class ReviewImportLayoutGuardTests(_PartIII):
    """#894 N6: the Review import (Import with ID) applies the same layout
    rule as the batch, before any job starts."""
    RG = "3129a4a4-2c01-4376-ad01-8b10036a8663"

    def start(self, path, **extra):
        import backend.import_service as isvc
        with mock.patch.object(isvc, "_folder_import_in_slot", side_effect=AssertionError("job started")):
            return isvc.start_folder_import_with_id({"path": str(path), "mb_releasegroupid": self.RG, **extra})

    def test_whole_mixed_folder_is_refused_with_a_plain_reason(self):
        body, status = self.start(self.part3)
        self.assertEqual(status, 409, body)
        self.assertEqual(body["conflict"], "mixed_editions")
        self.assertIn("several editions or media", body["error"])
        self.assertIn("import its own folder", body["error"])
        self.assertEqual(len(body["edition_parts"]), 4)

    def test_ambiguous_disc_names_are_refused(self):
        _make(self.dl, "Mixed/CD1", 3)
        _make(self.dl, "Mixed/Disc 2", 3)
        body, status = self.start(self.dl / "Mixed")
        self.assertEqual((status, body.get("conflict")), (409, "ambiguous_layout"), body)


class MediumNamedRootTests(_PartIII):
    DL_NAME = "Tape 1"

    def test_a_medium_named_approved_root_is_never_a_unit(self):
        flac = _make(self.dl, "FLAC", 8)
        log = []
        found = [f for f in ai._ai_batch_find_audio_dirs(str(self.dl), log)
                 if Path(f) not in (self.part3, self.single)]
        self.assertEqual(found, [str(flac)])
        self.assertIsNone(ai._ai_batch_preimport_check(str(flac))[1])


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
        # N1: one row per import unit. Part III is ONE row and ONE Review
        # decision (was five rows, counted as five folders).
        self.assertEqual(body["audio_folders"], 2)
        self.assertEqual(body["edition_review_folders"], 1)
        rows = {r["path"]: r for r in body["folders"]}
        self.assertEqual(sorted(rows), [str(self.part3), str(self.single)])
        self.assertEqual((rows[str(self.part3)]["audio_files"], rows[str(self.part3)]["conflict"]), (33, "mixed_editions"))
        self.assertEqual(len(rows[str(self.part3)]["parts"]), 4)
        self.assertEqual(rows[str(self.single)]["audio_files"], 14)
        self.assertNotIn("edition_group", rows[str(self.single)])
        self.assertEqual(body["audio_files_left_in_place"], 0)

    def preview(self):
        client = APP.app.test_client()
        with mock.patch("routes_import.composite_workflows.list_distinct_item_paths", return_value=[]), \
                mock.patch("routes_import._load_pending_reviews", return_value=[]):
            body = client.post("/api/import/preflight", json={"path": str(self.dl)}).get_json()
        self.assertTrue(body.get("ok"), body)
        return body

    def test_preview_agrees_with_the_batch_for_every_layout(self):
        # #894 item 5: the preview uses the batch's own discovery.
        for name, (files, expected) in LAYOUTS.items():
            with self.subTest(layout=name):
                shutil.rmtree(self.dl)
                self.dl.mkdir()
                for rel, count in files.items():
                    _make(self.dl, rel, count)
                groups = {str(Path(g["path"]).relative_to(self.dl)).replace(os.sep, "/"): g["conflict"]
                          for g in self.preview()["edition_groups"]}
                self.assertEqual(groups, {k: v for k, v in expected.items() if v})

    def test_preview_marks_nested_medium_format_rows(self):
        shutil.rmtree(self.dl)
        self.dl.mkdir()
        _make(self.dl, "Nested/CD 01/FLAC", 10)
        _make(self.dl, "Nested/12'' Vinyl 01/FLAC", 6)
        body = self.preview()
        self.assertEqual([g["path"] for g in body["edition_groups"]], [str(self.dl / "Nested")])
        self.assertEqual(body["edition_review_folders"], 1)
        self.assertEqual([(r["path"], r["audio_files"], r["edition_group"]) for r in body["folders"]],
                         [(str(self.dl / "Nested"), 16, str(self.dl / "Nested"))])

    def test_preview_of_the_music_root_lists_library_albums_as_in_library(self):  # N1
        # The preview validates its own path (the library is allowed there);
        # it must not re-check it as a batch scan root and come back empty.
        a = _make(self.music, "Artist/Album One", 3)
        b = _make(self.music, "Artist/Album Two", 2)
        client = APP.app.test_client()
        with mock.patch("routes_import.composite_workflows.list_distinct_item_paths",
                        return_value=[str(a / "01 Song.flac"), str(b / "01 Song.flac")]), \
                mock.patch("routes_import._load_pending_reviews", return_value=[]):
            body = client.post("/api/import/preflight", json={"path": str(self.music)}).get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual([(r["path"], r["audio_files"], r["already_in_library"]) for r in body["folders"]],
                         [(str(a), 3, True), (str(b), 2, True)])
        self.assertEqual((body["audio_folders"], body["already_in_library_folders"]), (2, 2))

    def test_preview_in_library_folders_resolve_each_folder_once(self):  # perf/projected-reads
        # Library paths are resolved per folder, not per file: a "..", a
        # nested disc folder, a file outside the root and (where the OS
        # allows it) a symlinked file must give the same flags as before.
        a = _make(self.music, "Artist/Album One", 3)
        b = _make(self.music, "Artist/Album Two/CD 01", 2).parent
        _make(self.music, "Artist/Album Two/CD 02", 1)
        c = _make(self.music, "Artist/Album Three", 1)
        d = _make(self.music, "Artist/Album Four", 1)
        outside = _make(self.tmp, "elsewhere", 1)
        paths = [str(a / ".." / "Album One" / "02 Song.flac"), str(b / "CD 01" / "01 Song.flac"),
                 str(b / "CD 01" / "02 Song.flac"), str(outside / "01 Song.flac")]
        expected_d = False
        try:
            os.symlink(outside / "01 Song.flac", d / "linked.flac")
            # The link lives in Album Four but resolves outside the root.
            paths.append(str(d / "linked.flac"))
        except (OSError, NotImplementedError):
            pass
        client = APP.app.test_client()
        with mock.patch("routes_import.composite_workflows.list_distinct_item_paths", return_value=paths), \
                mock.patch("routes_import._load_pending_reviews", return_value=[]):
            body = client.post("/api/import/preflight", json={"path": str(self.music)}).get_json()
        self.assertTrue(body.get("ok"), body)
        flags = {r["path"]: r["already_in_library"] for r in body["folders"]}
        self.assertEqual(flags, {str(a): True, str(b): True, str(c): False, str(d): expected_d})

    def test_preview_counts_skip_hidden_files_and_report_left_in_place_audio(self):  # F4 / N1
        shutil.rmtree(self.dl)
        self.dl.mkdir()
        _make(self.dl, "Mac/CD1", 3)
        _make(self.dl, "Mac/CD2", 3)
        (self.dl / "Mac" / "._01 Song.flac").write_bytes(b"x")
        _make(self.dl, ".Trash/Old", 4)
        _make(self.dl, "", 2)  # loose in the approved root: never imported
        body = self.preview()
        self.assertEqual([(r["path"], r["audio_files"]) for r in body["folders"]], [(str(self.dl / "Mac"), 6)])
        self.assertEqual((body["audio_files"], body["audio_folders"], body["audio_files_left_in_place"]), (6, 1, 2))
        self.assertEqual(body["edition_review_folders"], 0)


class ReviewSuggestionTests(_PartIII):
    def test_track_count_of_a_subfolder_only_release(self):
        # #894 item 8: was 2N (folder_track_count + nested_audio_count).
        sides = self.dl / "Sides"
        _make(self.dl, "Sides/Side A", 5)
        _make(self.dl, "Sides/Side B", 5)
        self.assertEqual(ai._ai_batch_review_suggestion(str(sides), "no_candidates", {})["track_count"], 10)
        self.assertEqual(ai._ai_batch_review_suggestion(str(self.part3), "no_candidates", {})["track_count"], 33)

    def test_row_keeps_the_folder_metadata_when_the_candidate_disagrees(self):
        # #894 item 6: the candidate's names are shown beside the folder's own.
        identity = {"auto_import": {"eligible": False, "reasons": ["no_release_group_verified"]},
                    "candidates": [{"release_group_id": "rg-1", "representative_release_id": "rel-1",
                                    "evidence": {"preflight": {"release_artist": "Someone Else",
                                                               "release_title": "Other Album"}}}]}
        with mock.patch.object(ai, "_build_folder_evidence", return_value={
                "guessed_artist": "112", "guessed_album": "Part III", "guessed_year": "2001",
                "total_audio_count": 33}):
            s = ai._ai_batch_review_suggestion(str(self.part3), "no_candidates", identity)
        self.assertEqual((s["artist"], s["albumartist"], s["album"]), ("112", "112", "Part III"))
        self.assertEqual((s["candidate_artist"], s["candidate_album"]), ("Someone Else", "Other Album"))
        self.assertEqual(s["mb_releasegroupid"], "rg-1")


def _unreadable_walk(bad):
    """``os.walk`` that cannot list ``bad`` (as PermissionError would)."""
    real = os.walk

    def fake(top, *args, onerror=None, **kwargs):
        for dirpath, dirnames, filenames in real(top, *args, onerror=onerror, **kwargs):
            if Path(dirpath) == Path(bad):
                if onerror is not None:
                    onerror(PermissionError(13, "Permission denied", str(dirpath)))
                dirnames[:] = []
                continue
            yield dirpath, dirnames, filenames
    return fake


class UnreadableSiblingTests(_PartIII):
    """#894 QA B1: an unreadable sibling disc never splits the album."""

    def test_unreadable_sibling_disc_keeps_the_album_one_refused_unit(self):
        album = self.dl / "Album"
        _make(album, "Disc 1", 5)
        bad = _make(album, "Disc 2", 5)
        with mock.patch("os.walk", _unreadable_walk(bad)):
            found = [f for f in ai._ai_batch_find_audio_dirs(str(self.dl), [])
                     if Path(f) not in (self.part3, self.single)]
            self.assertEqual(found, [str(album)])  # was: Disc 1 alone
            _audio, refused = ai._ai_batch_preimport_check(str(album))
            self.assertEqual(refused["conflict"], "unverifiable_folder", refused)
            self.assertEqual(ii.folder_edition_layout(str(album))["conflict"], "unverifiable_folder")

    def test_unreadable_sibling_disc_in_a_root_refuses_the_readable_disc(self):
        # The parent is the approved root, so it cannot be the unit: the
        # readable disc is refused instead of being imported alone.
        disc1 = _make(self.dl, "Disc 1", 5)
        bad = _make(self.dl, "Disc 2", 5)
        with mock.patch("os.walk", _unreadable_walk(bad)):
            self.assertIn(str(disc1), ai._ai_batch_find_audio_dirs(str(self.dl), []))
            self.assertNotIn(str(bad), ai._ai_batch_find_audio_dirs(str(self.dl), []))
            _audio, refused = ai._ai_batch_preimport_check(str(disc1))
        self.assertEqual(refused["conflict"], "mixed_editions", refused)

    def test_unreadable_plain_subfolder_also_keeps_the_parent(self):
        album = self.dl / "Box"
        _make(album, "Part A", 5)
        bad = _make(album, "Part B", 5)
        with mock.patch("os.walk", _unreadable_walk(bad)):
            found = [f for f in ai._ai_batch_find_audio_dirs(str(self.dl), [])
                     if Path(f) not in (self.part3, self.single)]
        self.assertEqual(found, [str(album)])


class RootIdentityTests(ApprovedRootBoundaryTests):
    """#894 S1/S2: roots are compared by folder identity, not spelling."""

    def alias(self, mapping):
        """``os.stat`` of each key path answers as its value (another spelling
        of the same folder on a case-insensitive mount)."""
        real = os.stat

        def fake(path, *args, **kwargs):
            target = mapping.get(Path(os.fspath(path)))
            if isinstance(target, BaseException):
                if not kwargs.get("follow_symlinks", True):
                    return real(path, *args, **kwargs)  # lstat still works
                raise target
            return real(target if target is not None else path, *args, **kwargs)
        p = mock.patch("os.stat", fake)
        p.start()
        self.addCleanup(p.stop)

    def test_other_spelling_of_a_nested_root_is_refused(self):
        from backend.serializers import _resolve_import_review_source_path
        inner = self.nest_root("torrents")
        other = _make(self.dl, "Torrents2", 3)  # "Torrents" on a case-insensitive mount
        self.alias({other: inner})
        self.assertEqual(_resolve_import_review_source_path(str(other), expected_type="dir"),
                         (None, "Refusing to operate on an approved root."))
        self.assertNotIn(str(other), self.found())

    def test_other_spelling_of_a_folder_holding_a_root_is_never_a_unit(self):
        inner = self.nest_root("Box/Inbox")
        other = _make(self.dl, "BOX2", 2)
        self.alias({other: inner.parent})
        log = []
        self.assertNotIn(str(other), self.found(log))
        self.assertTrue(any("holds an approved root" in line for line in log), log)

    def test_a_root_that_cannot_be_checked_fails_closed(self):
        from backend.serializers import _resolve_import_review_source_path
        inner = self.nest_root("Box/Inbox")
        album = _make(self.dl, "Album", 3)
        self.alias({inner.parent: PermissionError(13, "Permission denied")})
        self.assertEqual(_resolve_import_review_source_path(str(album), expected_type="dir")[0], None)
        with self.assertRaises(ai.ScanRootUnreadable):  # #894 F6: reported, never 0 folders
            self.found()

    @unittest.skipIf(os.name == "nt", "Windows paths compare case-insensitively, like its filesystems")
    def test_case_distinct_roots_are_both_kept(self):  # S2
        from backend.serializers import _import_review_cleanup_roots
        a, b = self.dl / "Inbox", self.dl / "inbox"
        p = patch_app_family(APP, "TORRENT_SOURCE_ROOTS", [self.dl, a, b])
        p.start()
        self.addCleanup(p.stop)

        class _St:
            def __init__(self, ino):
                self.st_dev, self.st_ino = 1, ino
        real = os.stat
        idents = {str(a): _St(101), str(b): _St(102)}
        with mock.patch("os.stat", lambda path, *x, **k: idents.get(os.fspath(path)) or real(path, *x, **k)):
            roots = [str(r) for r in _import_review_cleanup_roots()]
        self.assertIn(str(a), roots)
        self.assertIn(str(b), roots)


class WalkSafetyTests(_PartIII):
    """#894 S3/S4: a walk is discarded if its top folder changed, and walks
    a request reaches are bounded."""

    def test_top_folder_swapped_during_the_walk_is_discarded(self):  # S3
        # #894 F6: the batch fails with a message, never "ok" with 0 folders.
        with mock.patch.object(ii, "_dir_identity", side_effect=[(1, 1), (1, 2)]), \
                self.assertRaises(ai.ScanRootUnreadable):
            ai._ai_batch_find_audio_dirs(str(self.dl), [])
        with mock.patch.object(ii, "_dir_identity", side_effect=[(1, 1), (1, 2)]):
            tree = ii.audio_tree(self.dl)
        self.assertEqual((dict(tree), tree.incomplete), ({}, True))

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_top_folder_that_is_a_link_is_not_walked(self):  # S3
        link = self.tmp / "link"
        try:
            os.symlink(self.dl, link, target_is_directory=True)
        except OSError:
            self.skipTest("cannot create symlinks here")
        tree = ii.audio_tree(link)
        self.assertEqual((dict(tree), tree.incomplete), ({}, True))

    def test_entry_cap_refuses_rather_than_guesses(self):  # S4
        with mock.patch.object(ii, "WALK_MAX_ENTRIES", 5):
            layout = ii.folder_edition_layout(str(self.single))  # 14 files
            self.assertEqual(layout["conflict"], "unverifiable_folder")
            self.assertEqual(ai._ai_batch_preimport_check(str(self.single))[1]["conflict"], "unverifiable_folder")
            body = self.preview()
        self.assertEqual((body["ok"], body.get("incomplete")), (False, True), body)
        self.assertIn("The preview stopped after", body["error"])
        self.assertIn("IMPORT_SCAN_MAX_ENTRIES", body["error"])
        self.assertGreater(body["covered_entries"], 5)

    def test_depth_cap(self):  # S4
        deep = _make(self.dl, "Deep/a/b/c/d", 2)
        with mock.patch.object(ii, "WALK_MAX_DEPTH", 2):
            self.assertEqual(ii.folder_edition_layout(str(self.dl / "Deep"))["conflict"], "unverifiable_folder")
        self.assertTrue(deep.exists())

    def test_response_lists_are_capped(self):  # S4
        for i in range(60):
            _make(self.dl, f"Wide/Album {i:02d}", 1)
        _make(self.dl, "Wide", 1)  # loose audio: Wide is one ambiguous unit
        body = self.preview()
        row = next(r for r in body["folders"] if r["path"] == str(self.dl / "Wide"))
        self.assertEqual((len(row["parts"]), row["parts_total"]), (50, 60))

    def preview(self):
        client = APP.app.test_client()
        with mock.patch("routes_import.composite_workflows.list_distinct_item_paths", return_value=[]), \
                mock.patch("routes_import._load_pending_reviews", return_value=[]):
            return client.post("/api/import/preflight", json={"path": str(self.dl)}).get_json()


class PreviewMatchesBatchTests(WalkSafetyTests):
    def test_recovery_carrier_folder_is_left_out_like_the_batch(self):  # N-e
        carrier = {"mb_releasegroupid": "rg-1", "existing_album_id": 7}
        with mock.patch("backend.recovery_carrier.load_for_folder",
                        side_effect=lambda f: carrier if Path(f) == self.single else None):
            body = self.preview()
            self.assertNotIn(str(self.single), ai._ai_batch_find_audio_dirs(str(self.dl), []))
        self.assertTrue(body["ok"], body)
        self.assertNotIn(str(self.single), [r["path"] for r in body["folders"]])

    def test_grouping_failure_is_an_error(self):  # N-f
        with mock.patch("routes_import._ai_batch_walk_units", side_effect=RuntimeError("boom")):
            body = self.preview()
        self.assertFalse(body["ok"], body)
        self.assertIn("Could not work out the album folders", body["error"])
        self.assertNotIn("boom", json.dumps(body))

    def test_each_unit_is_validated_once(self):  # N-d
        for i in range(5):
            _make(self.dl, f"Album {i}", 2)
        with mock.patch.object(ai, "_resolve_import_review_source_path",
                               wraps=ai._resolve_import_review_source_path) as resolve, \
                mock.patch.object(ai, "import_root_guard", wraps=ai.import_root_guard) as guard:
            found = ai._ai_batch_find_audio_dirs(str(self.dl), [])
        self.assertEqual(len(found), 7)
        self.assertEqual(resolve.call_count, 7)  # was 14: once in discovery, again per unit
        self.assertEqual(guard.call_count, 1)


class GuardEdgeTests(ReviewImportLayoutGuardTests):
    def test_folder_that_cannot_be_contained_is_refused(self):  # N-g
        import backend.import_service as isvc
        with mock.patch.object(isvc, "_contained_real_dir", return_value=None):
            body, status = self.start(self.single)
        self.assertEqual((status, body["conflict"]), (409, "unverifiable_folder"), body)

    def test_one_disc_of_a_mixed_folder_is_refused_in_stage_1(self):  # N-h
        album = self.dl / "Album"
        cd1 = _make(album, "CD1", 5)
        vinyl = _make(album, "Vinyl 1", 4)
        _audio, refused = ai._ai_batch_preimport_check(str(cd1))
        self.assertEqual(refused["conflict"], "mixed_editions", refused)
        self.assertIn(str(vinyl), refused["paths"])

    def test_one_disc_beside_non_audio_folders_is_fine(self):  # N-h
        album = self.dl / "Album"
        cd1 = _make(album, "CD1", 5)
        (album / "Scans").mkdir()
        (album / "Scans" / "front.jpg").write_bytes(b"x")
        _make(album, "CD2", 0)  # an empty disc folder holds no audio
        self.assertIsNone(ai._ai_batch_preimport_check(str(cd1))[1])


def _flac(path, **tags):
    """A genuine minimal FLAC carrying real Vorbis tags (as
    test_arch030_recid_position_veto writes them)."""
    import struct
    from mutagen.flac import FLAC
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | 44100
    streaminfo = (struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x00" * 16)
    with open(path, "wb") as fh:
        fh.write(b"fLaC" + bytes([0x80]) + len(streaminfo).to_bytes(3, "big") + streaminfo)
    fl = FLAC(str(path))
    for key, value in tags.items():
        if value:
            fl[key] = [str(value)]
    fl.save()
    return Path(path)


class TitledDiscTests(_PartIII):
    """#894 QA F2: titled disc folders are ONE album when their tags prove it,
    and go to Review with a reason when they do not."""
    RG = "3129a4a4-2c01-4376-ad01-8b10036a8663"

    def discs(self, names, album=lambda d: "Anthology", rg=lambda d: "", disc_tag=lambda d: d,
              tracks=3, parent="Anthology"):
        base = self.dl / parent
        for d, name in enumerate(names, 1):
            for t in range(1, tracks + 1):
                _flac(base / name / f"{t:02d}.flac", album=album(d), albumartist="Artist",
                      musicbrainz_releasegroupid=rg(d), discnumber=disc_tag(d), tracknumber=t)
        return base

    def conflict(self, folder):
        return (ai._ai_batch_preimport_check(str(folder))[1] or {}).get("conflict", "")

    def units(self):
        return {u["path"]: u["layout"].get("conflict", "") for u in ai._ai_batch_discover_units(str(self.dl))
                if Path(u["path"]) not in (self.part3, self.single)}

    def test_titled_discs_with_one_album_tag_import_as_one_album(self):
        for names in (["CD1 - Early Years", "CD2 - Greatest Hits"], ["Album (Disc 1)", "Album (Disc 2)"],
                      ["Disc 1 - Studio", "Disc 2 - Live"]):
            with self.subTest(names=names):
                shutil.rmtree(self.dl / "Anthology", ignore_errors=True)
                base = self.discs(names)
                self.assertEqual(self.units(), {str(base): ""})
                audio, refused = ai._ai_batch_preimport_check(str(base))
                self.assertIsNone(refused)
                self.assertEqual(len(audio), 6)

    def test_one_release_group_proves_the_set_too(self):
        base = self.discs(["CD1 - A", "CD2 - B"], album=lambda d: f"Title {d}", rg=lambda d: self.RG)
        self.assertEqual(self.conflict(base), "ambiguous_layout")  # two album titles disagree
        shutil.rmtree(base)
        base = self.discs(["CD1 - A", "CD2 - B"], album=lambda d: "", rg=lambda d: self.RG)
        self.assertEqual(self.conflict(base), "")

    def test_different_albums_go_to_review_with_a_reason(self):  # "Cd 2 Remixes" + "Cd 3 Remixes"
        base = self.discs(["Cd 2 Remixes", "Cd 3 Remixes"], album=lambda d: f"Remixes Vol {d}",
                          disc_tag=lambda d: d + 1)
        self.assertEqual(self.units(), {str(base): "ambiguous_layout"})
        _audio, refused = ai._ai_batch_preimport_check(str(base))
        self.assertEqual(refused["conflict"], "ambiguous_layout")
        self.assertIn("different albums", refused["reason"])

    def test_untagged_titled_discs_are_not_proven(self):
        base = self.dl / "Untagged"
        _make(base, "CD1 - Early Years", 3)
        _make(base, "CD2 - Greatest Hits", 3)
        _audio, refused = ai._ai_batch_preimport_check(str(base))
        self.assertEqual(refused["conflict"], "ambiguous_layout")
        self.assertIn("has no disc number", refused["reason"])  # B-1: a titled name is no proof

    def test_disc_tag_must_match_the_folder(self):
        base = self.discs(["CD1 - A", "CD2 - B"], disc_tag=lambda d: 1)
        self.assertEqual(self.conflict(base), "ambiguous_layout")

    def test_duplicate_positions_are_refused(self):
        base = self.discs(["CD1", "CD2"], disc_tag=lambda d: "")
        _flac(base / "CD1" / "99.flac", album="Anthology", albumartist="Artist", tracknumber=2)
        self.assertEqual(self.conflict(base), "ambiguous_layout")

    def test_plain_disc_names_with_disagreeing_tags_go_to_review(self):
        base = self.discs(["CD1", "CD2"], album=lambda d: f"Other {d}")
        self.assertEqual(self.conflict(base), "ambiguous_layout")

    def test_same_disc_twice_is_refused(self):  # CD1 + "CD1 (Bonus)"
        base = self.discs(["CD1", "CD1 (Bonus)"], disc_tag=lambda d: "")
        _audio, refused = ai._ai_batch_preimport_check(str(base))
        self.assertEqual(refused["conflict"], "ambiguous_layout")
        self.assertIn("same disc", refused["reason"])

    def test_import_with_id_on_a_verified_titled_set_starts(self):
        import backend.import_service as isvc
        base = self.discs(["CD1 - Early Years", "CD2 - Greatest Hits"])
        with mock.patch.object(isvc, "_folder_import_in_slot", return_value=({"ok": True}, 202)) as slot:
            body, status = isvc.start_folder_import_with_id({"path": str(base), "mb_releasegroupid": self.RG})
        self.assertTrue(slot.called, (status, body))

    @unittest.skipUnless(importlib.util.find_spec("beets"), "needs beets==2.14.1")
    def test_real_beets_makes_one_album_of_a_verified_titled_set(self):
        base = self.discs(["CD1 - Early Years", "CD2 - Greatest Hits"])
        self.assertIsNone(ai._ai_batch_preimport_check(str(base))[1])
        proc = subprocess.run([sys.executable, str(ROOT / "tests" / "fixtures" / "embedded_layout" / "groups.py"),
                               json.dumps([str(base)])], capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        self.assertEqual(len(json.loads(proc.stdout.strip().splitlines()[-1])[str(base)]), 1)


class OneDiscImportWithIdTests(_PartIII):
    """#894 QA F4: Import with ID on one disc while its other discs sit
    beside it never starts a job that splits the release."""
    RG = ReviewImportLayoutGuardTests.RG

    def start_no_job(self, path):
        import backend.import_service as isvc
        with mock.patch.object(isvc, "_folder_import_in_slot", side_effect=AssertionError("job started")):
            return isvc.start_folder_import_with_id({"path": str(path), "mb_releasegroupid": self.RG})

    def test_verified_set_names_the_album_folder(self):
        album = self.dl / "Album"
        cd1 = _make(album, "CD1", 5)
        _make(album, "CD2", 5)
        body, status = self.start_no_job(cd1)
        self.assertEqual((status, body["conflict"], body["unit_path"]), (409, "multi_disc_part", str(album)))
        self.assertIn("Import the album folder Album", body["error"])

    def test_ambiguous_parent_stays_in_review(self):
        album = self.dl / "Album"
        cd1 = _make(album, "CD1", 5)
        _make(album, "Vinyl 1", 4)
        body, status = self.start_no_job(cd1)
        self.assertEqual((status, body["conflict"]), (409, "mixed_editions"), body)
        self.assertNotIn("unit_path", body)
        self.assertIn("kept in Review", body["error"])

    def test_lone_disc_still_imports(self):
        import backend.import_service as isvc
        cd1 = _make(self.dl / "Solo", "CD1", 5)
        with mock.patch.object(isvc, "_folder_import_in_slot", return_value=({"ok": True}, 202)) as slot:
            isvc.start_folder_import_with_id({"path": str(cd1), "mb_releasegroupid": self.RG})
        self.assertTrue(slot.called)


class RoundThreeSafetyTests(_PartIII):
    preview = WalkSafetyTests.preview

    def test_sibling_scan_is_linear(self):  # #894 QA F3 / security F1
        n = 60
        for i in range(1, n + 1):
            _make(self.dl, f"CD{i}", 1)  # discs loose in the root: each is a unit
        real = os.walk
        calls = []

        def counting(top, *a, **k):
            calls.append(top)
            return real(top, *a, **k)
        with mock.patch("os.walk", counting):
            found = ai._ai_batch_find_audio_dirs(str(self.dl), [])
        self.assertEqual(len([f for f in found if Path(f).name.startswith("CD")]), n)
        self.assertLess(len(calls), 3 * n, len(calls))  # was n * (n - 1) sibling walks

    def test_guard_refuses_an_uncontained_path(self):  # security F2
        from backend.serializers import import_root_guard, root_guard_refusal
        self.assertEqual(root_guard_refusal(self.tmp / "elsewhere", import_root_guard()),
                         "Source path is outside the allowed roots.")

    def test_unlistable_top_folder_is_unverifiable(self):  # security F4 / QA F6
        album = _make(self.dl, "Album", 3)
        with mock.patch("os.walk", _unreadable_walk(album)):
            layout = ii.folder_edition_layout(str(album))
            self.assertEqual(layout["conflict"], "unverifiable_folder")
        with mock.patch("os.walk", _unreadable_walk(self.dl)):
            with self.assertRaises(ai.ScanRootUnreadable):  # never ok:true with 0 folders
                ai._ai_batch_find_audio_dirs(str(self.dl), [])
            body = self.preview()
        self.assertEqual((body["ok"], body.get("incomplete")), (False, True), body)

    def test_scan_limits_come_from_the_environment(self):  # QA F1
        self.assertEqual(ii._env_number("300000", 250000, 1000), 300000)
        self.assertEqual(ii._env_number("nonsense", 250000, 1000), 250000)
        self.assertEqual(ii._env_number("5", 250000, 1000), 250000)

    def test_root_larger_than_25k_entries_reaches_import_all(self):  # QA F1
        for a in range(3600):  # 3600 folders + 21600 files: about 25.2k entries
            _make(self.dl, f"Album {a:04d}", 6)
        started = time.monotonic()
        body = self.preview()
        print(f"preview of about 25.2k entries: {time.monotonic() - started:.1f}s", file=sys.stderr)
        self.assertTrue(body["ok"], body.get("error"))
        self.assertGreater(body["audio_folders"] - body["already_in_library_folders"], 3600)


class RoundFourTests(_PartIII):
    """#894 security re-check N1-N5."""

    def disc_set(self, tags=None):
        base = self.dl / "Set"
        for d in (1, 2):
            for t in (1, 2):
                _flac(base / f"CD{d} - Part" / f"{t:02d}.flac", album="Set", albumartist="Artist",
                      discnumber=d, tracknumber=t, **(tags or {}))
        return base, ii.folder_edition_layout  # verified via Stage 1's check

    def layout(self, base):
        return {"disc_numbers": {"CD1 - Part": 1, "CD2 - Part": 2}, "verify": "evidence"}

    def test_sibling_groups_are_computed_once_per_parent(self):  # N1
        for a in range(3000):
            _make(self.dl, f"Album {a:04d}", 1)
        real = ii.beets_merge_groups
        calls = []

        def counting(names, *a, **k):
            calls.append(len(names))
            return real(names, *a, **k)
        started = time.monotonic()
        with mock.patch.object(ii, "beets_merge_groups", counting):
            found = ai._ai_batch_find_audio_dirs(str(self.dl), [])
        print(f"discovery of 3000 sibling albums: {time.monotonic() - started:.1f}s", file=sys.stderr)
        self.assertGreaterEqual(len(found), 3000)
        self.assertLessEqual(sum(1 for n in calls if n >= 3000), 1, "groups rebuilt per sibling")

    def test_untrusted_numbers_never_crash(self):  # N2
        for bad in ("\u00b2", "9" * 5000, "-1", "1e3", "\u0663"):
            self.assertEqual(ii._tag_int(bad), 0, bad)
        self.assertEqual(ii._tag_int("3/12"), 3)
        base, _ = self.disc_set()
        with mock.patch.object(ii, "_read_file_media_tags", return_value={"disc": "\u00b2", "track": "9" * 5000,
                                                                            "album": "Set"}):
            # Parsed as "no disc number" (never a crash), which a titled set must have (B-1).
            self.assertIn("has no disc number", ii.verify_disc_set(base, self.layout(base)))
        with mock.patch.object(ii, "_read_file_media_tags", side_effect=ValueError("bad tag")):
            reason = ii.verify_disc_set(base, self.layout(base))
            self.assertIn("could not be read", reason)
            _audio, refused = ai._ai_batch_preimport_check(str(base))  # Review, not a crash
            self.assertEqual(refused["conflict"], "ambiguous_layout")
            self.assertTrue(any(u["path"] == str(base) and u["layout"]["conflict"] == "ambiguous_layout"
                                for u in ai._ai_batch_discover_units(str(self.dl))))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs POSIX FIFOs")
    def test_fifo_is_never_opened(self):  # N3
        base, _ = self.disc_set()
        os.mkfifo(base / "CD2 - Part" / "03.flac")
        self.assertIn("not a regular file", ii.verify_disc_set(base, self.layout(base)))

    def test_tag_reads_are_bounded(self):  # N4
        base, _ = self.disc_set()
        budget = ii.WalkBudget()
        budget.entries = 2
        self.assertIn("too many files", ii.verify_disc_set(base, self.layout(base), budget))
        self.assertTrue(budget.incomplete)

    def test_non_finite_limits_fall_back(self):  # N5
        for bad in ("inf", "-inf", "nan", "infinity"):
            self.assertEqual(ii._env_number(bad, 250000, 1000), 250000, bad)


class WrongMergeTests(_PartIII):
    """#894 QA B-1 / N-1: a disc set is one album only on disc-tag proof;
    shared album text alone never merges two editions or two artists."""

    def disc(self, base, name, n=3, start=1, **tags):
        for t in range(start, start + n):
            _flac(base / name / f"{t:02d}.flac", tracknumber=t, title=f"Song {t}", **tags)

    def check(self, build):
        base = self.dl / "Set"
        build(base)
        units = {u["path"]: u["layout"].get("conflict", "") for u in ai._ai_batch_discover_units(str(self.dl))
                 if Path(u["path"]) not in (self.part3, self.single)}
        stage1 = (ai._ai_batch_preimport_check(str(base))[1] or {}).get("conflict", "")
        self.assertEqual(units.get(str(base)), stage1, units)
        return stage1

    def import_with_id(self, base):
        import backend.import_service as isvc
        with mock.patch.object(isvc, "_folder_import_in_slot", return_value=({"ok": True}, 202)) as slot:
            body, status = isvc.start_folder_import_with_id(
                {"path": str(base), "mb_releasegroupid": TitledDiscTests.RG})
        return status, slot.called

    def test_two_editions_without_disc_tags_go_to_review(self):  # B-1 (a)
        self.assertEqual(self.check(lambda b: (self.disc(b, "CD1 - Original", album="X", albumartist="A"),
                                               self.disc(b, "CD2 - Remastered", album="X", albumartist="A"))),
                         "ambiguous_layout")
        self.assertEqual(self.import_with_id(self.dl / "Set"), (409, False))

    def test_two_artists_with_one_title_go_to_review(self):  # B-1 (b)
        self.assertEqual(self.check(lambda b: (self.disc(b, "CD1 - Queen", album="Greatest Hits", artist="Queen"),
                                               self.disc(b, "CD2 - ABBA", album="Greatest Hits", artist="ABBA"))),
                         "ambiguous_layout")
        self.assertEqual(self.import_with_id(self.dl / "Set"), (409, False))

    def test_plain_discs_repeating_songs_without_disc_tags_go_to_review(self):
        self.assertEqual(self.check(lambda b: (self.disc(b, "CD1", album="X"), self.disc(b, "CD2", album="X"))),
                         "ambiguous_layout")

    def test_proven_sets_still_import_as_one_album(self):
        cases = {
            "titled_good": lambda b: (
                self.disc(b, "CD1 - Early Years", album="Anthology", albumartist="A", discnumber=1),
                self.disc(b, "CD2 - Greatest Hits", album="Anthology", albumartist="A", discnumber=2, start=4)),
            "n_of_m": lambda b: (self.disc(b, "CD1 - Early Years", album="Anthology", discnumber="1/2"),
                                 self.disc(b, "CD2 - Greatest Hits", album="Anthology", discnumber="2/2", start=4)),
            "same_track_numbers_with_disc_tags": lambda b: (
                self.disc(b, "CD1 - A", album="Anthology", discnumber=1),
                [_flac(b / "CD2 - B" / f"{t:02d}.flac", tracknumber=t, title=f"Other {t}", album="Anthology",
                       discnumber=2) for t in (1, 2, 3)]),
            "box_titled_10": lambda b: [self.disc(b, f"Disc {i} - Part {i}", album="Box", discnumber=i, n=2,
                                                  start=2 * i) for i in range(1, 11)],
            "the_wall_disc_n": lambda b: (self.disc(b, "CD1", album="The Wall (Disc 1)", albumartist="PF", discnumber=1),
                                          self.disc(b, "CD2", album="The Wall (Disc 2)", albumartist="PF",
                                                    discnumber=2, start=4)),
            "the_wall_no_disc_tags": lambda b: (self.disc(b, "CD1", album="The Wall [CD 1]", albumartist="PF"),
                                                [_flac(b / "CD2" / f"{t:02d}.flac", tracknumber=t, title=f"Side {t}",
                                                       album="The Wall [CD 2]", albumartist="PF")
                                                 for t in (1, 2)]),
        }
        for name, build in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.dl / "Set", ignore_errors=True)
                self.assertEqual(self.check(build), "")

    def test_album_disc_suffix_is_ignored(self):  # N-1
        for title in ("The Wall (Disc 1)", "The Wall [CD 2]", "The Wall - Disc 2 of 2", "the wall"):
            self.assertEqual(ii._album_key(title), "the wall", title)
        self.assertEqual(ii._album_key("CD 100 Hits"), "cd 100 hits")
        self.assertEqual(self.check(lambda b: (self.disc(b, "CD1", album="Wall (Disc 1)", discnumber=1),
                                               self.disc(b, "CD2", album="Hall (Disc 2)", discnumber=2, start=4))),
                         "ambiguous_layout")

    @unittest.skipUnless(importlib.util.find_spec("beets"), "needs beets==2.14.1")
    def test_real_beets_still_one_album_for_a_proven_titled_set(self):
        base = self.dl / "Set"
        self.disc(base, "CD1 - Original", album="X", albumartist="A", discnumber=1)
        self.disc(base, "CD2 - Bonus", album="X", albumartist="A", discnumber=2, start=4)
        self.assertEqual(self.check(lambda b: None), "")
        proc = subprocess.run([sys.executable, str(ROOT / "tests" / "fixtures" / "embedded_layout" / "groups.py"),
                               json.dumps([str(base)])], capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        self.assertEqual(len(json.loads(proc.stdout.strip().splitlines()[-1])[str(base)]), 1)


if __name__ == "__main__":
    unittest.main()
