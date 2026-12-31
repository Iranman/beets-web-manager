"""Canonical artist-folder resolver (ADR 0008). Synthetic MusicBrainz data only."""
import io
import json
import re
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import app as app_module  # noqa: F401  -- loads the module family in order
import backend.canonical_artist as ca
import backend.provider_boundary as pb

CHAINZ = "a9a3a4e0-0000-4000-8000-000000000001"      # synthetic MBIDs
LUDACRIS = "a9a3a4e0-0000-4000-8000-000000000002"
BACH = "a9a3a4e0-0000-4000-8000-000000000003"
HEWITT = "a9a3a4e0-0000-4000-8000-000000000004"
NIRVANA_US = "a9a3a4e0-0000-4000-8000-000000000005"
NIRVANA_UK = "a9a3a4e0-0000-4000-8000-000000000006"
REM = "a9a3a4e0-0000-4000-8000-000000000007"

MB = {
    CHAINZ: {"id": CHAINZ, "name": "2 Chainz"},
    LUDACRIS: {"id": LUDACRIS, "name": "Ludacris"},
    BACH: {"id": BACH, "name": "Johann Sebastian Bach"},
    HEWITT: {"id": HEWITT, "name": "Angela Hewitt"},
    NIRVANA_US: {"id": NIRVANA_US, "name": "Nirvana", "disambiguation": "US grunge"},
    NIRVANA_UK: {"id": NIRVANA_UK, "name": "Nirvana", "disambiguation": "UK 60s"},
    REM: {"id": REM, "name": "R.E.M."},
}


def fake_fetch(mbid):
    if mbid not in MB:
        raise pb.ProviderError(pb.ProviderOutcome.REJECTED, "HTTP 404", status_code=404)
    return dict(MB[mbid])


class ResolverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache_path = Path(tmp.name) / ca.CACHE_FILENAME
        self.cache = ca.ArtistNameCache(self.cache_path)
        patcher = mock.patch.object(ca, "_fetch_artist", side_effect=fake_fetch)
        self.fetch = patcher.start()
        self.addCleanup(patcher.stop)

    def resolve(self, *args, **kw):
        return ca.resolve(*args, cache=self.cache, **kw)

    def test_alias_credit_uses_current_mb_name(self):
        r = self.resolve([CHAINZ], "Tity Boi")
        self.assertEqual(r, ca.Resolved(CHAINZ, "2 Chainz", f"2 Chainz ({CHAINZ})", "musicbrainz"))

    def test_feat_and_ampersand_credits_go_to_first_artist(self):
        for credit in ("2 Chainz feat. Ludacris", "2 Chainz & Ludacris", "2 Chainz x Ludacris"):
            r = self.resolve(f"{CHAINZ};{LUDACRIS}", credit)
            self.assertEqual(r.folder_name, f"2 Chainz ({CHAINZ})", credit)

    def test_genuine_collaboration_order_decides(self):
        self.assertEqual(self.resolve([LUDACRIS, CHAINZ], "Ludacris & 2 Chainz").mbid, LUDACRIS)

    def test_composer_first_credit_goes_to_composer(self):
        r = self.resolve(f"{BACH}\0{HEWITT}", "Johann Sebastian Bach; Angela Hewitt")
        self.assertEqual(r.folder_name, f"Johann Sebastian Bach ({BACH})")

    def test_same_display_name_different_mbids_never_share_a_folder(self):
        a = self.resolve([NIRVANA_US], "Nirvana")
        b = self.resolve([NIRVANA_UK], "Nirvana")
        self.assertNotEqual(a.folder_name, b.folder_name)
        groups, _ = ca.group_folders_by_mbid([a.folder_name, b.folder_name])
        self.assertEqual(len(groups), 2)

    def test_missing_mbid_is_review_never_credit_folder(self):
        r = self.resolve([], "2 Chainz feat. Ludacris")
        self.assertEqual(r.reason, ca.MISSING_MBID)
        self.assertFalse(r.retryable)
        self.fetch.assert_not_called()

    def test_blank_first_credit_never_falls_to_second_artist(self):
        self.resolve([CHAINZ], "")   # both artists cached: only the blank decides
        self.resolve([LUDACRIS], "")
        for value in (["", LUDACRIS], "\0" + LUDACRIS, ";" + LUDACRIS, [None, LUDACRIS], [" ", LUDACRIS]):
            r = self.resolve(value, "2 Chainz & Ludacris")
            self.assertIsInstance(r, ca.NeedsReview, repr(value))
            self.assertEqual(r.reason, ca.MISSING_MBID, repr(value))

    def test_blank_later_credit_is_invalid(self):
        for value in ([CHAINZ, ""], CHAINZ + "\0", CHAINZ + ";;" + LUDACRIS, [CHAINZ, None, LUDACRIS]):
            self.assertEqual(self.resolve(value, "x").reason, ca.INVALID_MBID, repr(value))

    def test_blank_first_credit_does_not_fall_through_to_single_field(self):
        r = self.resolve(["", LUDACRIS], "x", mb_albumartistid=CHAINZ)
        self.assertEqual(r.reason, ca.MISSING_MBID)
        self.assertEqual(self.resolve(["", ""], "x", mb_albumartistid=CHAINZ).mbid, CHAINZ)   # wholly empty

    def test_invalid_mbid_is_review(self):
        self.assertEqual(self.resolve(f"{CHAINZ};not-an-mbid", "x").reason, ca.INVALID_MBID)

    def test_conflicting_single_and_multi_mbid_fields(self):
        r = self.resolve([CHAINZ, LUDACRIS], "2 Chainz", mb_albumartistid=LUDACRIS)
        self.assertEqual(r.reason, ca.CONFLICTING_MBIDS)
        self.assertEqual(self.resolve([CHAINZ], "2 Chainz", mb_albumartistid=CHAINZ).mbid, CHAINZ)

    def test_single_field_alone_is_enough(self):
        self.assertEqual(self.resolve("", "2 Chainz", mb_albumartistid=CHAINZ).mbid, CHAINZ)

    def test_album_in_other_artists_folder_is_conflict(self):
        r = self.resolve([CHAINZ], "2 Chainz", folder_mbid=LUDACRIS)
        self.assertEqual(r.reason, ca.FOLDER_MBID_CONFLICT)
        self.assertEqual(self.resolve([CHAINZ], "2 Chainz", folder_mbid=CHAINZ).mbid, CHAINZ)

    def test_unknown_mbid_is_review(self):
        r = self.resolve(["a9a3a4e0-0000-4000-8000-0000000000ff"], "Ghost")
        self.assertEqual(r.reason, ca.MBID_NOT_FOUND)

    def test_merged_mbid_redirect_is_review(self):
        with mock.patch.dict(MB, {CHAINZ: {"id": LUDACRIS, "name": "Ludacris"}}):
            r = self.resolve([CHAINZ], "2 Chainz")
        self.assertEqual((r.reason, r.detail["redirected_to"]), (ca.MBID_REDIRECTED, LUDACRIS))

    def test_mb_rename_picked_up_on_refresh_and_cached(self):
        self.assertEqual(self.resolve([CHAINZ], "").canonical_name, "2 Chainz")
        with mock.patch.dict(MB, {CHAINZ: {"id": CHAINZ, "name": "Two Chainz"}}):
            self.assertEqual(self.resolve([CHAINZ], "").canonical_name, "2 Chainz")   # cached
            r = self.resolve([CHAINZ], "", refresh=True)
        self.assertEqual((r.folder_name, r.source), (f"Two Chainz ({CHAINZ})", "musicbrainz"))
        self.assertEqual(ca.ArtistNameCache(self.cache_path).get(CHAINZ)["name"], "Two Chainz")

    def test_cache_hit_does_not_ask_twice_and_persists(self):
        self.resolve([CHAINZ], "")
        r = ca.resolve([CHAINZ], "", cache=ca.ArtistNameCache(self.cache_path))   # fresh process
        self.assertEqual(r.source, "cache")
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(json.loads(self.cache_path.read_text("utf-8"))["version"], ca.CACHE_VERSION)

    def test_unwritable_cache_keeps_the_verified_name(self):
        with mock.patch.object(ca, "atomic_write_json", side_effect=PermissionError("/web-manager-data")), \
                self.assertLogs("backend.canonical_artist", "WARNING") as logs:
            r = self.resolve([CHAINZ], "2 Chainz")
            again = self.resolve([CHAINZ], "2 Chainz")
        self.assertEqual(r.folder_name, f"2 Chainz ({CHAINZ})")
        self.assertEqual((again.source, self.fetch.call_count), ("cache", 1))  # kept in memory
        self.assertNotIn("/web-manager-data", "".join(logs.output))  # file name only

    def test_provider_failures_are_review_and_never_cached(self):
        for outcome, reason in ((pb.ProviderOutcome.UNAVAILABLE, ca.PROVIDER_UNAVAILABLE),
                                (pb.ProviderOutcome.RATE_LIMITED, ca.PROVIDER_RATE_LIMITED),
                                (pb.ProviderOutcome.TRANSIENT_ERROR, ca.PROVIDER_UNAVAILABLE)):
            self.fetch.side_effect = pb.ProviderError(outcome, "down")
            r = self.resolve([CHAINZ], "2 Chainz")
            self.assertEqual(r.reason, reason)
            self.assertTrue(r.retryable)
        self.assertIsNone(self.cache.get(CHAINZ))
        self.assertFalse(self.cache_path.exists())

    def test_failed_refresh_is_review_not_stale_name(self):
        self.resolve([CHAINZ], "")
        self.fetch.side_effect = pb.ProviderError(pb.ProviderOutcome.UNAVAILABLE, "down")
        self.assertEqual(self.resolve([CHAINZ], "", refresh=True).reason, ca.PROVIDER_UNAVAILABLE)

    def test_beets_sanitising_applies_to_whole_component(self):
        self.assertEqual(self.resolve([REM], "").folder_name, f"R.E.M. ({REM})")
        self.assertEqual(ca.folder_name("AC/DC: Live?", CHAINZ), f"AC_DC_ Live_ ({CHAINZ})")
        self.assertEqual(ca.folder_name(".hack", CHAINZ), f"_hack ({CHAINZ})")
        self.assertEqual(ca.folder_name("-x", CHAINZ), f"_x ({CHAINZ})")


    def test_truncation_that_cuts_the_mbid_is_review(self):
        r = self.resolve([CHAINZ], "", max_length=30)
        self.assertEqual(r.reason, ca.FOLDER_NAME_TOO_LONG)

    def test_beets_path_options_pass_through(self):
        r = self.resolve([CHAINZ], "", asciify=True, max_length=255)
        self.assertEqual(r.folder_name, f"2 Chainz ({CHAINZ})")


    def test_cache_only_never_asks_musicbrainz(self):
        r = self.resolve([CHAINZ], "2 Chainz", cache_only=True)
        self.assertEqual(r.reason, ca.NOT_CACHED)
        self.assertTrue(r.retryable)
        self.fetch.assert_not_called()
        self.resolve([CHAINZ], "")
        self.assertEqual(self.resolve([CHAINZ], "", cache_only=True).source, "cache")
        with self.assertRaises(ValueError):
            self.resolve([CHAINZ], "", cache_only=True, refresh=True)


