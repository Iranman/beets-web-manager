"""Plugin 1.6 diagnostics and explicit opt-in Beets config edits (BI-4/5/6/11/14).

Covers:
- web.include_paths detection and the explicit fix action (BI-6);
- the recommended-plugins preview/apply opt-in (BI-5): only the selected
  recommended plugins are added, existing settings blocks (replaygain) are
  never rewritten, comments survive, a timestamped backup is taken and the
  response says a Beets restart is required;
- the setup warnings derived from the plugin's library report (BI-11), which
  must stay silent for plugins older than 1.6.0 ("unknown" fields);
- the fpcalc state from the plugin's binary probe (BI-14);
- the typed adapter error when Beets returns items without paths.

Every edit here is to a temporary config.yaml; nothing touches a real Beets
config or library.
"""
import json
import os
import stat
import tempfile
import time
import unittest
import unittest.mock as mock
from pathlib import Path

from tests.test_routes_setup import _load_routes_setup_against_stub_app

# The exact starter config.yaml the v0.17.0 setup wizard wrote (no musicbrainz).
_V0170_STARTER = """\
# Beets config created by Beets Web Manager at first setup.
# Edit freely -- Web Manager reads this file. It always runs the web + webmanager
# plugins (added in memory even if you remove them here). Keep secrets OUT of this
# file; the AcoustID API key is managed by Web Manager, not stored here.
directory: /music
library: /config/musiclibrary.blb

plugins:
  - web
  - webmanager
  - chroma        # AcoustID fingerprinting (needs fpcalc -- included in the image)
  - fetchart
  - embedart

import:
  write: yes
  copy: yes
  resume: ask
  duplicate_action: skip
"""

_BASE_CONFIG = """\
# Stock LinuxServer Beets config (user comments must survive)
directory: /music
library: /config/musiclibrary.blb
plugins: web webmanager replaygain
pluginpath:
  - /config/beetsplug
web:
  host: 0.0.0.0
  port: 8337
replaygain:
  # user's choice, must not be rewritten
  backend: gstreamer
"""


def _plugin_status(**overrides):
    status = {
        "protocol_version": "1.0",
        "plugin_version": "1.6.0",
        "beets_version": "2.14.1",
        "capabilities": ["import", "modify", "remove", "move", "operations", "status", "mbsubmit"],
        "loaded_plugins": ["musicbrainz", "chroma", "fetchart"],
        "library_ready": True,
        "upstream_web_readonly": True,
        "plugin_mutations_enabled": True,
        "library_directory": "/music",
        "library_path": "/config/musiclibrary.blb",
        "allowed_roots": ["/music", "/downloads"],
        "import_roots": ["/downloads"],
        "web_include_paths": True,
        "fpcalc_available": True,
        "ffmpeg_available": True,
    }
    status.update(overrides)
    return status


def _plugins_report():
    names = ["musicbrainz", "chroma", "fetchart"]
    plugins = [{"name": n, "enabled": True, "loaded": True, "healthy": True} for n in names]
    return {
        "ok": True, "all_required_healthy": True, "required_count": 1, "required_healthy_count": 1,
        "plugins": plugins, "categories": {"required": [], "optional": [], "integration": []},
        "summary": {"total": len(plugins), "healthy": len(plugins), "errors": []},
    }


class _TempConfigMixin:
    def _make_config(self, text=_BASE_CONFIG):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_dir = Path(self.tmp.name)
        self.config_path = self.config_dir / "config.yaml"
        if text is not None:
            self.config_path.write_text(text, encoding="utf-8")
        return self.config_path

    def _backups(self):
        return sorted(p.name for p in self.config_dir.glob("config.yaml.bak-*"))


class ReadWebIncludePathsTests(unittest.TestCase):
    def test_tristate(self):
        from backend.beets_plugins import read_web_include_paths
        self.assertIsNone(read_web_include_paths("plugins: web\n"))
        self.assertIsNone(read_web_include_paths("web:\n  host: 0.0.0.0\n"))
        self.assertTrue(read_web_include_paths("web:\n  include_paths: yes\n"))
        self.assertTrue(read_web_include_paths("web:\n  include_paths: true\n"))
        self.assertFalse(read_web_include_paths("web:\n  include_paths: no\n"))
        self.assertFalse(read_web_include_paths("web:\n  include_paths: false\n"))


