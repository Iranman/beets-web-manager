"""Regression tests for the v0.20.0 train CodeQL fixes.

* py/polynomial-redos: _FEAT_CREDIT_RE and the title-qualifier scanner must
  give exactly what the former regexes gave (identity safety: a version
  marker must never be lost), in linear time.
* py/path-injection: a relative playlist item path is still contained under
  MUSIC_ROOT after symlink resolution.
"""
import os
import random
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import backend.plex_service as plex_service
from backend.matching import recording

# The pre-fix patterns, kept verbatim as the differential oracle.
_OLD_FEAT_RE = re.compile(
    r"(?:\b(?:feat|ft|featuring)\b\.?|(?<=[(\[])\s*with\b)(?:(?!\s[-\u2013\u2014]\s)[^()\[\]])*")
_OLD_QUALIFIER_RE = re.compile(r"[(\[{]([^)\]}]*)[)\]}]|\s-\s(.*)$")

TITLES = [
    "", "Song", "Live Forever", "Song (Live)", "Song (Live (2001))", "Song [Remix]",
    "Song {Demo}", "Song - Live", "Song - Radio Edit", "Song (feat. Clean Bandit)",
    "Song (with Live Crew)", "Song [with Live Crew] (Live)", "Song ( with x - Live)",
    "Song feat. X - Acoustic Version", "Song (Original Mix)", "Song (Single Version)",
    "Single Ladies", "Song (Instrumental) - Remastered 2011", "Song (Clean)",
    "Album (Explicit)", "Album (Deluxe Edition)", "Song (Live", "Song Live)",
    "Song (a) (b) [live] {remix}", "A - B - C - live", "Song -Live", "Song - ",
    "Song\t-\tLive", "Song - Live\n", "Song - Live\nmore", "Song (Live\n2001)",
    "Song ft. A (Remix) - Edit", "Song (A Cappella)", "Song (Acapella)",
    "Song (Karaoke Version)", "Song (Re-Recorded)", "Song (Taylor's Version)",
    "Song – Live", "Song (Live)) (Remix", "((((Live)", "Song [feat. A] - Demo",
]


def _old_texts(title):
    return [" ".join(g for g in m.groups() if g) for m in _OLD_QUALIFIER_RE.finditer(title or "")]


def _old_version_markers(title):
    with mock.patch.object(recording, "_FEAT_CREDIT_RE", _OLD_FEAT_RE):
        return recording.version_markers(title)


def _fuzz(n=4000, seed=969):
    rng = random.Random(seed)
    alphabet = ["(", ")", "[", "]", "{", "}", " ", " - ", "-", "\n", "\t", "\u2013",
                "live", "remix", "with ", "feat. ", "ft", "demo", "a", "Song", "edit",
                "version", "single", "original mix", "clean", "acapella", "x"]
    return ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 14))) for _ in range(n)]


class QualifierDifferentialTests(unittest.TestCase):
    def test_qualifier_texts_equal_old_regex(self):
        for title in TITLES + _fuzz():
            self.assertEqual(recording._qualifier_texts(title), _old_texts(title), repr(title))

    def test_version_markers_equal_old_regex(self):
        for title in TITLES + _fuzz():
            self.assertEqual(recording.version_markers(title), _old_version_markers(title), repr(title))

    def test_recording_and_release_group_markers_unchanged(self):
        def old_rec(title):
            with mock.patch.object(recording, "_qualifier_texts", _old_texts), \
                    mock.patch.object(recording, "_FEAT_CREDIT_RE", _OLD_FEAT_RE):
                return recording.recording_version_markers(title, "", ())

        def old_rg(title):
            with mock.patch.object(recording, "_qualifier_texts", _old_texts):
                return recording.release_group_title_markers([title])

        for title in TITLES + _fuzz():
            self.assertEqual(recording.recording_version_markers(title, "", ()), old_rec(title), repr(title))
            self.assertEqual(recording.release_group_title_markers([title]), old_rg(title), repr(title))

    def test_nested_bracket_keeps_live_marker(self):
        self.assertEqual(recording._qualifier_texts("Song (Live (2001))"), ["Live (2001"])
        self.assertIn("live", recording.recording_version_markers("Song (Live (2001))"))

    def test_pathological_inputs_are_linear(self):
        n = 200_000
        for title in ("(" * n, " - a" * n, " " * n + "x", "(" + " " * n, "( with" * n):
            start = time.perf_counter()
            recording.recording_version_markers(title)
            recording.release_group_title_markers([title])
            self.assertLess(time.perf_counter() - start, 2.0, repr(title[:12]))


class PlaylistRelativePathContainmentTests(unittest.TestCase):
    def setUp(self):
        plex_service._playlist_roots_cache[0] = None
        self.addCleanup(plex_service._playlist_roots_cache.__setitem__, 0, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.music, self.other = base / "music", base / "elsewhere"
        (self.music / "A").mkdir(parents=True)
        self.other.mkdir()
        (self.music / "A" / "ok.flac").write_bytes(b"x")
        (self.other / "secret.flac").write_bytes(b"x")
        for p in (mock.patch.object(plex_service, "MUSIC_ROOT", self.music),
                  mock.patch.object(plex_service, "DOWNLOADS_ALLOWED_ROOTS", []),
                  mock.patch.object(plex_service, "PLAYLIST_DOWNLOAD_ALLOWED_ROOTS", []),
                  mock.patch.object(plex_service, "PLAYLIST_PATH_ROOT_ALIASES", [])):
            p.start()
            self.addCleanup(p.stop)

    def test_relative_paths(self):
        unresolved = plex_service._PLAYLIST_UNRESOLVED_PATH
        resolve = plex_service._playlist_resolve_item_path
        self.assertEqual(resolve("A/ok.flac"), self.music / "A/ok.flac")
        self.assertEqual(resolve("A/missing.flac"), self.music / "A/missing.flac")
        self.assertEqual(resolve("../elsewhere/secret.flac"), unresolved)
        self.assertEqual(resolve("A/../../elsewhere/secret.flac"), unresolved)

    def test_relative_symlink_escape_is_refused(self):
        try:
            os.symlink(self.other, self.music / "A" / "out", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.assertEqual(plex_service._playlist_resolve_item_path("A/out/secret.flac"),
                         plex_service._PLAYLIST_UNRESOLVED_PATH)


if __name__ == "__main__":
    unittest.main()