class ImportIsolationTests(unittest.TestCase):
    """The $canonical_artist path field imports this module inside `beet`."""

    def test_import_has_no_side_effects(self):
        import os
        import subprocess
        import sys
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = ("import sys, threading; sys.path.insert(0, sys.argv[1]); import backend.canonical_artist; "
                "bad = sorted(m for m in sys.modules if m in ('app', 'flask', 'job_engine', 'beets', 'beets.library') "
                "or m == 'backend.app_runtime' or m.endswith('_service')); "
                "print(repr((bad, threading.active_count())))")
        env = {k: v for k, v in os.environ.items() if k != "WEB_MANAGER_DATA_DIR"}
        out = subprocess.run([sys.executable, "-I", "-c", code, root], capture_output=True, text=True,
                             env=env, timeout=60, check=True).stdout.strip().splitlines()[-1]
        self.assertEqual(out, repr(([], 1)))

    def test_local_primitives_match_app_runtime(self):
        from backend import app_runtime
        for value in (CHAINZ, CHAINZ.upper(), "x", "", CHAINZ + " "):
            self.assertEqual(bool(ca._MB_UUID_RE.match(value)), bool(app_runtime._MB_UUID_RE.match(value)), value)
        for value in (None, b"caf\xc3\xa9", "x", 0, b"\xff"):
            self.assertEqual(ca._s(value), app_runtime._s(value), value)