class TopLevelBlockReDoSTests(unittest.TestCase):
    """S-1: _find_top_level_block must stay linear on whitespace-only lines."""

    def test_blank_indented_lines_then_crlf_is_fast(self):
        from backend.beets_plugins import _find_top_level_block
        text = "web:\n  host: 0.0.0.0\n" + "  \n" * 5000 + "\r\n  port: 1\n"
        start = time.perf_counter()
        match = _find_top_level_block(text, "web")
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 1.0)
        # A bare "\r" line is neither indented nor a new top-level key, so the
        # old regex found no block here either -- it just took exponential time.
        self.assertIsNone(match)

    def test_block_boundaries_unchanged(self):
        from backend.beets_plugins import _find_top_level_block
        match = _find_top_level_block(_BASE_CONFIG, "web")
        self.assertEqual(match.group(1), "web:")
        self.assertEqual(match.group(2), "\n  host: 0.0.0.0\n  port: 8337")
        match = _find_top_level_block(_BASE_CONFIG, "replaygain")
        self.assertEqual(match.group(2), "\n  # user's choice, must not be rewritten\n  backend: gstreamer\n")
        text = "web: # c\n  host: x\n\n  \t\n  port: 1\nother: 2\n"
        match = _find_top_level_block(text, "web")
        self.assertEqual(match.group(1), "web: # c")
        self.assertEqual(match.group(2), "\n  host: x\n\n  \t\n  port: 1")
        self.assertIsNone(_find_top_level_block("web: {a: 1}\n", "web"))

    def test_include_paths_long_whitespace_line_is_fast(self):
        from backend.beets_plugins import _set_web_include_paths
        text = "web:\n  include_paths: a" + " " * 100_000 + "b\n"
        start = time.perf_counter()
        _, changed = _set_web_include_paths(text, overwrite_false=False)
        self.assertLess(time.perf_counter() - start, 1.0)
        self.assertFalse(changed)

    def test_include_paths_value_and_comment_parsing_unchanged(self):
        from backend.beets_plugins import _set_web_include_paths
        cases = {
            "web:\n  include_paths: yes  # keep\n": ("web:\n  include_paths: yes  # keep\n", False),
            "web:\n\tinclude_paths: no \t\n": ("web:\n\tinclude_paths: yes\n", True),
            "web:\n  include_paths: 'false'   # off\n": ("web:\n  include_paths: yes  # off\n", True),
            "web:\n  include_paths:\n  host: x\n": ("web:\n  include_paths: yes\n  host: x\n", True),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(_set_web_include_paths(text, overwrite_false=True), expected)


@unittest.skipIf(os.name == "nt", "POSIX permission bits")
class ConfigWriteModeTests(_TempConfigMixin, unittest.TestCase):
    """S-2: rewriting config.yaml keeps its mode and leaves no temp file."""

    def test_0600_config_stays_0600(self):
        from backend.beets_plugins import apply_recommended_plugins
        path = self._make_config()
        os.chmod(path, 0o600)
        apply_recommended_plugins(path, ["fetchart"])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        leftovers = [p.name for p in self.config_dir.iterdir() if "tmp" in p.name]
        self.assertEqual(leftovers, [])


class ConfigBackupTests(_TempConfigMixin, unittest.TestCase):
    """N5/N6/N7: backup name exposure, uniqueness, and fail-closed writes."""

    def test_backup_in_response_is_a_basename(self):
        from backend.beets_plugins import apply_recommended_plugins
        path = self._make_config()
        for result in (apply_recommended_plugins(path, ["fetchart"]), apply_recommended_plugins(path, ["embedart"])):
            self.assertEqual(result["backup"], Path(result["backup"]).name)
            self.assertNotIn("/", result["backup"])
            self.assertTrue((self.config_dir / result["backup"]).is_file())

    def test_same_second_writes_get_distinct_backups(self):
        from backend.beets_plugins import apply_recommended_plugins
        path = self._make_config()
        original = path.read_text(encoding="utf-8")
        with mock.patch("backend.beets_plugins._timestamped_backup_prefix",
                        return_value="config.yaml.bak-20260101-000000"):
            first = apply_recommended_plugins(path, ["fetchart"])["backup"]
            after_first = path.read_text(encoding="utf-8")
            second = apply_recommended_plugins(path, ["embedart"])["backup"]
        self.assertNotEqual(first, second)
        self.assertEqual(len(self._backups()), 2)
        self.assertEqual((self.config_dir / first).read_text(encoding="utf-8"), original)
        self.assertEqual((self.config_dir / second).read_text(encoding="utf-8"), after_first)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_backup_is_created_0600(self):
        """The backup is never observable with a wider mode than 0600: it is
        created 0600 (os.open), not copied with the source's 0644 and then
        chmod-ed. Every chmod of a backup records the mode it had before."""
        import backend.beets_plugins as bp
        from backend.beets_plugins import apply_recommended_plugins
        path = self._make_config()
        os.chmod(path, 0o644)
        observed = []
        real_chmod = os.chmod

        def spy_chmod(target, mode, *args, **kwargs):
            if ".bak-" in os.fspath(target):
                observed.append(stat.S_IMODE(os.stat(target).st_mode))
            return real_chmod(target, mode, *args, **kwargs)

        old_umask = os.umask(0)
        try:
            with mock.patch.object(bp.os, "chmod", spy_chmod):
                backup = apply_recommended_plugins(path, ["fetchart"])["backup"]
        finally:
            os.umask(old_umask)
        observed.append(stat.S_IMODE(os.stat(self.config_dir / backup).st_mode))
        self.assertEqual(set(observed), {0o600})

    def test_plugin_update_fails_closed_when_backup_fails(self):
        from backend.beets_plugins import BeetsConfigEditError, apply_recommended_plugins
        path = self._make_config()
        with mock.patch("backend.beets_plugins._create_backup", side_effect=PermissionError("denied")):
            with self.assertRaises(BeetsConfigEditError):
                apply_recommended_plugins(path, ["fetchart"])
        self.assertEqual(path.read_text(encoding="utf-8"), _BASE_CONFIG)
        self.assertEqual([p.name for p in self.config_dir.iterdir()], ["config.yaml"])


class RecommendedPluginsTests(_TempConfigMixin, unittest.TestCase):
    def test_preview_diff_masks_secret_values(self):
        """S-7: config.yaml context lines in the preview never echo secrets."""
        from backend.beets_plugins import preview_recommended_plugins
        text = (
            "acoustid:\n  apikey: SECRETVALUE1\n"
            "plugins: web webmanager\n"
            "discogs:\n  user_token: SECRETVALUE2\n  password: SECRETVALUE3\n"
        )
        path = self._make_config(text)
        diff = preview_recommended_plugins(path)["diff"]
        # n=0: unchanged lines (the leak vector) are not sent at all.
        self.assertNotIn("acoustid", diff)
        self.assertIn("fetchart", diff)
        self.assertNotIn("SECRETVALUE", diff)
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_preview_diff_shows_plugin_names(self):
        # #892 QA R5: plugin names are not secrets; a block-list item showed as `+  - ********`.
        from backend.beets_plugins import _preview_diff, preview_recommended_plugins
        block = "plugins:\n  - web\n  - webmanager\nlastfm:\n  apikey: SECRETXYZ\n"
        self.assertIn("+  - musicbrainz\n", preview_recommended_plugins(self._make_config(block), ["musicbrainz"])["diff"])
        flow = "plugins: [web, webmanager]\n"
        self.assertIn("musicbrainz", preview_recommended_plugins(self._make_config(flow), ["musicbrainz"])["diff"])
        # disabled_plugins items too; a secret and a comment in the same diff stay masked.
        old = "plugins:\n- web\ndisabled_plugins:\n- hook\nlastfm:\n  apikey: SECRETXYZ\n  extra:\n  - SECRETITEM\n"
        new = ("plugins:\n- web\n- musicbrainz\ndisabled_plugins:\n- hook\n- convert  # SECRETCOMMENT\n- replaygain\n"
               "lastfm:\n  apikey: SECRETNEW\n  extra:\n  - SECRETITEM\n  - SECRETITEM2\n")
        diff = _preview_diff(old, new)
        self.assertIn("+- musicbrainz\n", diff)
        self.assertIn("+- replaygain\n", diff)
        for leaked in ("SECRETNEW", "SECRETXYZ", "SECRETITEM2", "SECRETCOMMENT", "convert"):
            self.assertNotIn(leaked, diff)

    def test_preview_diff_shows_only_real_top_level_plugin_names(self):
        # #892 security N1: a deeper `- NAME` under a mapping is not a plugin name.
        from backend.beets_plugins import _preview_diff
        self.assertNotIn("SECRETXYZ", _preview_diff(
            "plugins:\n  innocent: &v\n    - SECRETXYZ\n  password: *v\n",
            "plugins:\n  innocent: &v []\n  password: *v\n"))
        # A deeper line (YAML folds it into the item: "musicbrainz - SECRETDEEP") stays masked.
        self.assertNotIn("SECRETDEEP", _preview_diff("plugins:\n  - web\n",
                                                     "plugins:\n  - web\n  - musicbrainz\n    - SECRETDEEP\n"))
        # Items after a line that is not a listed item are not shown, even if they look like names.
        diff = _preview_diff("plugins:\n  - web\n", "plugins:\n  - web\n  extra: 1\n  - fetchart\n")
        self.assertNotIn("fetchart", diff)
        # Duplicate keys (YAML keeps the last) and a second hunk stay masked.
        self.assertNotIn("SECRETDUP", _preview_diff(
            "plugins:\n  - web\nplugins:\n  - SECRETDUP\n",
            "plugins:\n  - web\n  - SECRETDUP2\nplugins:\n  - SECRETDUP\n"))
        diff = _preview_diff("plugins:\n  - web\nx: 1\ndisabled_plugins:\n  - hook\n",
                             "plugins:\n  - web\n  - fetchart\nx: 2\ndisabled_plugins:\n  - hook\n  - SECRETMH\n")
        self.assertIn("+  - fetchart\n", diff)
        self.assertIn("+  - SECRETMH\n", diff)  # a real disabled_plugins name, in the second hunk
        # A name YAML does not read as a string (`yes` is a bool) stays masked.
        self.assertNotIn("yes", _preview_diff("plugins:\n  - web\n", "plugins:\n  - web\n  - yes\n"))

    def test_preview_diff_shows_musicbrainz_added_to_the_starter_config(self):
        # #892 QA (N1 regression): the v0.17.0 starter has `- chroma  # ...`; a
        # commented item must not end the list, so the appended name is shown.
        from backend import beets_embedded
        from backend.beets_plugins import preview_recommended_plugins
        template = "".join(line for line in beets_embedded._STARTER_CONFIG_TEMPLATE.splitlines(keepends=True)
                           if not line.lstrip().startswith("- musicbrainz"))
        text = template.format(directory_line="directory: /music", library_line="library: /config/l.blb")
        self.assertIn("- chroma        # AcoustID", text)
        diff = preview_recommended_plugins(self._make_config(text), ["musicbrainz"])["diff"]
        self.assertIn("+  - musicbrainz\n", diff)

    def test_preview_diff_comments_and_quoted_items_keep_the_list_going(self):
        # Mid-list commented item, own-line comment (any indent) and a quoted
        # listed name stay masked but do not end the list (#892 QA N-a).
        from backend.beets_plugins import _preview_diff
        old = "plugins:\n  - web\n"
        for middle in ("  - web2  # SECRETC1\n", "  # SECRETC2\n", "# SECRETC3\n", "      # SECRETC4\n",
                       "  - 'web2'\n", '  - "web2"  # SECRETC5\n'):
            with self.subTest(middle=middle):
                new = "plugins:\n  - web\n" + middle + "  - musicbrainz\nlastfm:\n  apikey: SECRETK\n"
                diff = _preview_diff(old, new)
                self.assertIn("+  - musicbrainz\n", diff)
                for leaked in ("SECRETC", "SECRETK", "web2"):
                    self.assertNotIn(leaked, diff)
        # A quoted item stays masked; the real names after it are still shown.
        diff = _preview_diff(old, "plugins:\n  - web\n  - 'SECRETQ'\n  - fetchart\n")
        self.assertNotIn("SECRETQ", diff)
        self.assertIn("+  - fetchart\n", diff)
        # An escaped quoted item stays masked; the list goes on (#892 QA N-2).
        diff = _preview_diff(old, 'plugins:\n  - web\n  - "SECRET\\x51"\n  - fetchart\n')
        self.assertNotIn("SECRET", diff)
        self.assertIn("+  - fetchart\n", diff)

    def test_preview_diff_plugin_list_forms_yaml_accepts(self):
        # #892 QA N-1/N-2: a header comment, a quoted key, and anchored, alias or
        # escaped items must not mask the rest of the list; those items stay masked.
        from backend.beets_plugins import _preview_diff
        cases = {
            "header comment": ("plugins:  # mine\n  - web\n", "plugins:  # mine\n  - web\n  - musicbrainz\n"),
            "double-quoted key": ('"plugins":\n  - web\n', '"plugins":\n  - web\n  - musicbrainz\n'),
            "single-quoted key": ("'plugins':\n  - web\n", "'plugins':\n  - web\n  - musicbrainz\n"),
            "anchored item": ("plugins:\n  - web\n", "plugins:\n  - web\n  - &c SECRETANCHOR\n  - musicbrainz\n"),
            "alias item": ("x: &c SECRETALIAS\nplugins:\n  - web\n",
                           "x: &c SECRETALIAS\nplugins:\n  - web\n  - *c\n  - musicbrainz\n"),
            "escaped item": ("plugins:\n  - web\n", 'plugins:\n  - web\n  - "SECRET\\x51"\n  - musicbrainz\n'),
        }
        for label, (old, new) in cases.items():
            with self.subTest(label):
                diff = _preview_diff(old, new)
                self.assertIn("+  - musicbrainz\n", diff)
                self.assertNotIn("SECRET", diff)
                self.assertNotIn("mine", diff)

    def test_preview_diff_masks_the_whole_url_userinfo(self):
        # #892 follow-up from #896: user-only userinfo and the user part leaked.
        from backend.beets_plugins import _preview_diff
        for new in ("plugins: chroma  # see https://TOKENXYZ@example.com/x\n",
                    "plugins: chroma# https://TOKENXYZ@example.com/x\n",
                    "plugins: https://USERXYZ:PASSXYZ@example.com\n",
                    "# https://TOKENXYZ@example.com\n"):
            with self.subTest(new=new):
                diff = _preview_diff("plugins: web\n", new)
                for leaked in ("TOKENXYZ", "USERXYZ", "PASSXYZ"):
                    self.assertNotIn(leaked, diff)

    def test_preview_diff_hides_comments_on_changed_lines(self):
        # #892 review 7 (was N8): a comment is free text and may hold a secret;
        # the value masker cannot see it, so comments on changed lines are hidden.
        from backend.beets_plugins import preview_recommended_plugins
        for text in ("plugins: web webmanager # token SECRETINCOMMENT1\n",
                     "plugins:\n  - web  # SECRETINCOMMENT2\n  - webmanager\n",
                     "# SECRETINCOMMENT3\nplugins: [web, webmanager]\n"):
            with self.subTest(text=text):
                path = self._make_config(text)
                preview = preview_recommended_plugins(path, ["fetchart"])
                self.assertTrue(preview["would_change"])
                self.assertNotIn("SECRETINCOMMENT", preview["diff"])

    def test_changed_line_masking_covers_yaml_forms(self):
        """F2/F6: flow mappings, quoted keys, list items, block scalars,
        nested mappings under a secret key and URL userinfo are masked."""
        from backend.beets_plugins import _mask_config_diff
        lines = [
            "--- config.yaml\n", "+++ config.yaml (proposed)\n", "@@ -1,0 +1,12 @@\n",
            "+plex: {host: h, apikey: SECRET01, port: 1}\n",
            '+"api_key": SECRET02\n',
            "+  - token: SECRET03\n",
            "+lastfm_passwd: SECRET04\n",
            "+Authorization: Bearer SECRET05\n",
            "+client_secret: |\n", "+    SECRET06\n", "+\n", "+    SECRET07\n",
            "+credentials:\n", "+  user: SECRET08\n",
            "+url: http://user:SECRET09@host:32400/x\n",
            "-plugins: web keyfinder\n",
            "+directory: /music\n",
        ]
        out = _mask_config_diff(lines)
        # QA probe cases (#202), each as its own changed hunk.
        for probe in ("password: |\n    X1X\n", "apikey:\n    X1X\n", '"api_key": X1X\n',
                      "discogs: {user_token: X1X}\n", "pass: X1X\n", "musicbrainz:\n  pass: X1X\n"):
            probe_lines = ["+" + ln for ln in probe.splitlines(keepends=True)]
            self.assertNotIn("X1X", _mask_config_diff(["@@ -0,0 +1 @@\n"] + probe_lines), probe)
        for n in range(1, 10):
            self.assertNotIn(f"SECRET0{n}", out)
        self.assertIn("+url: http://********@host:32400/x\n", out)
        self.assertIn("-plugins: web keyfinder\n", out)
        self.assertIn("+directory: /music\n", out)
        self.assertIn("@@ -1,0 +1,12 @@\n", out)

    def test_preview_is_linear_on_pathological_lines(self):
        """F2: no polynomial regex; a 100k-char line takes well under 1 s."""
        from backend.beets_plugins import BeetsConfigEditError, _mask_config_diff, preview_recommended_plugins
        for bad in (" " * 100_000, "key" * 33_334, "key:" * 25_000, "{," * 50_000, "://" * 33_334):
            path = self._make_config("plugins: web webmanager\n" + bad + "\n")
            start = time.perf_counter()
            try:
                preview_recommended_plugins(path)
            except BeetsConfigEditError:
                pass  # most of these are not valid YAML: refused, fail closed
            _mask_config_diff(["+" + bad + "\n", "-" + bad + "\n"])
            self.assertLess(time.perf_counter() - start, 1.0, bad[:8])

    def test_preview_lists_missing_and_diff_without_writing(self):
        from backend.beets_plugins import RECOMMENDED_CONFIG_PLUGINS, preview_recommended_plugins
        path = self._make_config()
        result = preview_recommended_plugins(path)
        self.assertEqual(result["recommended"], list(RECOMMENDED_CONFIG_PLUGINS))
        # replaygain runs commands, so the guard refuses adding it: never offered.
        self.assertNotIn("replaygain", result["recommended"])
        self.assertNotIn("replaygain", result["missing"])
        self.assertIn("fetchart", result["missing"])
        # WB-01 (c): the opt-in edit is the fix path for a missing metadata
        # source, so it must be able to add musicbrainz.
        self.assertIn("musicbrainz", result["missing"])
        self.assertTrue(result["would_change"])
        self.assertIn("+", result["diff"])
        self.assertIn("fetchart", result["diff"])
        self.assertEqual(path.read_text(encoding="utf-8"), _BASE_CONFIG)
        self.assertEqual(self._backups(), [])

    def test_preview_then_apply_all_missing_succeeds(self):
        # #892 security N1: preview proposed plugins the code-execution guard
        # refuses (mbsubmit, replaygain), so "apply all missing" was always a
        # 403. Preview may offer only what the guard allows, musicbrainz first.
        from backend.beets_plugins import apply_recommended_plugins, preview_recommended_plugins
        from backend.config_manager import EMBEDDED_SAFE_PLUGINS
        for text in ("directory: /music\nplugins: [chroma]\n", _V0170_STARTER):
            path = self._make_config(text)
            preview = preview_recommended_plugins(path)
            self.assertEqual(preview["missing"][0], "musicbrainz", text)
            self.assertTrue(set(preview["missing"]) <= EMBEDDED_SAFE_PLUGINS, preview["missing"])
            self.assertNotIn("replaygain", preview["diff"])
            result = apply_recommended_plugins(path, preview["missing"])
            self.assertTrue(result["changed"], text)
            self.assertEqual(result["added"], preview["missing"])
            self.assertFalse(preview_recommended_plugins(path)["missing"])

    def test_apply_without_plugins_key_keeps_the_implicit_musicbrainz(self):
        # QA N1: with no `plugins:` key Beets loads its default [musicbrainz];
        # writing `plugins: fetchart` would silently drop it.
        import yaml
        from backend.beets_plugins import apply_recommended_plugins, preview_recommended_plugins
        path = self._make_config("directory: /music\n")
        self.assertEqual(preview_recommended_plugins(path)["missing"][0], "musicbrainz")
        result = apply_recommended_plugins(path, ["fetchart"])
        self.assertEqual(result["added"], ["musicbrainz", "fetchart"])
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        listed = doc["plugins"].split() if isinstance(doc["plugins"], str) else doc["plugins"]
        self.assertEqual(listed, ["musicbrainz", "fetchart"])
        self.assertEqual(doc["directory"], "/music")

    def test_filtered_preview_equals_what_apply_writes(self):
        # #892 contract: preview(plugins=X) describes exactly apply(X).
        from backend.beets_plugins import _preview_diff, apply_recommended_plugins, preview_recommended_plugins
        for text, selection in (
            (_V0170_STARTER, ["musicbrainz"]),
            ("directory: /music\n", ["fetchart"]),  # implicit musicbrainz is listed too
            (_BASE_CONFIG, ["fetchart", "embedart"]),
        ):
            path = self._make_config(text)
            preview = preview_recommended_plugins(path, selection)
            self.assertEqual(path.read_text(encoding="utf-8"), text)  # read-only
            result = apply_recommended_plugins(path, selection)
            self.assertEqual(preview["missing"], result["added"], selection)
            self.assertEqual(preview["would_change"], result["changed"], selection)
            # The previewed diff is the diff of the file apply actually wrote.
            self.assertEqual(preview["diff"], _preview_diff(text, path.read_text(encoding="utf-8")), selection)
            self.assertTrue(result["message"])
            self.assertIn("Restart app", result["message"])

    def test_preview_revision_guards_apply(self):
        # QA N7: preview returns the file's revision; apply with a stale one
        # is a conflict and writes nothing.
        from backend.beets_plugins import apply_recommended_plugins, preview_recommended_plugins
        from backend.config_manager import ConfigConflictError, compute_revision
        path = self._make_config()
        preview = preview_recommended_plugins(path, ["fetchart"])
        self.assertEqual(preview["revision"], compute_revision(_BASE_CONFIG))
        path.write_text(_BASE_CONFIG + "# edited elsewhere\n", encoding="utf-8")
        with self.assertRaises(ConfigConflictError):
            apply_recommended_plugins(path, ["fetchart"], expected_revision=preview["revision"])
        self.assertEqual(path.read_text(encoding="utf-8"), _BASE_CONFIG + "# edited elsewhere\n")
        self.assertEqual(self._backups(), [])
        fresh = preview_recommended_plugins(path, ["fetchart"])["revision"]
        self.assertTrue(apply_recommended_plugins(path, ["fetchart"], expected_revision=fresh)["changed"])

    def _save_during_plan(self, path):
        """Patch the planner so another writer saves config.yaml after the
        revision check passed and before the write lock is taken."""
        from backend import beets_plugins
        real = beets_plugins._plan_config_yaml_plugins

        def plan(*args, **kwargs):
            path.write_text(_BASE_CONFIG + "# saved meanwhile\n", encoding="utf-8")
            return real(*args, **kwargs)
        return mock.patch.object(beets_plugins, "_plan_config_yaml_plugins", side_effect=plan)

    def test_save_in_the_window_is_a_revision_conflict(self):
        # QA F4: a save landing between the revision check and the write lock
        # is the same conflict, not the generic edit refusal.
        from backend.beets_plugins import apply_recommended_plugins, preview_recommended_plugins
        from backend.config_manager import ConfigConflictError
        path = self._make_config()
        revision = preview_recommended_plugins(path, ["fetchart"])["revision"]
        with self._save_during_plan(path), self.assertRaises(ConfigConflictError):
            apply_recommended_plugins(path, ["fetchart"], expected_revision=revision)
        self.assertEqual(path.read_text(encoding="utf-8"), _BASE_CONFIG + "# saved meanwhile\n")
        self.assertEqual(self._backups(), [])

    def test_filtered_preview_rejects_bad_selection(self):
        from backend.beets_plugins import preview_recommended_plugins
        path = self._make_config()
        for bad in (["notaplugin"], ["replaygain"], []):
            with self.assertRaises(ValueError):
                preview_recommended_plugins(path, bad)

    def test_noop_apply_has_no_restart_message(self):
        from backend.beets_plugins import apply_recommended_plugins
        path = self._make_config("plugins: [musicbrainz]\n")
        result = apply_recommended_plugins(path, ["musicbrainz"])
        self.assertFalse(result["restart_required"])
        self.assertNotIn("message", result)

    def test_apply_refuses_plugins_the_guard_refuses(self):
        from backend.beets_plugins import apply_recommended_plugins
        path = self._make_config("directory: /music\nplugins: [chroma]\n")
        for name in ("replaygain", "mbsubmit"):
            with self.assertRaises(ValueError):
                apply_recommended_plugins(path, [name])

    def test_apply_adds_musicbrainz_to_the_v0170_starter_config(self):
        # WB-01 (c): the documented fix for a wizard-written v0.17.0 config.
        # It has no `pluginpath:`; the edit used to add one, which the
        # code-execution guard refuses, so the fix path always failed.
        import yaml
        from backend.beets_plugins import apply_recommended_plugins
        path = self._make_config(_V0170_STARTER)
        result = apply_recommended_plugins(path, ["musicbrainz"])
        self.assertTrue(result["changed"])
        self.assertEqual(result["added"], ["musicbrainz"])
        self.assertTrue(result["backup"])
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.assertEqual(doc["plugins"], ["web", "webmanager", "chroma", "fetchart", "embedart", "musicbrainz"])
        self.assertNotIn("pluginpath", doc)
        self.assertEqual(len(self._backups()), 1)

    def test_apply_adds_only_selected_and_keeps_existing_blocks(self):
        from backend.beets_plugins import apply_recommended_plugins, parse_configured_plugins
        path = self._make_config()
        result = apply_recommended_plugins(path, ["fetchart", "embedart"])
        self.assertTrue(result["changed"])
        self.assertEqual(sorted(result["added"]), ["embedart", "fetchart"])
        self.assertTrue(result["restart_required"])
        self.assertTrue(result["backup"])
        self.assertEqual(len(self._backups()), 1)
        text = path.read_text(encoding="utf-8")
        configured = parse_configured_plugins(text)
        for name in ("web", "webmanager", "replaygain", "fetchart", "embedart"):
            self.assertIn(name, configured)
        self.assertNotIn("lastgenre", configured)
        # The user's replaygain block is untouched (no backend rewrite).
        self.assertIn("replaygain:\n  # user's choice, must not be rewritten\n  backend: gstreamer\n", text)
        self.assertIn("# Stock LinuxServer Beets config (user comments must survive)", text)

    def test_apply_already_configured_is_a_noop(self):
        from backend.beets_plugins import apply_recommended_plugins
        text = _BASE_CONFIG.replace("plugins: web webmanager replaygain", "plugins: web webmanager replaygain fetchart")
        path = self._make_config(text)
        result = apply_recommended_plugins(path, ["fetchart"])
        self.assertFalse(result["changed"])
        self.assertEqual(result["added"], [])
        self.assertIsNone(result["backup"])
        self.assertFalse(result["restart_required"])
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_apply_rejects_unknown_and_empty_selection(self):
        from backend.beets_plugins import apply_recommended_plugins
        path = self._make_config()
        for bad in (["notaplugin"], ["fetchart", "plexsync"], []):
            with self.assertRaises(ValueError):
                apply_recommended_plugins(path, bad)
        self.assertEqual(path.read_text(encoding="utf-8"), _BASE_CONFIG)
        self.assertEqual(self._backups(), [])


class ConfigSnapshotRaceTests(_TempConfigMixin, unittest.TestCase):
    """F4: config.yaml is read once (O_NOFOLLOW); the backup and the rewrite
    both come from that snapshot, never from a file swapped in afterwards."""

    def _make_outside(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        self.outside = Path(other.name) / "victim.yaml"
        self.outside.write_text("victim: OUTSIDECONTENT\n", encoding="utf-8")

    def test_symlink_swap_after_read_never_leaks_outside_content(self):
        import backend.beets_plugins as bp
        path = self._make_config()
        self._make_outside()
        real_plan = bp._plan_config_yaml_plugins

        def plan_then_swap(*args, **kwargs):
            result = real_plan(*args, **kwargs)
            os.unlink(path)
            os.symlink(self.outside, path)
            return result

        # #324 F4: the locked re-read sees the swap and refuses (fail closed)
        # instead of overwriting; nothing outside is read, backed up or written.
        with mock.patch.object(bp, "_plan_config_yaml_plugins", plan_then_swap):
            with self.assertRaises(bp.BeetsConfigEditError):
                bp.apply_recommended_plugins(path, ["fetchart"])
        for f in self.config_dir.iterdir():
            if f.is_file() and not f.is_symlink():
                self.assertNotIn("OUTSIDECONTENT", f.read_text(encoding="utf-8"), f.name)
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "victim: OUTSIDECONTENT\n")
        self.assertEqual(sorted(p.name for p in self.outside.parent.iterdir()), ["victim.yaml"])

    def test_symlinked_config_is_refused_by_every_editor(self):
        from backend.beets_plugins import (
            BeetsConfigEditError, apply_recommended_plugins, preview_recommended_plugins,
        )
        self._make_config(text=None)
        real = self.config_dir / "real.yaml"
        real.write_text(_BASE_CONFIG, encoding="utf-8")
        os.symlink(real, self.config_path)
        for call in (
            lambda: apply_recommended_plugins(self.config_path, ["fetchart"]),
            lambda: preview_recommended_plugins(self.config_path),
        ):
            with self.assertRaises(BeetsConfigEditError):
                call()
        self.assertTrue(self.config_path.is_symlink())
        self.assertEqual(real.read_text(encoding="utf-8"), _BASE_CONFIG)


class ConfigEditRouteTests(_TempConfigMixin, unittest.TestCase):
    def setUp(self):
        self.flask_app, self.module = _load_routes_setup_against_stub_app(self)
        self.client = self.flask_app.test_client()
        self._make_config()
        if not str(self.config_path).startswith("/"):
            self.skipTest("get_config_path requires POSIX container paths")
        env = mock.patch.dict(
            os.environ,
            {"BEETS_CONFIG": str(self.config_path), "BEETSDIR": str(self.config_dir)},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def _assert_all_routes_refuse(self):
        outside_before = self.outside.read_text(encoding="utf-8")
        responses = (
            self.client.get("/api/setup/plugins/recommended"),
            self.client.post("/api/setup/plugins/recommended/apply", json={"plugins": ["fetchart"], "revision": "r"}),
            # #222 QA F2: status/verify use the same check as provisioning.
            self.client.get("/api/plugins/status"),
            self.client.post("/api/plugins/verify"),
        )
        for response in responses:
            self.assertEqual(response.status_code, 409)
            error = response.get_json()["error"]
            self.assertIn("Beets config directory", error)
            # F8 / SEC-237-1: one constant message, never a path.
            from backend.config_manager import CONFIG_PATH_ERROR_MESSAGE
            self.assertEqual(error, CONFIG_PATH_ERROR_MESSAGE)
            self.assertNotIn("/", error)
            self.assertNotIn(str(self.config_dir), error)
            self.assertNotIn(self.config_dir.name, error)
        self.assertEqual(self.outside.read_text(encoding="utf-8"), outside_before)
        self.assertEqual(list(self.outside.parent.glob("*.bak-*")), [])
        self.assertFalse((self.outside.parent / "beetsplug").exists())

    def _make_outside(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        self.outside = Path(other.name) / "config.yaml"
        self.outside.write_text(_BASE_CONFIG, encoding="utf-8")

    def test_routes_refuse_beets_config_outside_config_dir(self):
        """S-3: BEETS_CONFIG pointing outside BEETSDIR is refused, not edited."""
        self._make_outside()
        with mock.patch.dict(os.environ, {"BEETS_CONFIG": str(self.outside)}):
            self._assert_all_routes_refuse()

    def test_routes_refuse_symlink_escaping_config_dir(self):
        """S-3: a config.yaml symlink inside BEETSDIR resolving elsewhere is refused."""
        self._make_outside()
        link = self.config_dir / "linked.yaml"
        os.symlink(self.outside, link)
        with mock.patch.dict(os.environ, {"BEETS_CONFIG": str(link)}):
            self._assert_all_routes_refuse()

    def test_config_edit_refusal_never_echoes_exception_text(self):
        from backend.beets_plugins import BeetsConfigEditError
        leak = BeetsConfigEditError("LEAK_MARKER Traceback /private/cfg/config.yaml")
        targets = (
            ("preview_recommended_plugins", lambda: self.client.get("/api/setup/plugins/recommended")),
            ("apply_recommended_plugins",
             lambda: self.client.post("/api/setup/plugins/recommended/apply", json={"plugins": ["fetchart"], "revision": "r"})),
        )
        for name, call in targets:
            with self.subTest(route=name), mock.patch(f"backend.beets_plugins.{name}", side_effect=leak):
                response = call()
                self.assertEqual(response.status_code, 409)
                body = json.dumps(response.get_json())
                self.assertNotIn("LEAK_MARKER", body)
                self.assertNotIn("/private/cfg", body)

    def test_preview_route(self):
        response = self.client.get("/api/setup/plugins/recommended")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertIn("fetchart", body["missing"])
        self.assertTrue(body["diff"])
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), _BASE_CONFIG)

    def test_apply_route_success(self):
        response = self.client.post("/api/setup/plugins/recommended/apply", json={"plugins": ["fetchart"], "revision": self._rev()})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["added"], ["fetchart"])
        self.assertTrue(body["restart_required"])
        self.assertEqual(len(self._backups()), 1)

    def test_filtered_preview_route_and_apply_message(self):
        # #892 contract: ?plugins= previews exactly the apply for that list;
        # apply carries the restart instruction.
        preview = self.client.get("/api/setup/plugins/recommended?plugins=musicbrainz")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.get_json()["missing"], ["musicbrainz"])
        self.assertTrue(preview.get_json()["would_change"])
        revision = preview.get_json()["revision"]
        applied = self.client.post("/api/setup/plugins/recommended/apply",
                                   json={"plugins": ["musicbrainz"], "revision": revision})
        body = applied.get_json()
        self.assertEqual(body["added"], ["musicbrainz"])
        self.assertTrue(body["restart_required"])
        self.assertIn("Restart app", body["message"])
        for bad in ("notaplugin", "replaygain", "", "musicbrainz,plexsync"):
            r = self.client.get(f"/api/setup/plugins/recommended?plugins={bad}")
            self.assertEqual(r.status_code, 400, bad)

    def _rev(self):
        from backend.config_manager import compute_revision
        return compute_revision(self.config_path.read_text(encoding="utf-8"))

    def test_apply_route_requires_the_preview_revision(self):
        # QA N7: apply must not re-plan against a file that changed since the preview.
        r = self.client.post("/api/setup/plugins/recommended/apply", json={"plugins": ["fetchart"]})
        self.assertEqual(r.status_code, 428)
        self.assertEqual(r.get_json()["code"], "config_missing_revision")
        stale = self._rev()
        self.config_path.write_text(_BASE_CONFIG + "# edited elsewhere\n", encoding="utf-8")
        r = self.client.post("/api/setup/plugins/recommended/apply", json={"plugins": ["fetchart"], "revision": stale})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "config_revision_conflict")
        self.assertIn("changed since the preview", r.get_json()["error"])
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), _BASE_CONFIG + "# edited elsewhere\n")
        self.assertEqual(self._backups(), [])

    def test_apply_route_save_in_the_window_is_409_revision_conflict(self):
        from backend import beets_plugins
        real = beets_plugins._plan_config_yaml_plugins

        def plan(*args, **kwargs):
            self.config_path.write_text(_BASE_CONFIG + "# saved meanwhile\n", encoding="utf-8")
            return real(*args, **kwargs)
        with mock.patch.object(beets_plugins, "_plan_config_yaml_plugins", side_effect=plan):
            r = self.client.post("/api/setup/plugins/recommended/apply",
                                 json={"plugins": ["fetchart"], "revision": self._rev()})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "config_revision_conflict")
        self.assertEqual(self._backups(), [])

    def test_apply_route_bad_requests_are_400_and_write_nothing(self):
        for payload in ({"plugins": ["notaplugin"], "revision": "r"}, {"plugins": [], "revision": "r"},
                        {"plugins": "fetchart"}, {"x": 1}, [1]):
            response = self.client.post("/api/setup/plugins/recommended/apply", json=payload)
            self.assertEqual(response.status_code, 400, payload)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), _BASE_CONFIG)
        self.assertEqual(self._backups(), [])

    def test_apply_route_missing_config_is_409(self):
        self.config_path.unlink()
        response = self.client.post("/api/setup/plugins/recommended/apply", json={"plugins": ["fetchart"], "revision": "r"})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(self.config_path.exists())

    def test_csrf_failure_blocks_the_write(self):
        forbidden = self.flask_app.response_class('{"ok": false}', status=403, mimetype="application/json")
        with mock.patch.object(self.module, "_setup_csrf_failure", return_value=forbidden):
            r = self.client.post("/api/setup/plugins/recommended/apply", json={"plugins": ["fetchart"], "revision": self._rev()})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), _BASE_CONFIG)
        self.assertEqual(self._backups(), [])


