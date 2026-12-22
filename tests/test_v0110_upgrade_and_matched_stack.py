"""Automated test suite for Beets Web Manager matched-stack upgrade & compatibility.

Migrated onto the stock-Beets architecture: diagnostics now come from the
webmanager integration plugin's handshake (BeetsAdapter.get_plugin_status())
plus a real local `verify_all_plugins()` report, never a remote control-agent
`get_status()` call. Covers:
1. ReplayGain backend capability integration (command backend / ffmpeg
   backend, disabled, missing, loader failed)
2. Integration-plugin protocol-version compatibility detection (replaces the
   deleted control-agent engine_release/control_api_version concept)
3. Existing user upgrade safety (credentials preserved, zero local SQLite DB
   ownership)
"""
import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as app_module
import routes_setup
try:  # ARCH-001: patch app.py and the modules extracted from it
    from _app_family import patch_app_family  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_family import patch_app_family  # noqa: E402

_APP_MODULE = app_module
_ROUTES_SETUP_MODULE = routes_setup


class V0110UpgradeAndMatchedStackTests(unittest.TestCase):
    def setUp(self):
        global app_module, routes_setup
        app_module = _APP_MODULE
        routes_setup = _ROUTES_SETUP_MODULE
        self.module_patch = mock.patch.dict(
            sys.modules,
            {"app": app_module, "routes_setup": routes_setup},
        )
        self.module_patch.start()

        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name)

        self.initial_pwd_file = self.data_dir / ".initial_admin_password"
        self.persisted_pwd_file = self.data_dir / ".browser_password"
        self.persisted_user_file = self.data_dir / ".browser_username"
        self.setup_state_file = self.data_dir / ".browser_setup_state"
        self.auth_token_file = self.data_dir / ".auth_token"
        self.beets_config_path = self.data_dir / "config.yaml"

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "BEETS_WEB_PASSWORD": "",
                "BEETS_WEB_USERNAME": "",
                "BEETS_WEB_AUTH_TOKEN": "valid_test_bearer_token_32_chars_minimum!",
                "BEETS_WEB_AUTH_DISABLED": "0",
                "BEETS_WEB_MANAGER_VERSION": "0.1.10",
                "WEB_MANAGER_DATA_DIR": str(self.data_dir),
                "BEETS_CONFIG": str(self.beets_config_path),
                "BEETSDIR": str(self.data_dir),  # config path must be inside BEETSDIR (SEC-237-3)
            },
            clear=False,
        )
        self.env_patch.start()

        self.patches = [
            patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", self.data_dir),
            patch_app_family(app_module, "_INITIAL_BROWSER_PASSWORD_FILE", self.initial_pwd_file),
            patch_app_family(app_module, "_PERSISTED_BROWSER_PASSWORD_FILE", self.persisted_pwd_file),
            patch_app_family(app_module, "_PERSISTED_BROWSER_USERNAME_FILE", self.persisted_user_file),
            patch_app_family(app_module, "_BROWSER_SETUP_STATE_FILE", self.setup_state_file),
            patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", self.auth_token_file),
            mock.patch.object(routes_setup, "_SETUP_COMPLETE_MARKER", self.data_dir / ".setup_complete"),
            mock.patch.object(routes_setup, "_FALLBACK_AUTH_TOKEN_FILE", self.auth_token_file),
            mock.patch.object(routes_setup, "_STATUS_CACHE_DATA", None),
            mock.patch.object(routes_setup, "_STATUS_CACHE_TS", 0.0),
        ]
        for p in self.patches:
            p.start()

        self.client = app_module.app.test_client()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.module_patch.stop()
        self.env_patch.stop()
        self.tmpdir.cleanup()

    def _sample_plugin_status(self, **kwargs):
        base = {
            "protocol_version": "1.0",
            "plugin_version": routes_setup._bundled_plugin_version() or "1.0.0",
            "beets_version": "2.13.1",
            "capabilities": ["import", "modify", "remove", "move", "operations", "status", "mbsubmit"],
            "loaded_plugins": ["musicbrainz", "chroma", "fetchart", "replaygain"],
            "library_ready": True,
            "upstream_web_readonly": True,
            "plugin_mutations_enabled": True,
        }
        base.update(kwargs)
        return base

    def _plugins_report(self, *, enabled_names=None, all_required_healthy=True, errors=None):
        if enabled_names is None:
            enabled_names = ["musicbrainz", "chroma", "fetchart", "replaygain"]
        plugins = [{"name": name, "enabled": True, "loaded": True, "healthy": True} for name in enabled_names]
        return {
            "ok": all_required_healthy,
            "all_required_healthy": all_required_healthy,
            "required_count": 1,
            "required_healthy_count": 1 if all_required_healthy else 0,
            "plugins": plugins,
            "categories": {"required": [], "optional": [], "integration": []},
            "summary": {"total": len(plugins), "healthy": len(plugins), "errors": errors or []},
        }

    def _diagnostics(self, *, plugin_status=None, plugins_report=None, config_text=""):
        self.beets_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.beets_config_path.write_text(config_text, encoding="utf-8")
        plugin_status = plugin_status if plugin_status is not None else self._sample_plugin_status()
        plugins_report = plugins_report if plugins_report is not None else self._plugins_report()
        with mock.patch("backend.beets_adapter.beets_adapter.get_plugin_status", return_value=plugin_status), \
             mock.patch("backend.beets_adapter.beets_adapter.get_stats", return_value={"items": 0, "albums": 0}), \
             mock.patch("backend.beets_plugins.verify_all_plugins", return_value=plugins_report), \
             mock.patch.object(routes_setup, "_checked_beets_config_path", return_value=(self.beets_config_path, "")):
            # Pinned: a temp path can resolve differently (Windows) and be refused,
            # which now (correctly) reads as plugin state unknown (#892 QA N-c).
            return routes_setup._beets_plugin_diagnostics(self.beets_config_path)

    # -------------------------------------------------------------------------
    # ReplayGain Backend Integration Tests
    # -------------------------------------------------------------------------
    def test_plugin_verification_error_means_plugin_state_unknown(self):
        # #892 QA N-c: an exception from verify_all_plugins used to leave plugin_loader_ok True.
        self.beets_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.beets_config_path.write_text("", encoding="utf-8")
        with mock.patch("backend.beets_adapter.beets_adapter.get_plugin_status", return_value=self._sample_plugin_status()), \
             mock.patch("backend.beets_adapter.beets_adapter.get_stats", return_value={"items": 0, "albums": 0}), \
             mock.patch("backend.beets_plugins.verify_all_plugins", side_effect=RuntimeError("boom")), \
             mock.patch.object(routes_setup, "_checked_beets_config_path", return_value=(self.beets_config_path, "")):
            diag = routes_setup._beets_plugin_diagnostics(self.beets_config_path)
        self.assertIs(diag["plugin_loader_ok"], False)
        self.assertIs(diag["plugin_verification_failed"], True)
        self.assertIn("could not be verified", diag["plugin_loader_error"])
        mb = routes_setup._musicbrainz_integration_status(diag)
        self.assertEqual(mb["state"], "plugin_loader_failed")
        self.assertIn("verification could not run", mb["note"])  # #892 QA N-3

    def test_status_plugins_are_not_ready_when_their_verification_crashes(self):
        # #892 G6: the status payload's own verify_all_plugins call fell back to
        # all_required_healthy True, so the wizard showed green ticks.
        self.beets_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.beets_config_path.write_text("plugins: [musicbrainz]\n", encoding="utf-8")
        with mock.patch("backend.beets_adapter.beets_adapter.get_plugin_status", return_value=self._sample_plugin_status()), \
             mock.patch("backend.beets_adapter.beets_adapter.get_stats", return_value={"items": 0, "albums": 0}), \
             mock.patch("backend.beets_plugins.verify_all_plugins",
                        side_effect=[self._plugins_report(), RuntimeError("SECRETBOOM")]), \
             mock.patch.object(routes_setup, "_checked_beets_config_path", return_value=(self.beets_config_path, "")):
            payload = routes_setup._build_setup_status_payload()
        self.assertIs(payload["plugins_ready"], False)
        self.assertIs(payload["plugins"]["all_required_healthy"], False)
        self.assertIs(payload["plugins"]["ok"], False)
        self.assertIs(payload["plugins"]["verification_failed"], True)
        self.assertNotEqual(payload["status"], "ready")
        self.assertTrue(any("plugin verification could not run" in r for r in payload["blocking_reasons"]))

    def test_plugins_status_and_verify_log_only_the_exception_type(self):
        # #892 G7: no exception text or traceback in the log.
        self.beets_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.beets_config_path.write_text("", encoding="utf-8")
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        with mock.patch("backend.beets_plugins.verify_all_plugins", side_effect=RuntimeError("SECRETBOOM")), \
             mock.patch.object(routes_setup, "_checked_beets_config_path", return_value=(self.beets_config_path, "")), \
             self.assertLogs(routes_setup.app.logger, level="ERROR") as logs:
            with app_module.app.test_request_context("/api/plugins/status"):
                routes_setup.plugins_status()
            with app_module.app.test_request_context("/api/plugins/verify", method="POST", headers=headers):
                routes_setup.plugins_verify()
        self.assertEqual(len(logs.records), 2)
        for record in logs.records:
            self.assertIn("RuntimeError", record.getMessage())
            self.assertNotIn("SECRETBOOM", record.getMessage())
            self.assertIsNone(record.exc_info)

    def test_setup_status_says_plugin_verification_could_not_run(self):
        # #892 QA N-3: not "the plugin loader did not complete".
        self.beets_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.beets_config_path.write_text("plugins: [musicbrainz]\n", encoding="utf-8")
        with mock.patch("backend.beets_adapter.beets_adapter.get_plugin_status", return_value=self._sample_plugin_status()), \
             mock.patch("backend.beets_adapter.beets_adapter.get_stats", return_value={"items": 0, "albums": 0}), \
             mock.patch("backend.beets_plugins.verify_all_plugins", side_effect=RuntimeError("SECRETBOOM")), \
             mock.patch.object(routes_setup, "_checked_beets_config_path", return_value=(self.beets_config_path, "")), \
             self.assertLogs(routes_setup.app.logger, level="WARNING") as logs:
            payload = routes_setup._build_setup_status_payload()
        reasons = " ".join(payload["blocking_reasons"])
        self.assertIn("plugin verification could not run", reasons)
        self.assertNotIn("loader did not complete", reasons)
        # Security F6: the warning names only the exception type.
        self.assertTrue(any("RuntimeError" in line for line in logs.output))
        self.assertFalse(any("SECRETBOOM" in line for line in logs.output))

    def test_unknown_listed_plugin_is_surfaced_without_failing_the_loader(self):
        # #892 QA N-b: musicbrainz works, so the loader stays ok; the failed plugin is still reported.
        failure = "Plugin 'nosuchplugin' could not be loaded"
        diag = self._diagnostics(plugins_report=self._plugins_report(errors=[failure]))
        self.assertTrue(diag["plugin_loader_ok"])
        self.assertIn(failure, diag["plugin_failures"])

    def test_replaygain_command_backend_reports_configured(self):
        """ReplayGain configured with backend: command / command: /usr/bin/mp3gain in config.yaml reports state=configured."""
        diag = self._diagnostics(config_text="replaygain:\n  backend: command\n  command: /usr/bin/mp3gain\n")
        rg = routes_setup._replaygain_integration_status(diag, "/usr/bin/ffmpeg")
        self.assertTrue(rg["configured"])
        self.assertEqual(rg["state"], "configured")
        self.assertIn("command backend (/usr/bin/mp3gain)", rg["note"])

    def test_replaygain_ffmpeg_backend_reports_configured(self):
        """ReplayGain configured with backend: ffmpeg reports state=configured."""
        diag = self._diagnostics(config_text="replaygain:\n  backend: ffmpeg\n")
        rg = routes_setup._replaygain_integration_status(diag, "/usr/bin/ffmpeg")
        self.assertTrue(rg["configured"])
        self.assertEqual(rg["state"], "configured")
        self.assertIn("ffmpeg backend", rg["note"])

    def test_replaygain_disabled_reports_installed_but_disabled(self):
        """ReplayGain not among the enabled plugins reports state=installed_but_disabled."""
        diag = self._diagnostics(
            plugins_report=self._plugins_report(enabled_names=["musicbrainz"]),
            config_text="",
        )
        rg = routes_setup._replaygain_integration_status(diag, "/usr/bin/ffmpeg")
        self.assertFalse(rg["configured"])
        self.assertEqual(rg["state"], "installed_but_disabled")

    def test_replaygain_not_loaded_reports_dependency_plugin_missing(self):
        """ReplayGain enabled but not loaded by stock Beets reports dependency_plugin_missing."""
        diag = self._diagnostics(
            plugin_status=self._sample_plugin_status(loaded_plugins=["musicbrainz"]),
            plugins_report=self._plugins_report(enabled_names=["musicbrainz", "replaygain"]),
            config_text="replaygain:\n  backend: command\n  command: /usr/bin/mp3gain\n",
        )
        rg = routes_setup._replaygain_integration_status(diag, "/usr/bin/ffmpeg")
        self.assertFalse(rg["configured"])
        self.assertEqual(rg["state"], "dependency_plugin_missing")

    def test_replaygain_loader_failed_reports_loader_failed(self):
        """Plugin loader failure (unrelated to replaygain specifically) reports plugin_loader_failed state."""
        diag = self._diagnostics(
            plugins_report=self._plugins_report(
                all_required_healthy=False,
                errors=["musicbrainz: error loading plugin"],
            ),
        )
        rg = routes_setup._replaygain_integration_status(diag, "/usr/bin/ffmpeg")
        self.assertFalse(rg["configured"])
        self.assertEqual(rg["state"], "plugin_loader_failed")

    # -------------------------------------------------------------------------
    # Integration Plugin Protocol-Version Compatibility Tests
    # -------------------------------------------------------------------------
    def test_version_compatibility_matched_release_passes(self):
        """A matched integration-plugin protocol version (1.0) reports compatible=True."""
        diag = self._diagnostics(plugin_status=self._sample_plugin_status(protocol_version="1.0"))
        compat = diag.get("engine_compatibility", {})
        self.assertTrue(compat.get("compatible"))
        self.assertEqual(compat.get("state"), "compatible")
        self.assertFalse(compat.get("restart_required"))

    def test_stale_running_plugin_reports_restart_required_but_stays_compatible(self):
        """BI-4: same protocol but an older running plugin than the provisioned one."""
        diag = self._diagnostics(plugin_status=self._sample_plugin_status(protocol_version="1.0", plugin_version="1.0.0"))
        compat = diag.get("engine_compatibility", {})
        self.assertTrue(compat.get("compatible"))
        self.assertTrue(compat.get("restart_required"))
        self.assertEqual(compat.get("state"), "restart_required")
        self.assertIn("Restart Web Manager", compat.get("message", ""))

    def test_bundled_plugin_version_resolves_without_beets_installed(self):
        """The Web Manager image has no ``beets`` package; the bundled version must
        still resolve (importing the plugin package would fail and yield "")."""
        with mock.patch.dict(sys.modules, {"beets": None, "beets.plugins": None}):
            for name in [m for m in sys.modules if m.startswith("beetsplug")]:
                sys.modules.pop(name)
            version = routes_setup._bundled_plugin_version()
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")

    def test_version_compatibility_mismatch_detected(self):
        """A mismatched integration-plugin protocol version reports compatible=False with a diagnostic message."""
        with mock.patch("backend.beets_adapter.beets_adapter.get_plugin_status", return_value=self._sample_plugin_status(protocol_version="0.9")), \
             mock.patch("backend.beets_adapter.beets_adapter.get_stats", return_value={"items": 0, "albums": 0}), \
             mock.patch("backend.beets_plugins.verify_all_plugins", return_value=self._plugins_report()):
            self.beets_config_path.parent.mkdir(parents=True, exist_ok=True)
            self.beets_config_path.write_text("", encoding="utf-8")
            diag = routes_setup._beets_plugin_diagnostics(self.beets_config_path)
            compat = diag.get("engine_compatibility", {})
            self.assertFalse(compat.get("compatible"))
            self.assertEqual(compat.get("state"), "incompatible")
            self.assertIn("protocol version", compat.get("message", "").lower())

    # -------------------------------------------------------------------------
    # Existing User Upgrade & Database Preservation Tests
    # -------------------------------------------------------------------------
    def test_existing_v018_upgrade_preserves_credentials_and_state(self):
        """Upgrading an existing install preserves credentials without recreating the setup-complete marker."""
        self.initial_pwd_file.write_text("MyExistingAdminPassword123!Aa456", encoding="utf-8")
        app_module._migrate_or_initialize_setup_state()

        with mock.patch("backend.beets_adapter.beets_adapter.get_plugin_status", return_value=self._sample_plugin_status()), \
             mock.patch("backend.beets_adapter.beets_adapter.get_stats", return_value={"items": 0, "albums": 0}), \
             mock.patch("backend.beets_plugins.verify_all_plugins", return_value=self._plugins_report()):
            status_payload = routes_setup._build_setup_status_payload()
            self.assertFalse(status_payload["setup_complete"])
            self.assertFalse(status_payload["first_run"]["required"])
            self.assertEqual(self.setup_state_file.read_text(encoding="utf-8"), "legacy_established")
            self.assertEqual(
                self.initial_pwd_file.read_text(encoding="utf-8"),
                "MyExistingAdminPassword123!Aa456",
            )

            # Basic Auth with existing password works
            cred = base64.b64encode(b"admin:MyExistingAdminPassword123!Aa456").decode("utf-8")
            resp = self.client.get("/api/setup/env", headers={"Authorization": f"Basic {cred}"})
            self.assertEqual(resp.status_code, 200)

            # Web Manager creates no local SQLite DB file
            sqlite_files = list(self.data_dir.glob("*.blb")) + list(self.data_dir.glob("*.db"))
            self.assertEqual(len(sqlite_files), 0)


if __name__ == "__main__":
    unittest.main()