class PacingTests(unittest.TestCase):
    def test_requests_are_spaced_one_second_apart(self):
        clock = [100.0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(round(seconds, 3))
            clock[0] += seconds

        with mock.patch.object(ca.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(ca.time, "sleep", side_effect=sleep), \
                mock.patch.object(ca, "_mb_last_request", 0.0):
            ca._pace_musicbrainz()
            clock[0] += 0.25
            ca._pace_musicbrainz()
        self.assertEqual(sleeps, [0.75])


class BeetsParityTests(unittest.TestCase):
    """folder_name builds the same directory component Beets 2.14.1 does."""

    @classmethod
    def setUpClass(cls):
        import os
        import re

        import beets
        import beets.util as bu
        import yaml
        default = os.path.join(os.path.dirname(beets.__file__), "config_default.yaml")
        with open(default, encoding="utf-8") as fh:
            cls.config_replace = [(re.compile(k), v) for k, v in yaml.safe_load(fh)["replace"].items()]
        cls.bu = bu

    def beets_component(self, text, max_length=200, asciify=False):
        with mock.patch.object(self.bu, "get_max_filename_length", return_value=max_length):
            if asciify:
                text = self.bu.asciify_path(text)
            path, _ = self.bu.legalize_path(f"{text}/01 Track", self.config_replace, ".mp3")
        return path.replace("\\", "/").split("/")[0]

    def beets_destination_component(self, name, replacements, asciify=False):
        """The artist component exactly as Beets builds it: for_path template
        evaluation, asciify_path, legalize_path."""
        import os

        from beets.library import Item
        item = Item(albumartist=name, mb_albumartistid=CHAINZ)
        with mock.patch.object(self.bu, "get_max_filename_length", return_value=200):
            subpath = item.evaluate_template("$albumartist ($mb_albumartistid)", for_path=True)
            if asciify:
                subpath = self.bu.asciify_path(subpath)
            path, _ = self.bu.legalize_path(subpath + os.sep + "01 Track", replacements, ".mp3")
        return path.split(os.sep)[0]

    def test_parity_holds_without_a_separator_rule(self):
        no_sep = [(r, v) for r, v in self.config_replace if r.pattern != r"[\\/]"]
        self.assertEqual(len(no_sep), len(self.config_replace) - 1)
        # "\" is left out: Beets keeps it on Linux, where it is not a separator;
        # folder_name always replaces it (see test_never_a_separator_or_dot_dir).
        names = ["../../etc/a", "AC/DC", "C:3PO", "Pad/", "/lead", "2 Chainz", "Sigur Rós", "x/" * 120]
        for replacements in (self.config_replace, no_sep):
            for name in names:
                for asciify in (False, True):
                    self.assertEqual(ca.folder_name(name, CHAINZ, replacements, asciify=asciify),
                                     self.beets_destination_component(name, replacements, asciify),
                                     (name, asciify, len(replacements)))

    def test_default_replacements_match_beets_config(self):
        self.assertEqual([(r.pattern, v) for r, v in ca.BEETS_DEFAULT_REPLACEMENTS],
                         [(r.pattern, v) for r, v in self.config_replace])
        self.assertEqual([(r.pattern, v) for r, v in ca.BEETS_FALLBACK_REPLACEMENTS],
                         [(r.pattern, v) for r, v in self.bu.CHAR_REPLACE])
        self.assertEqual(ca.BEETS_MAX_FILENAME_LENGTH, self.bu.MAX_FILENAME_LENGTH)

    def test_components_match_beets_legalize_path(self):
        names = ["2 Chainz", "R.E.M.", ".hack", "-x", "AC:DC?", 'Say "Hi"', "  Pad  ", "Sigur Rós",
                 "Tab\tName", "Name.", "坂本龍一", "x" * 300, "é" * 150]
        for name in names:
            text = f"{name} ({CHAINZ})"
            for max_length in (200, 60, 41):
                self.assertEqual(ca.folder_name(name, CHAINZ, self.config_replace, max_length=max_length),
                                 self.beets_component(text, max_length), (name, max_length))
            self.assertEqual(ca.folder_name(name, CHAINZ, self.config_replace, asciify=True),
                             self.beets_component(text, asciify=True), name)


class FolderNameSafetyTests(unittest.TestCase):
    SEPS = ("/", "\\", "\0")
    CONFIGS = (None,
               [(re.compile("x"), "y")],                      # no separator rule at all
               [(re.compile(":"), "/"), (re.compile("q"), r"\\")])   # rules that add separators

    def test_never_a_separator_or_dot_dir(self):
        import os
        names = ["../../etc/a\\b", "..", ".", "", "/", "\\", "a\0b", "C:\\Windows", "x:/y", "\\\\server\\share", "a:b q"]
        for replacements in self.CONFIGS:
            for name in names:
                for asciify in (False, True):
                    out = ca.folder_name(name, CHAINZ, replacements, asciify=asciify)
                    for sep in self.SEPS + tuple(filter(None, (os.sep, os.altsep))):
                        self.assertNotIn(sep, out, (name, out))
                    self.assertNotIn(out.strip(), ("", ".", ".."))
                    self.assertTrue(out.endswith(f"({CHAINZ})"), (name, out))

    def test_never_starts_with_a_drive(self):
        drive = re.compile(r"^[a-zA-Z]:")
        cases = [("\uff23\uff1aReal", None, True),             # fullwidth "C:" -> "C:" after asciify
                 ("qReal", [(re.compile("^q"), "C:")], False),    # a replace: rule writes a drive
                 ("C:3PO", None, False)]
        for name, replacements, asciify in cases:
            out = ca.folder_name(name, CHAINZ, replacements, asciify=asciify)
            self.assertIsNone(drive.match(out), (name, out))
            self.assertTrue(out.endswith(f"({CHAINZ})"), (name, out))

    def test_degenerate_truncation_raises_and_resolve_reviews(self):
        keep_dots = [(re.compile("x"), "y")]
        with self.assertRaises(ValueError):
            ca.folder_name("..", CHAINZ, keep_dots, max_length=2)
        with self.assertRaises(ValueError):
            ca.folder_name("a", CHAINZ, sep_replace="/")
        cache = mock.Mock()
        cache.get.return_value = {"name": ".."}
        r = ca.resolve([CHAINZ], "", cache=cache, replacements=keep_dots, max_length=2)
        self.assertEqual(r.reason, ca.FOLDER_NAME_TOO_LONG)


class FolderNameTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(ca.parse_folder_name(f"2 Chainz ({CHAINZ.upper()})"), ("2 Chainz", CHAINZ))
        self.assertEqual(ca.parse_folder_name(f"2 Chainz feat. Ludacris ({CHAINZ})"),
                         ("2 Chainz feat. Ludacris", CHAINZ))
        self.assertIsNone(ca.parse_folder_name("2 Chainz"))
        self.assertIsNone(ca.parse_folder_name(f"Album (2011) {{{CHAINZ}}}"))   # album form
        self.assertIsNone(ca.parse_folder_name("x (not-a-uuid)"))

    def test_many_folder_names_one_mbid_group_together(self):
        names = [f"2 Chainz ({CHAINZ})", f"2 Chainz feat. Ludacris ({CHAINZ})", f"2 Chainz & Lil Wayne ({CHAINZ})",
                 f"Ludacris ({LUDACRIS})", "2 Chainz"]
        groups, unparsed = ca.group_folders_by_mbid(names)
        self.assertEqual(len(groups[CHAINZ]), 3)
        self.assertEqual(groups[LUDACRIS], [f"Ludacris ({LUDACRIS})"])
        self.assertEqual(unparsed, ["2 Chainz"])   # same name, no MBID: never grouped


class DefaultFetcherTests(unittest.TestCase):
    """The real fetcher goes through provider_boundary and classifies failures."""

    def setUp(self):
        pb.reset_provider_health()
        self.addCleanup(pb.reset_provider_health)
        for p in (mock.patch.dict("os.environ", {"PROVIDER_MAX_ATTEMPTS": "1"}),
                  mock.patch.object(ca, "MB_MIN_INTERVAL_SECONDS", 0.0)):
            p.start()
            self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = ca.ArtistNameCache(Path(tmp.name) / ca.CACHE_FILENAME)

    def _http_error(self, code, body=b""):
        return urllib.error.HTTPError("https://musicbrainz.org/ws/2/artist/x", code, "err", {}, io.BytesIO(body))

    def test_rate_limit_and_down_route_to_review(self):
        for exc, reason in ((self._http_error(429), ca.PROVIDER_RATE_LIMITED),
                            (self._http_error(503), ca.PROVIDER_UNAVAILABLE),
                            (self._http_error(503, b"Your requests are exceeding the allowable rate limit."),
                             ca.PROVIDER_RATE_LIMITED),
                            (urllib.error.URLError("no route"), ca.PROVIDER_UNAVAILABLE)):
            with mock.patch.object(urllib.request, "urlopen", side_effect=exc):
                self.assertEqual(ca.resolve([CHAINZ], "", cache=self.cache).reason, reason)

    def test_404_is_not_found(self):
        with mock.patch.object(urllib.request, "urlopen", side_effect=self._http_error(404)):
            self.assertEqual(ca.resolve([CHAINZ], "", cache=self.cache).reason, ca.MBID_NOT_FOUND)

    def test_success_through_boundary(self):
        body = io.BytesIO(json.dumps({"id": CHAINZ, "name": "2 Chainz"}).encode())
        with mock.patch.object(urllib.request, "urlopen", return_value=body) as urlopen:
            r = ca.resolve([CHAINZ], "", cache=self.cache)
        self.assertEqual(r.folder_name, f"2 Chainz ({CHAINZ})")
        self.assertIn(f"/ws/2/artist/{CHAINZ}", urlopen.call_args[0][0].full_url)


if __name__ == "__main__":
    unittest.main()