class SetupWarningTests(unittest.TestCase):
    def setUp(self):
        self.flask_app, self.module = _load_routes_setup_against_stub_app(self)

    def _diag(self, library=None, compat=None):
        return {
            "beets_library": library if library is not None else {},
            "engine_compatibility": compat or {},
        }

    def _ids(self, warnings):
        return [w["id"] for w in warnings]

    def test_library_report_is_unknown_for_old_plugins(self):
        report = self.module._plugin_library_report({"protocol_version": "1.0", "plugin_version": "1.5.0"})
        for key in ("library_directory", "library_path", "allowed_roots", "import_roots", "web_include_paths"):
            self.assertEqual(report[key], "unknown", key)
        warnings, actions = self.module._beets_setup_warnings(self._diag(report), "/data/music", "/elsewhere")
        self.assertEqual(warnings, [])
        self.assertEqual(actions, [])

    def test_library_report_passes_through_new_fields(self):
        report = self.module._plugin_library_report(_plugin_status())
        self.assertEqual(report["library_directory"], "/music")
        self.assertEqual(report["import_roots"], ["/downloads"])
        self.assertIs(report["web_include_paths"], True)

    def test_consistent_setup_has_no_warnings(self):
        report = self.module._plugin_library_report(_plugin_status())
        warnings, actions = self.module._beets_setup_warnings(self._diag(report), "/music/", "/downloads/incoming")
        self.assertEqual(warnings, [])
        self.assertEqual(actions, [])

    def test_root_mismatches_warn(self):
        report = self.module._plugin_library_report(_plugin_status(library_directory="/data/media/music"))
        warnings, _ = self.module._beets_setup_warnings(self._diag(report), "/music", "/data/downloads")
        self.assertEqual(self._ids(warnings), ["music_root_mismatch", "downloads_root_not_import_root"])
        for w in warnings:
            self.assertEqual(w["severity"], "warning")

    def test_downloads_prefix_is_not_a_false_match(self):
        report = self.module._plugin_library_report(_plugin_status(import_roots=["/downloads"]))
        warnings, _ = self.module._beets_setup_warnings(self._diag(report), "/music", "/downloads2")
        self.assertEqual(self._ids(warnings), ["downloads_root_not_import_root"])

    def test_restart_required_warning(self):
        warnings, _ = self.module._beets_setup_warnings(
            self._diag({}, {"restart_required": True, "message": "restart beets"}), "/music", "/downloads"
        )
        self.assertEqual(self._ids(warnings), ["beets_restart_required"])
        self.assertEqual(warnings[0]["message"], "restart beets")


