"""Comprehensive test suite for Beets Plugin Management.

Tests:
1. Manifest completeness and categorization (REQUIRED, OPTIONAL, INTEGRATION).
2. Bundled plugin provisioning to `/config/beetsplug` and preservation of user plugins.
3. Safe YAML config updates, backups, idempotence, and custom plugin preservation.
4. Plugin health verification engine across dependencies and runtimes.
5. Setup wizard and plugin management REST API endpoints.
6. Setup completion gating on required plugin health.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.beets_plugins import (
    BEETS_PLUGIN_MANIFEST,
    INTEGRATION_PLUGIN_NAMES,
    OPTIONAL_PLUGIN_NAMES,
    REQUIRED_PLUGIN_NAMES,
    PluginCategory,
    PluginType,
    parse_configured_pluginpath,
    parse_configured_plugins,
    verify_all_plugins,
    verify_plugin,
)
from tests.test_routes_setup import _load_routes_setup_against_stub_app


class BeetsPluginManifestTests(unittest.TestCase):
    def test_manifest_contains_all_required_plugins(self):
        # BI-5: only the plugins Web Manager cannot run without are
        # REQUIRED. Everything else is RECOMMENDED and opt-in. musicbrainz is
        # required (WB-01 Q1b-D02: without it Beets has no metadata source and
        # every import finds zero candidates) but, unlike web/webmanager, it is
        # never added in memory: the user lists it in config.yaml.
        self.assertEqual(set(REQUIRED_PLUGIN_NAMES), {"web", "webmanager", "musicbrainz"})
        for req in ("web", "webmanager", "musicbrainz"):
            self.assertEqual(BEETS_PLUGIN_MANIFEST[req].category, PluginCategory.REQUIRED)
        for rec in (
            "chroma", "fetchart", "embedart", "scrub",
            "zero", "ftintitle", "fromfilename", "mbsync", "mbsubmit",
            "replaygain", "lastgenre", "discpath",
        ):
            self.assertIn(rec, BEETS_PLUGIN_MANIFEST)
            self.assertEqual(BEETS_PLUGIN_MANIFEST[rec].category, PluginCategory.RECOMMENDED)

    def test_bundled_discpath_definition(self):
        discpath = BEETS_PLUGIN_MANIFEST["discpath"]
        self.assertEqual(discpath.plugin_type, PluginType.BUNDLED)
        self.assertEqual(discpath.bundled_file, "discpath.py")
        self.assertIn("disc_subfolder", discpath.template_fields)

    def test_chroma_dependencies(self):
        # pyacoustid/fpcalc run inside the stock Beets container, never
        # inside Web Manager -- chroma's health must come from stock
        # Beets' own live loaded_plugins signal, not a local Python
        # package check against the wrong process (Web Manager has no
        # pyacoustid dependency of its own; see requirements.txt).
        chroma = BEETS_PLUGIN_MANIFEST["chroma"]
        self.assertNotIn("pyacoustid==1.3.1", chroma.python_packages)
        self.assertIn("fpcalc", chroma.binary_dependencies)

    def test_optional_and_integration_plugins(self):
        # web/webmanager are REQUIRED (BeetsAdapter's sole read/mutation
        # transport), not optional -- see test_manifest_contains_all_required_plugins.
        for opt in ("convert", "duplicates", "missing", "smartplaylist", "unimported", "lyrics", "parentwork", "edit", "hook"):
            self.assertIn(opt, OPTIONAL_PLUGIN_NAMES)
        self.assertNotIn("web", OPTIONAL_PLUGIN_NAMES)

        for integ in ("listenbrainz", "deezer", "discogs", "spotify", "plexsync", "bpsync"):
            self.assertIn(integ, INTEGRATION_PLUGIN_NAMES)


class BeetsConfigYamlManagementTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.config_dir = Path(self.tmp_dir)
        self.config_path = self.config_dir / "config.yaml"

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_parse_configured_plugins_inline_and_multiline(self):
        yaml_inline = "plugins: fetchart embedart scrub discpath\n"
        self.assertEqual(
            parse_configured_plugins(yaml_inline),
            ["fetchart", "embedart", "scrub", "discpath"]
        )

        yaml_multiline = (
            "plugins:\n"
            "  - fetchart\n"
            "  - chroma\n"
            "  - custom_user_plugin\n"
        )
        self.assertEqual(
            parse_configured_plugins(yaml_multiline),
            ["fetchart", "chroma", "custom_user_plugin"]
        )

    def test_parse_configured_pluginpath(self):
        yaml_path = (
            "pluginpath:\n"
            "  - /config/beetsplug\n"
            "  - /custom/plugins\n"
        )
        self.assertEqual(
            parse_configured_pluginpath(yaml_path),
            ["/config/beetsplug", "/custom/plugins"]
        )


class BeetsPluginVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.config_dir = Path(self.tmp_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_verify_plugin_healthy_when_all_dependencies_met(self):
        pdef = BEETS_PLUGIN_MANIFEST["fetchart"]
        configured = {"fetchart"}
        loaded = {"fetchart"}
        status = verify_plugin(pdef, configured, loaded, self.config_dir)
        self.assertTrue(status.healthy)
        self.assertTrue(status.enabled)
        self.assertTrue(status.loaded)
        self.assertEqual(status.note, "Ready")

    def test_recommended_plugin_not_enabled_is_healthy(self):
        pdef = BEETS_PLUGIN_MANIFEST["fetchart"]
        status = verify_plugin(pdef, set(), set(), self.config_dir)
        self.assertTrue(status.healthy)
        self.assertFalse(status.enabled)
        self.assertEqual(status.errors, [])

    def test_verify_plugin_unhealthy_when_not_enabled(self):
        pdef = BEETS_PLUGIN_MANIFEST["webmanager"]
        configured = set()  # not in config
        loaded = set()
        status = verify_plugin(pdef, configured, loaded, self.config_dir)
        self.assertFalse(status.healthy)
        self.assertFalse(status.enabled)
        self.assertTrue(any("not enabled in config.yaml" in err for err in status.errors))

    def test_verify_all_plugins_returns_comprehensive_report(self):
        report = verify_all_plugins(self.config_dir)
        self.assertIn("all_required_healthy", report)
        self.assertIn("required_count", report)
        self.assertIn("categories", report)
        self.assertIn("required", report["categories"])
        self.assertIn("optional", report["categories"])
        self.assertIn("integration", report["categories"])
        self.assertIn("recommended", report["categories"])
        self.assertEqual(report["required_count"], 3)

    def test_required_plugins_healthy_without_on_disk_config(self):
        # Regression (PR #466): the embedded engine force-loads web+webmanager
        # via a mandatory overlay, so a config-less install (no config.yaml)
        # with those plugins LOADED must report all_required_healthy, even
        # though they are absent from the on-disk `plugins:` list.
        missing_config = self.config_dir / "config.yaml"
        self.assertFalse(missing_config.exists())
        # Beets' own default `plugins: [musicbrainz]` loads it without a file.
        report = verify_all_plugins(
            self.config_dir,
            config_file=missing_config,
            loaded_plugins={"web", "webmanager", "musicbrainz"},
        )
        self.assertTrue(report["all_required_healthy"], report["summary"])
        required = {p["name"]: p for p in report["categories"]["required"]}
        self.assertTrue(required["web"]["healthy"])
        self.assertTrue(required["webmanager"]["healthy"])

    def test_required_plugin_that_fails_to_load_is_unhealthy(self):
        # D3 intent preserved: a required plugin the runtime did NOT load is
        # still unhealthy (blocks readiness / setup completion).
        report = verify_all_plugins(
            self.config_dir,
            config_file=self.config_dir / "config.yaml",
            loaded_plugins={"web"},  # webmanager failed to load
        )
        self.assertFalse(report["all_required_healthy"], report["summary"])
        required = {p["name"]: p for p in report["categories"]["required"]}
        self.assertFalse(required["webmanager"]["healthy"])

    def _write_config(self, plugins):
        path = self.config_dir / "config.yaml"
        path.write_text("plugins:\n" + "".join(f"  - {p}\n" for p in plugins), encoding="utf-8")
        return path

    def test_config_without_musicbrainz_is_not_healthy(self):
        # WB-01 Q1b-D02/(c): a config with no metadata source used to report
        # all_required_healthy=true and "Recommended ... opt in via preview".
        path = self._write_config(["web", "webmanager", "fetchart"])
        report = verify_all_plugins(self.config_dir, config_file=path,
                                    loaded_plugins={"web", "webmanager", "fetchart"})
        self.assertFalse(report["all_required_healthy"])
        mb = {p["name"]: p for p in report["plugins"]}["musicbrainz"]
        self.assertFalse(mb["healthy"])
        self.assertIn("imports cannot find matches", mb["note"])
        self.assertIn("restart Web Manager", mb["note"])
        self.assertTrue(any(e.startswith("musicbrainz:") for e in report["summary"]["errors"]))

    def _mb_note(self, text, loaded=frozenset({"web", "webmanager"})):
        path = self.config_dir / "config.yaml"
        path.write_text(text, encoding="utf-8")
        report = verify_all_plugins(self.config_dir, config_file=path, loaded_plugins=set(loaded))
        mb = {p["name"]: p for p in report["plugins"]}["musicbrainz"]
        self.assertFalse(mb["healthy"])
        return mb["note"]

    def test_musicbrainz_note_names_the_fix_for_each_cause(self):
        # QA N2: each reason musicbrainz is off gets its own instruction.
        self.assertIn("Add `musicbrainz` to `plugins:` in config.yaml (Settings › config.yaml)",
                      self._mb_note("plugins: [web]\n"))
        self.assertIn("Remove `musicbrainz` from `disabled_plugins:`",
                      self._mb_note("plugins: [musicbrainz]\ndisabled_plugins: [musicbrainz]\n"))
        self.assertIn("musicbrainz.enabled: no",
                      self._mb_note("plugins: [web]\nmusicbrainz:\n  enabled: no\n"))
        listed = self._mb_note("plugins: [musicbrainz]\n")
        self.assertIn("listed in `plugins:`", listed)
        self.assertIn("Restart app", listed)
        # No `plugins:` key: Beets' default list already holds musicbrainz.
        self.assertIn("listed in `plugins:`", self._mb_note("directory: /music\n"))

    def test_musicbrainz_cause_is_machine_readable(self):
        # #892 contract: the UI reads `cause`, never the note text.
        cases = (
            ("plugins: [web]\n", {"web", "webmanager"}, "not_listed"),
            ("plugins: [musicbrainz]\ndisabled_plugins: [musicbrainz]\n", {"web", "webmanager"}, "disabled_plugins"),
            ("plugins: [web]\nmusicbrainz:\n  enabled: no\n", {"web", "webmanager"}, "enabled_false"),
            ("plugins: [musicbrainz]\n", {"web", "webmanager"}, "listed_not_loaded"),
            ("directory: /music\n", {"web", "webmanager"}, "listed_not_loaded"),  # Beets' default list
            ("plugins: [musicbrainz]\n", {"web", "webmanager", "musicbrainz"}, None),
        )
        path = self.config_dir / "config.yaml"
        for text, loaded, cause in cases:
            path.write_text(text, encoding="utf-8")
            report = verify_all_plugins(self.config_dir, config_file=path, loaded_plugins=set(loaded))
            plugins = {p["name"]: p for p in report["plugins"]}
            self.assertIn("cause", plugins["musicbrainz"], text)
            self.assertEqual(plugins["musicbrainz"]["cause"], cause, text)
            self.assertIsNone(plugins["fetchart"]["cause"])

    def test_musicbrainz_note_lists_every_step_when_causes_combine(self):
        # QA N6: one note naming every change, not only the first cause.
        note = self._mb_note("plugins: [web]\ndisabled_plugins: [musicbrainz]\n")
        self.assertIn("Remove `musicbrainz` from `disabled_plugins:`", note)
        self.assertIn("add `musicbrainz` to `plugins:`", note)
        note = self._mb_note("plugins: [musicbrainz]\ndisabled_plugins: [musicbrainz]\nmusicbrainz:\n  enabled: no\n")
        self.assertIn("Remove `musicbrainz` from `disabled_plugins:`", note)
        self.assertIn("remove the deprecated `musicbrainz.enabled: no`", note)
        self.assertNotIn("add `musicbrainz` to `plugins:`", note)
        self.assertIn("Settings › config.yaml", note)

    def test_invalid_disabled_plugins_does_not_crash_and_has_a_cause(self):
        # QA N10: `disabled_plugins: true` raised TypeError and broke /api/plugins/status.
        path = self.config_dir / "config.yaml"
        for bad in ("true", "5", "{a: 1}"):
            path.write_text(f"plugins: [musicbrainz]\ndisabled_plugins: {bad}\n", encoding="utf-8")
            report = verify_all_plugins(self.config_dir, config_file=path, loaded_plugins={"web", "webmanager"})
            mb = {p["name"]: p for p in report["plugins"]}["musicbrainz"]
            self.assertEqual(mb["cause"], "config_invalid", bad)
            self.assertIn("`disabled_plugins:`", mb["note"])
            self.assertIn("not a list", mb["note"])

    def test_invalid_disabled_plugins_advice_can_be_saved_in_settings(self):
        # #892 QA R2: the suggested value must pass the web config guard, which
        # refuses turning on a plugin outside EMBEDDED_SAFE_PLUGINS.
        import re
        from backend.config_manager import refuse_code_execution_edits
        path = self.config_dir / "config.yaml"
        for plugins in ("[musicbrainz]", "[musicbrainz, replaygain, fetchart]", "[musicbrainz, hook, convert]"):
            with self.subTest(plugins=plugins):
                old = f"plugins: {plugins}\ndisabled_plugins: true\n"
                path.write_text(old, encoding="utf-8")
                report = verify_all_plugins(self.config_dir, config_file=path, loaded_plugins={"web", "webmanager"})
                note = {p["name"]: p for p in report["plugins"]}["musicbrainz"]["note"]
                value = re.search(r"`disabled_plugins: (\[[^\]]*\])`", note).group(1)
                refuse_code_execution_edits(old, f"plugins: {plugins}\ndisabled_plugins: {value}\n")
                self.assertIn("Settings › config.yaml", note)
        self.assertIn("`disabled_plugins: [convert, hook]`", note)

    def test_disabled_plugins_advice_round_trips_as_strings(self):
        # #892 QA X2: `yes`, `on`, `123` would not read back as plugin-name strings unquoted.
        import re
        import yaml
        from backend.beets_plugins import disabled_plugins_list_advice
        names = ["yes", "on", "123", "replaygain", "null"]
        advice = disabled_plugins_list_advice(names)
        value = re.search(r"`disabled_plugins: (\[[^\]]*\])`", advice).group(1)
        self.assertEqual(yaml.safe_load(value), sorted(names))
        self.assertIn("`disabled_plugins: []`", disabled_plugins_list_advice(["musicbrainz"]))

    def test_invalid_disabled_plugins_with_include_points_to_the_server(self):
        path = self.config_dir / "config.yaml"
        path.write_text("include: [extra.yaml]\nplugins: [musicbrainz]\ndisabled_plugins: true\n", encoding="utf-8")
        report = verify_all_plugins(self.config_dir, config_file=path, loaded_plugins={"web", "webmanager"})
        note = {p["name"]: p for p in report["plugins"]}["musicbrainz"]["note"]
        self.assertIn("on the server", note)
        self.assertNotIn("Settings › config.yaml", note)

    def test_config_with_musicbrainz_is_healthy(self):
        path = self._write_config(["musicbrainz", "web", "webmanager"])
        report = verify_all_plugins(self.config_dir, config_file=path,
                                    loaded_plugins={"musicbrainz", "web", "webmanager"})
        self.assertTrue(report["all_required_healthy"], report["summary"])

    def test_enabled_but_not_loaded_says_to_restart(self):
        # (d): saving config.yaml does not reload Beets; the note must say how
        # to apply it instead of only "not loaded".
        path = self._write_config(["musicbrainz", "fetchart"])
        report = verify_all_plugins(self.config_dir, config_file=path,
                                    loaded_plugins={"web", "webmanager"})
        notes = {p["name"]: p["note"] for p in report["plugins"]}
        for name in ("musicbrainz", "fetchart"):
            self.assertIn("restart Web Manager", notes[name], name)
            self.assertIn("Restart app", notes[name], name)

    def test_unconfigured_integration_does_not_block_health(self):
        pdef = BEETS_PLUGIN_MANIFEST["discogs"]
        configured = set()  # not enabled
        loaded = set()
        status = verify_plugin(pdef, configured, loaded, self.config_dir)
        self.assertTrue(status.healthy)
        self.assertFalse(status.enabled)
        self.assertEqual(len(status.errors), 0)


class BeetsPluginApiRoutesTests(unittest.TestCase):
    def setUp(self):
        self.flask_app, self.module = _load_routes_setup_against_stub_app(self)
        self.client = self.flask_app.test_client()
        self.tmp_dir = tempfile.mkdtemp()
        self.config_dir = Path(self.tmp_dir)
        self.config_path = self.config_dir / "config.yaml"
        # BEETS_CONFIG must sit directly inside BEETSDIR (S-3 containment).
        env = mock.patch.dict(os.environ, {"BEETS_CONFIG": str(self.config_path), "BEETSDIR": str(self.config_dir)})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        # The status endpoints start the shared embedded engine under this
        # temp BEETSDIR; forget it before deleting the dir (#652 leak guard).
        from backend import beets_embedded

        beets_embedded.reset()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_get_plugins_status_endpoint(self):
        res = self.client.get("/api/plugins/status")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertIn("all_required_healthy", data)
        self.assertIn("categories", data)

    def test_get_setup_plugins_alias_endpoint(self):
        res = self.client.get("/api/setup/plugins")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertIn("all_required_healthy", data)

    def test_post_plugins_verify_endpoint(self):
        res = self.client.post("/api/plugins/verify")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertIn("categories", data)

    def test_setup_status_includes_plugins_report(self):
        res = self.client.get("/api/setup/status")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertIn("plugins", data)
        self.assertIn("plugins_ready", data)


if __name__ == "__main__":
    unittest.main()