class SetupStatusIntegrationTests(unittest.TestCase):
    """End-to-end /api/setup/status with the plugin handshake mocked at the adapter."""

    def setUp(self):
        self.flask_app, self.module = _load_routes_setup_against_stub_app(self)
        self.client = self.flask_app.test_client()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "music").mkdir()
        (self.root / "downloads").mkdir()

    def _status(self, plugin_status):
        from backend.beets_adapter import beets_adapter
        env = {"MUSIC_ROOT": str(self.root / "music"), "DOWNLOADS_ROOT": str(self.root / "downloads")}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(beets_adapter, "get_plugin_status", return_value=plugin_status), \
             mock.patch.object(beets_adapter, "get_stats", return_value={"items": 0, "albums": 0}), \
             mock.patch("backend.beets_plugins.verify_all_plugins", return_value=_plugins_report()):
            self.module._invalidate_setup_status_cache()
            response = self.client.get("/api/setup/status")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_fpcalc_missing_when_plugin_probe_says_so(self):
        body = self._status(_plugin_status(fpcalc_available=False))
        self.assertEqual(body["fpcalc"]["state"], "missing")
        self.assertFalse(body["fpcalc"]["available"])

    def test_fpcalc_available_when_probe_and_chroma_agree(self):
        body = self._status(_plugin_status())
        self.assertEqual(body["fpcalc"]["state"], "available")

    def test_old_plugin_without_probe_uses_capability_inference(self):
        status = _plugin_status(plugin_version="1.5.0")
        for key in ("library_directory", "library_path", "allowed_roots", "import_roots",
                    "web_include_paths", "fpcalc_available", "ffmpeg_available"):
            status.pop(key)
        body = self._status(status)
        self.assertEqual(body["fpcalc"]["state"], "available")
        ids = [w["id"] for w in body.get("warnings", [])]
        self.assertNotIn("beets_web_include_paths_disabled", ids)
        self.assertNotIn("music_root_mismatch", ids)


class ConfigFollowupTests(_TempConfigMixin, unittest.TestCase):
    """#222 / #183 F7-F9 follow-ups."""

    def _masked(self, *changed):
        from backend.beets_plugins import _mask_config_diff
        head = ["--- config.yaml\n", "+++ config.yaml (proposed)\n", "@@ -1 +1 @@\n"]
        return _mask_config_diff(head + list(changed))

    def test_masker_bypasses_f2r(self):
        probes = {
            "pwd key": ["+pwd: X1X\n"],
            "passphrase key": ["+  passphrase: X1X\n"],
            "plain continuation": ["+apikey: abc\n", "+  X1X\n"],
            "same-indent list item": ["+apikey:\n", "+- X1X\n"],
            "explicit key pair": ["+? apikey\n", "+: X1X\n"],
            "removed --- line": ["--- {apikey: X1X}\n"],
            "added +++ line": ["+++ {token: X1X}\n"],
            "url password with @": ["+url: http://user:X1X@Y1Y@host/x\n"],
            "url password with space": ["+url: http://user:X1X Y1Y@host/x\n"],
        }
        for name, lines in probes.items():
            out = self._masked(*lines)
            self.assertNotIn("X1X", out, name)
            self.assertNotIn("Y1Y", out, name)
        self.assertIn("+url: http://********@host/x\n", self._masked("+url: http://user:X1X@Y1Y@host/x\n"))
        # Changed lines with a key stay readable; the two file headers are kept.
        out = self._masked("+plugins: web webmanager fetchart\n")
        self.assertIn("+plugins: web webmanager fetchart\n", out)
        self.assertTrue(out.startswith("--- config.yaml\n+++ config.yaml (proposed)\n@@"))

    def test_masker_and_editor_share_one_secret_key_list(self):
        from backend import config_layers
        from backend.config_service import _CONFIG_SECRET_KEYS, _redact_config_content
        self.assertIs(_CONFIG_SECRET_KEYS, config_layers.SECRET_CONFIG_KEYS)
        for key in ("pwd", "passphrase", "apisecret", "google_key", "lastfm_key", "fanarttv_key"):
            self.assertIn(key, _CONFIG_SECRET_KEYS)
            self.assertNotIn("X1X", _redact_config_content(f"  {key}: X1X\n"), key)
            self.assertNotIn("X1X", self._masked(f"+  {key}: X1X\n"), key)

    def test_preview_without_trailing_newline_f2n(self):
        from backend.beets_plugins import preview_recommended_plugins
        path = self._make_config("plugins: web webmanager\nmyplugin:\n  password: X1X")
        diff = preview_recommended_plugins(path)["diff"]
        self.assertIn("fetchart", diff)
        self.assertNotIn("X1X", diff)
        self.assertEqual(diff.count("\n-"), 1, diff)  # only the plugins: line

    def test_append_after_unterminated_literal_block_is_refused(self):
        """Appending a settings block after `|` text with no final newline
        would change that value to end in a newline: refuse, fail closed."""
        # The opt-in edit no longer offers replaygain (#892 N1), the one plugin
        # with a settings block, so drive the shared planner directly.
        from backend.beets_plugins import BeetsConfigEditError, _plan_config_yaml_plugins
        with self.assertRaises(BeetsConfigEditError):
            _plan_config_yaml_plugins(
                "plugins: web webmanager\nmyplugin:\n  password: |\n    X1X", ["replaygain"], []
            )

    def test_plugin_dirs_are_appended_to_sys_path_f9(self):
        import sys
        from backend.beets_plugins import ensure_plugin_sys_path
        self._make_config()
        (self.config_dir / "beetsplug").mkdir()
        before = list(sys.path)
        self.addCleanup(setattr, sys, "path", before)
        ensure_plugin_sys_path(self.config_dir)
        self.assertEqual(sys.path[: len(before)], before)
        self.assertEqual(sys.path[-1], str(self.config_dir / "beetsplug"))


class ConfigPathStatusTests(_TempConfigMixin, unittest.TestCase):
    """#222 QA F2: setup status and readiness flag a BEETS_CONFIG that
    provisioning refuses instead of reading it as if it were fine."""

    def setUp(self):
        self.flask_app, self.module = _load_routes_setup_against_stub_app(self)
        self.client = self.flask_app.test_client()
        self._make_config()
        if not str(self.config_path).startswith("/"):
            self.skipTest("get_config_path requires POSIX container paths")
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        self.outside = Path(other.name) / "config.yaml"
        self.outside.write_text(_BASE_CONFIG, encoding="utf-8")
        (self.config_dir / "music").mkdir()
        (self.config_dir / "downloads").mkdir()

    def _get(self, url, beets_config):
        from backend.beets_adapter import beets_adapter
        env = {
            "BEETS_CONFIG": str(beets_config), "BEETSDIR": str(self.config_dir),
            "MUSIC_ROOT": str(self.config_dir / "music"), "DOWNLOADS_ROOT": str(self.config_dir / "downloads"),
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(beets_adapter, "get_plugin_status", return_value=_plugin_status()), \
             mock.patch.object(beets_adapter, "get_stats", return_value={"items": 0, "albums": 0}), \
             mock.patch("backend.beets_plugins.verify_all_plugins", return_value=_plugins_report()):
            self.module._invalidate_setup_status_cache()
            return self.client.get(url)

    def test_setup_status_warns_and_blocks_on_refused_path(self):
        body = self._get("/api/setup/status", self.outside).get_json()
        warning = next(w for w in body["warnings"] if w["id"] == "beets_config_path_invalid")
        from backend.config_manager import CONFIG_PATH_ERROR_MESSAGE
        self.assertEqual(warning["message"], CONFIG_PATH_ERROR_MESSAGE)
        self.assertNotIn(str(self.config_dir), warning["message"])
        self.assertIn(CONFIG_PATH_ERROR_MESSAGE, body["blocking_reasons"])
        self.assertTrue(any("Beets config directory" in b for b in body["blocking_reasons"]), body["blocking_reasons"])

    def test_setup_status_has_no_path_warning_for_contained_config(self):
        body = self._get("/api/setup/status", self.config_path).get_json()
        self.assertNotIn("beets_config_path_invalid", [w["id"] for w in body.get("warnings", [])])

    def test_health_ready_blocks_on_refused_path(self):
        response = self._get("/health/ready", self.outside)
        self.assertEqual(response.status_code, 503)
        self.assertIn("beets config path invalid", response.get_json()["blocking_reasons"])
        response = self._get("/health/ready", self.config_path)
        self.assertNotIn("beets config path invalid", response.get_json()["blocking_reasons"])


class AdapterPathsUnavailableTests(unittest.TestCase):
    def test_items_without_paths_raise_typed_error(self):
        from backend.beets_adapter import BeetsAdapter, BeetsAdapterPathsUnavailableError, BeetsPathsUnavailableError
        self.assertIs(BeetsPathsUnavailableError, BeetsAdapterPathsUnavailableError)
        with self.assertRaises(BeetsAdapterPathsUnavailableError) as ctx:
            BeetsAdapter._require_item_paths([{"id": 1}, {"id": 2, "path": ""}])
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.error_code, "BEETS_PATHS_UNAVAILABLE")

    def test_empty_library_and_items_with_paths_do_not_raise(self):
        from backend.beets_adapter import BeetsAdapter
        BeetsAdapter._require_item_paths([])
        BeetsAdapter._require_item_paths([{"id": 1, "path": "/music/a.flac"}, {"id": 2}])

    def test_list_distinct_item_paths_raises_instead_of_empty_list(self):
        from backend.beets_adapter import BeetsAdapter, BeetsAdapterPathsUnavailableError
        adapter = BeetsAdapter.__new__(BeetsAdapter)
        with mock.patch.object(BeetsAdapter, "get_fields", return_value=[{"id": 1}], create=True):
            with self.assertRaises(BeetsAdapterPathsUnavailableError):
                adapter.list_distinct_item_paths()


if __name__ == "__main__":
    unittest.main()
