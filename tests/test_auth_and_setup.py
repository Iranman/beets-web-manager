"""Comprehensive test suite for First-Run Setup & Sign-In Page functionality.

Covers:
- First-run detection and redirection rules
- Inaccessibility of setup to unauthenticated users after setup completion
- Password hashing storage verification
- Login, logout, session cookie authorization
- Route protection (protected APIs return 401 JSON)
- Secrets masking in APIs
- MusicBrainz operation without AI configuration
- Beets connectivity requirement for setup completion
"""
import base64
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests._module_time import module_time

import app as app_module
import routes_setup
try:  # ARCH-001: patch app.py and the modules extracted from it
    from _app_family import patch_app_family  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_family import patch_app_family  # noqa: E402


class AuthAndSetupTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: the engine's open library
        self.data_dir = Path(self.tmpdir.name)

        self.initial_pwd_file = self.data_dir / ".initial_admin_password"
        self.persisted_pwd_file = self.data_dir / ".browser_password"
        self.persisted_user_file = self.data_dir / ".browser_username"
        self.setup_state_file = self.data_dir / ".browser_setup_state"
        self.auth_token_file = self.data_dir / ".auth_token"
        self.setup_complete_file = self.data_dir / ".setup_complete"
        self.session_epoch_file = self.data_dir / ".session_epoch"

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "BEETS_WEB_PASSWORD": "",
                "BEETS_WEB_USERNAME": "",
                "BEETS_WEB_AUTH_TOKEN": "valid_test_bearer_token_32_chars_minimum!",
                "BEETS_WEB_AUTH_DISABLED": "0",
                "WEB_MANAGER_DATA_DIR": str(self.data_dir),
                # First-run writes the starter config.yaml into BEETSDIR; keep it
                # out of the BEETSDIR another module set for the whole process.
                "BEETSDIR": str(self.data_dir / "beets"),
            },
            clear=False,
        )
        self.env_patch.start()

        self.patches = [
            patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", self.data_dir),
            patch_app_family(app_module, "_INITIAL_BROWSER_PASSWORD_FILE", self.initial_pwd_file),
            patch_app_family(app_module, "_PERSISTED_BROWSER_PASSWORD_FILE", self.persisted_pwd_file),
            patch_app_family(app_module, "_PERSISTED_BROWSER_USERNAME_FILE", self.persisted_user_file),
            patch_app_family(app_module, "_SESSION_EPOCH_FILE", self.session_epoch_file),
            patch_app_family(app_module, "_BROWSER_SETUP_STATE_FILE", self.setup_state_file),
            patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", self.auth_token_file),
            mock.patch.object(routes_setup, "_SETUP_COMPLETE_MARKER", self.setup_complete_file),
            mock.patch.object(routes_setup, "_SETTINGS_FILE", self.data_dir / "app_settings.json"),
            mock.patch.object(routes_setup, "_SETUP_ENV_FILE", self.data_dir / ".env"),
        ]
        for p in self.patches:
            p.start()

        app_module.app.config["TESTING"] = True
        app_module._AUTH_RATE_LIMITS.clear()
        self.client = app_module.app.test_client()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.env_patch.stop()
        from backend import beets_embedded  # an engine built here read this BEETSDIR; forget it and its config
        beets_embedded.reset()
        self.tmpdir.cleanup()

    def test_first_run_setup_redirection_and_completion_flow(self):
        """Uncompleted setup requires first-run setup; completed setup locks unauthenticated setup."""
        # 1. Initially setup is incomplete
        self.assertTrue(app_module._first_run_setup_required())

        # Public setup status endpoint works during setup
        status_resp = self.client.get("/api/setup/status")
        self.assertEqual(status_resp.status_code, 200)
        self.assertTrue(status_resp.get_json()["first_run"]["required"])

        # Protected API endpoint requires auth
        lib_resp = self.client.get("/api/library")
        self.assertEqual(lib_resp.status_code, 401)
        self.assertEqual(lib_resp.get_json()["error"], "First-run setup in progress. Authentication required for this endpoint.")

        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}

        # 2. Complete admin user creation via first-run
        admin_pass = "correct horse battery staple"
        first_run_resp = self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        self.assertEqual(first_run_resp.status_code, 200)
        self.assertTrue(first_run_resp.get_json()["ok"])

        # Password must be stored as a werkzeug hash, not plaintext!
        stored_pass = self.persisted_pwd_file.read_text(encoding="utf-8").strip()
        self.assertNotEqual(stored_pass, admin_pass)
        self.assertTrue(stored_pass.startswith(("scrypt:", "pbkdf2:", "argon2:")))

        # 3. Mark setup complete
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}):
            complete_resp = self.client.post("/api/setup/complete", headers=headers)
        self.assertEqual(complete_resp.status_code, 200)
        self.assertTrue(complete_resp.get_json()["ok"])

        # Setup is now complete
        self.assertFalse(app_module._first_run_setup_required())

        # 4. Trying to call setup/first-run again unauthenticated returns 409
        subsequent_first_run = self.client.post("/api/setup/first-run", json={"username": "hacker", "password": "hacker password passphrase"}, headers=headers)
        self.assertEqual(subsequent_first_run.status_code, 409)

    def _complete_with_plugin_report(self, report):
        """POST /api/setup/complete with the real plugin gate (TESTING off)."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": "correct horse battery staple"},
                         headers=headers)
        app_module.app.config["TESTING"] = False
        self.addCleanup(app_module.app.config.__setitem__, "TESTING", True)
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}), \
             mock.patch.object(routes_setup, "_checked_beets_config_path", return_value=(Path("/config/config.yaml"), "")), \
             mock.patch("backend.beets_plugins.verify_all_plugins", return_value=report):
            return self.client.post("/api/setup/complete", headers=headers)

    @staticmethod
    def _report(*unhealthy, cause="not_listed"):
        note = "Not loaded, so Beets has no metadata source and imports cannot find matches. Add it."
        plugins = [{"name": n, "category": "REQUIRED", "healthy": n not in unhealthy,
                    "note": note if n == "musicbrainz" else "broken", "cause": cause if n == "musicbrainz" else None}
                   for n in ("web", "webmanager", "musicbrainz")]
        return {"all_required_healthy": not unhealthy, "plugins": plugins}

    def test_setup_completes_with_a_warning_when_only_musicbrainz_is_missing(self):
        # QA N5: the in-app fix exists only after setup, so a missing
        # musicbrainz must not dead-end the wizard; it completes and warns.
        resp = self._complete_with_plugin_report(self._report("musicbrainz"))
        self.assertEqual(resp.status_code, 200, resp.get_json())
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertTrue(self.setup_complete_file.exists())
        warning = [w for w in body["warnings"] if w["id"] == "musicbrainz_not_loaded"]
        self.assertEqual(len(warning), 1, body)
        self.assertIn("won't find candidates", warning[0]["message"])
        self.assertIn("Enable MusicBrainz", warning[0]["message"])

    def test_setup_warning_names_the_button_only_for_not_listed(self):
        # QA F2: System's Enable MusicBrainz fixes only `not_listed`; other
        # causes get Settings › config.yaml and the plugin's own note.
        report = self._report("musicbrainz", cause="disabled_plugins")
        report["plugins"][2]["note"] = "Remove `musicbrainz` from `disabled_plugins:` in config.yaml."
        resp = self._complete_with_plugin_report(report)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        message = resp.get_json()["warnings"][0]["message"]
        self.assertNotIn("Enable MusicBrainz", message)
        self.assertIn("Settings › config.yaml", message)
        self.assertIn("Remove `musicbrainz` from `disabled_plugins:`", message)

    def test_setup_warning_for_listed_not_loaded_is_restart_only(self):
        # #892 review: a restart is the fix; no config.yaml edit is implied.
        report = self._report("musicbrainz", cause="listed_not_loaded")
        report["plugins"][2]["note"] = "It is listed in `plugins:`: restart Web Manager to apply it."
        message = self._complete_with_plugin_report(report).get_json()["warnings"][0]["message"]
        self.assertNotIn("Settings › config.yaml", message)
        self.assertIn("restart Web Manager", message)

    def test_second_first_run_says_the_admin_already_exists(self):
        # #892 QA R1: before /api/setup/complete, "Setup already completed" was
        # false; the admin exists but setup does not.
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        body = {"username": "admin", "password": "correct horse battery staple"}
        self.assertEqual(self.client.post("/api/setup/first-run", json=body, headers=headers).status_code, 200)
        resp = self.client.post("/api/setup/first-run", json=body, headers=headers)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["code"], "admin_already_created")
        self.assertIn("administrator account was already created", resp.get_json()["error"])
        self.assertNotIn("Setup already completed", resp.get_json()["error"])

    def _complete_against_files(self, config_file, **patches):
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": "correct horse battery staple"},
                         headers=headers)
        app_module.app.config["TESTING"] = False
        self.addCleanup(app_module.app.config.__setitem__, "TESTING", True)
        status = {"protocol_version": 1, "loaded_plugins": ["web", "webmanager"]}
        from contextlib import ExitStack
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(routes_setup, "_beets_plugin_diagnostics",
                                                  return_value={"remote_reachable": True}))
            stack.enter_context(mock.patch.object(routes_setup, "_checked_beets_config_path",
                                                  return_value=(config_file, "")))
            stack.enter_context(mock.patch("backend.beets_adapter.beets_adapter.get_plugin_status",
                                           return_value=status))
            for target, kw in patches.items():
                stack.enter_context(mock.patch(target, **kw))
            return self.client.post("/api/setup/complete", headers=headers)

    def test_completion_checks_the_configured_beets_config_file(self):
        # #892 review 3: BEETS_CONFIG may name a file other than config.yaml;
        # completion must check that file, not a stray config.yaml beside it.
        (self.data_dir / "config.yaml").write_text("plugins: [web]\n", encoding="utf-8")  # not_listed
        custom = self.data_dir / "beets-custom.yaml"
        custom.write_text("plugins: [musicbrainz, web]\n", encoding="utf-8")  # listed, not loaded
        resp = self._complete_against_files(custom)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        message = resp.get_json()["warnings"][0]["message"]
        self.assertNotIn("Enable MusicBrainz", message)  # the not_listed advice came from config.yaml
        self.assertIn("listed in `plugins:`", message)

    def test_completion_fails_closed_when_plugin_health_cannot_be_checked(self):
        # #892 review 6: an error in the check must not complete setup unchecked.
        custom = self.data_dir / "config.yaml"
        custom.write_text("plugins: [musicbrainz]\n", encoding="utf-8")
        resp = self._complete_against_files(
            custom, **{"backend.beets_plugins.verify_all_plugins": {"side_effect": RuntimeError("boom")}})
        self.assertEqual(resp.status_code, 503)
        self.assertIn("could not be checked", resp.get_json()["error"])
        self.assertNotIn("boom", resp.get_json()["error"])
        self.assertFalse(self.setup_complete_file.exists())

    def test_setup_still_blocks_on_other_required_plugins(self):
        resp = self._complete_with_plugin_report(self._report("webmanager", "musicbrainz"))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["unhealthy_plugins"], ["webmanager"])
        self.assertFalse(self.setup_complete_file.exists())

    def test_login_logout_session_flow(self):
        """User can log in via POST /api/login, receive a session cookie, and log out via POST /api/logout."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        admin_pass = "correct horse battery staple"
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}):
            self.client.post("/api/setup/complete", headers=headers)

        # 1. Invalid login attempt
        bad_login = self.client.post("/api/login", json={"username": "admin", "password": "WrongPassword123!@#4567890AaBb"}, headers=headers)
        self.assertEqual(bad_login.status_code, 401)
        self.assertIn("Incorrect username or password", bad_login.get_json()["error"])

        # 2. Successful login attempt
        good_login = self.client.post("/api/login", json={"username": "admin", "password": admin_pass}, headers=headers)
        self.assertEqual(good_login.status_code, 200)
        self.assertTrue(good_login.get_json()["ok"])

        # 3. Check auth/me with session cookie
        me_resp = self.client.get("/api/auth/me")
        self.assertEqual(me_resp.status_code, 200)
        self.assertTrue(me_resp.get_json()["authenticated"])
        self.assertEqual(me_resp.get_json()["username"], "admin")

        # 4. Access protected API endpoint with session cookie
        lib_resp = self.client.get("/api/auth/me")
        self.assertEqual(lib_resp.status_code, 200)

        # 5. Logout
        logout_resp = self.client.post("/api/logout", headers=headers)
        self.assertEqual(logout_resp.status_code, 200)

        # 6. Check auth/me after logout
        me_logout = self.client.get("/api/auth/me")
        self.assertEqual(me_logout.status_code, 200)
        self.assertFalse(me_logout.get_json()["authenticated"])

    def test_failed_login_rate_limit_returns_429_and_valid_login_recovers(self):
        """Repeated bad logins receive 429; correct credentials are refused while limited and work again after the window."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        admin_pass = "correct horse battery staple"
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}):
            self.client.post("/api/setup/complete", headers=headers)
        self.client.post("/api/logout", headers=headers)

        app_module._AUTH_RATE_LIMITS.clear()
        with mock.patch.dict(os.environ, {"BEETS_AUTH_RATE_LIMIT": "5", "BEETS_AUTH_RATE_WINDOW": "10"}, clear=False):
            for _ in range(5):
                res = self.client.post("/api/login", json={"username": "admin", "password": "wrong password"}, headers=headers)
                self.assertEqual(res.status_code, 401)
                self.assertEqual(res.get_json()["error"], "Incorrect username or password.")

            limited = self.client.post("/api/login", json={"username": "admin", "password": "wrong password"}, headers=headers)
            self.assertEqual(limited.status_code, 429)
            self.assertIn("Retry-After", limited.headers)

            # SEC-3: while limited, even the correct password is refused
            # (otherwise the limiter never slows a brute force) ...
            still_limited = self.client.post("/api/login", json={"username": "admin", "password": admin_pass}, headers=headers)
            self.assertEqual(still_limited.status_code, 429)

            # ... and the correct password works again once the window passes.
            import backend.auth_service as _auth_service
            later = _auth_service.time.time() + 11
            with module_time(_auth_service, time=mock.Mock(return_value=later)):
                recovered = self.client.post("/api/login", json={"username": "admin", "password": admin_pass}, headers=headers)
            self.assertEqual(recovered.status_code, 200)
            self.assertTrue(recovered.get_json()["ok"])

    def test_secrets_excluded_and_masked_in_apis(self):
        """Secrets are masked in setup env and status APIs."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": "correct horse battery staple"}, headers=headers)
        secret_key = "dummy-test-key-sample-1234567890"
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": secret_key}):
            env_resp = self.client.get("/api/setup/env")
            self.assertEqual(env_resp.status_code, 200)
            variables = env_resp.get_json()["variables"]
            openai_var = next((v for v in variables if v["name"] == "OPENAI_API_KEY"), None)
            self.assertIsNotNone(openai_var)
            self.assertTrue(openai_var["secret"])
            self.assertNotIn(secret_key, openai_var["value"])
            self.assertTrue("*" in openai_var["value"])

    def test_setup_complete_requires_authenticated_admin(self):
        """Anonymous callers cannot mark setup complete before claiming admin credentials."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        res = self.client.post("/api/setup/complete", headers=headers)
        self.assertEqual(res.status_code, 401)
        self.assertFalse(self.setup_complete_file.exists())

    def test_first_run_creates_session_for_setup_continuation(self):
        """The same browser session that creates admin credentials can finish setup."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        admin_pass = "correct horse battery staple"
        first_run_resp = self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        self.assertEqual(first_run_resp.status_code, 200)
        me_resp = self.client.get("/api/auth/me")
        self.assertTrue(me_resp.get_json()["authenticated"])
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}):
            complete_resp = self.client.post("/api/setup/complete", headers=headers)
        self.assertEqual(complete_resp.status_code, 200)
        self.assertTrue(self.setup_complete_file.exists())

    def test_setup_completion_marker_not_written_if_state_persistence_fails(self):
        """Setup completion is not reported or marked durable if state persistence fails."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        admin_pass = "correct horse battery staple"
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}), \
             patch_app_family(app_module, "_set_browser_setup_state", return_value=False):
            res = self.client.post("/api/setup/complete", headers=headers)
        self.assertEqual(res.status_code, 500)
        self.assertFalse(self.setup_complete_file.exists())
    def test_setup_completion_allows_only_one_success(self):
        """Concurrent setup completion requests must have exactly one winner."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        admin_pass = "correct horse battery staple"
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        self.client.post("/api/logout", headers=headers)
        auth = base64.b64encode(f"admin:{admin_pass}".encode("utf-8")).decode("utf-8")
        request_headers = {**headers, "Authorization": f"Basic {auth}"}
        results = []
        lock = threading.Lock()

        def worker():
            client = app_module.app.test_client()
            response = client.post("/api/setup/complete", headers=request_headers)
            with lock:
                results.append(response.status_code)

        # Patch once around both threads, not once per thread: unittest.mock's
        # patch save/restore is a stack on the target attribute, not
        # thread-safe for concurrent enter/exit of the *same* target -- two
        # threads independently entering/exiting their own
        # `mock.patch.object(routes_setup, "_beets_plugin_diagnostics", ...)`
        # can interleave as enter(A) enter(B) exit(A) exit(B), which restores
        # "original" B's saved value (A's mock, captured when B entered) as
        # the final value instead of the true original -- permanently
        # replacing routes_setup._beets_plugin_diagnostics with a stale
        # MagicMock for every later test in the process. A real incident:
        # this leaked a `{"remote_reachable": True}` stub that broke
        # test_v0110_upgrade_and_matched_stack whenever it ran later in the
        # same suite. One patch shared by both threads has a single
        # enter/exit and cannot race with itself.
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertEqual(sorted(results), [200, 409])
        self.assertTrue(self.setup_complete_file.exists())

    def test_remember_me_controls_session_cookie_expiration(self):
        """remember=false creates a session cookie; remember=true creates a persistent cookie."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        admin_pass = "correct horse battery staple"
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}):
            self.client.post("/api/setup/complete", headers=headers)
        self.client.post("/api/logout", headers=headers)

        session_login = self.client.post("/api/login", json={"username": "admin", "password": admin_pass, "remember": False}, headers=headers)
        session_cookie = "\n".join(session_login.headers.get_all("Set-Cookie"))
        self.assertNotIn("Expires=", session_cookie)
        self.client.post("/api/logout", headers=headers)

        remembered_login = self.client.post("/api/login", json={"username": "admin", "password": admin_pass, "remember": True}, headers=headers)
        remembered_cookie = "\n".join(remembered_login.headers.get_all("Set-Cookie"))
        self.assertIn("Expires=", remembered_cookie)

    def test_session_user_key_alone_does_not_authorize(self):
        """A stale or partial session must not authorize protected endpoints without authenticated=True."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        admin_pass = "correct horse battery staple"
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}):
            self.client.post("/api/setup/complete", headers=headers)
        self.client.post("/api/logout", headers=headers)
        with self.client.session_transaction() as sess:
            sess["user"] = "admin"
        res = self.client.get("/api/library")
        self.assertEqual(res.status_code, 401)

    def test_sensitive_api_families_reject_direct_unauthenticated_requests(self):
        """Representative backend-only sensitive routes return JSON 401 without auth."""
        from werkzeug.security import generate_password_hash

        self.persisted_user_file.write_text("admin", encoding="utf-8")
        self.persisted_pwd_file.write_text(generate_password_hash("correct horse battery staple"), encoding="utf-8")
        self.setup_state_file.write_text("claimed", encoding="utf-8")
        self.setup_complete_file.write_text("complete", encoding="utf-8")
        self.assertFalse(app_module._first_run_setup_required())

        unauth = app_module.app.test_client()
        representative_routes = [
            ("get", "/api/jobs", None),
            ("get", "/api/config", None),
            ("get", "/api/wanted/lidarr", None),
            ("get", "/api/submissions/target?path=/tmp/review", None),
            ("post", "/api/submissions/reference-url", {"url": "https://example.com", "path": "/tmp/review"}),
            ("post", "/api/import/review-folder/delete", {"path": "/tmp/review"}),
            ("post", "/api/plugins/run", {"plugin": "fetchart"}),
            ("post", "/api/transactions/settings", {"enabled": True}),
        ]
        for method, route, body in representative_routes:
            with self.subTest(route=route):
                request_fn = getattr(unauth, method)
                response = request_fn(route, json=body) if body is not None else request_fn(route)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.content_type.split(";", 1)[0], "application/json")
                self.assertEqual(response.get_json()["error"], "Authentication required")
    def test_setup_env_refuses_browser_password(self):
        """#977: the env editor refuses BEETS_WEB_PASSWORD and never writes it."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        admin_pass = "correct horse battery staple"
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        persisted = self.persisted_pwd_file.read_text(encoding="utf-8")
        new_pass = "another durable passphrase"
        res = self.client.post("/api/setup/env", json={"variables": {"BEETS_WEB_PASSWORD": new_pass}}, headers=headers)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.persisted_pwd_file.read_text(encoding="utf-8"), persisted)
        env_file = self.data_dir / ".env"
        self.assertFalse(env_file.exists() and new_pass in env_file.read_text(encoding="utf-8"))

    def test_flask_secret_key_is_persisted_when_generated(self):
        """The generated Flask session secret survives process/container recreation."""
        secret_file = self.data_dir / ".flask_secret_key"
        with patch_app_family(app_module, "_FLASK_SECRET_KEY_FILE", secret_file), \
             mock.patch.dict(os.environ, {"BEETS_WEB_SECRET_KEY": ""}, clear=False):
            first = app_module._get_or_create_flask_secret_key()
            second = app_module._get_or_create_flask_secret_key()
        self.assertEqual(first, second)
        self.assertEqual(secret_file.read_text(encoding="utf-8").strip(), first)
        self.assertGreaterEqual(len(first), 32)

    def test_first_run_connection_probes_require_csrf(self):
        """First-run public connection probes require same-origin intent."""
        no_csrf = self.client.post("/api/setup/test/beets")
        self.assertEqual(no_csrf.status_code, 403)

        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        from backend.beets_adapter import beets_adapter
        with mock.patch.object(beets_adapter, "get_stats", return_value={"items": 5, "albums": 1}):
            ok_resp = self.client.post("/api/setup/test/beets", headers=headers)
        self.assertEqual(ok_resp.status_code, 200)
        self.assertTrue(ok_resp.get_json()["ok"])

    def test_stock_beets_down_fails_closed(self):
        """A2 fail-closed requirement: the primary stock Beets read test must
        FAIL when stock Beets (:8337) is unreachable. There is no legacy
        transport left that could ever make this test pass instead."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        from backend.beets_adapter import beets_adapter, BeetsAdapterConnectionError
        with mock.patch.object(beets_adapter, "get_stats", side_effect=BeetsAdapterConnectionError("stock Beets unreachable")):
            resp = self.client.post("/api/setup/test/beets", headers=headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "failed")

    def test_stock_beets_up_but_plugin_unreachable_still_reports_connected(self):
        """The integration plugin handshake is independent: a plugin failure
        must not fail the primary stock Beets read test, but must be visible
        in its own sub-object."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        from backend.beets_adapter import beets_adapter, BeetsAdapterAuthError
        with mock.patch.object(beets_adapter, "get_stats", return_value={"items": 5, "albums": 1}), \
             mock.patch.object(beets_adapter, "get_plugin_status", side_effect=BeetsAdapterAuthError("bad token")):
            resp = self.client.post("/api/setup/test/beets", headers=headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["plugin_status"]["ok"])

    def test_beets_unreachable_blocks_setup_completion_in_production(self):
        """If Beets engine is unreachable and not in testing mode, setup completion is blocked."""
        headers = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}
        admin_pass = "correct horse battery staple"
        self.client.post("/api/setup/first-run", json={"username": "admin", "password": admin_pass}, headers=headers)
        app_module.app.config["TESTING"] = False
        try:
            with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": False}):
                res = self.client.post("/api/setup/complete", headers=headers)
            self.assertEqual(res.status_code, 400)
            self.assertFalse(res.get_json()["ok"])
            self.assertIn("Beets engine control agent is unreachable", res.get_json()["error"])
            self.assertFalse(self.setup_complete_file.exists())
        finally:
            app_module.app.config["TESTING"] = True


class AccountCredentialChangeTests(AuthAndSetupTests):
    """#753 D2: authenticated in-app change of browser username/password via
    POST /api/setup/account. Inherits the real-app fixture (tmp data dir,
    patched credential files) from AuthAndSetupTests."""

    HEADERS = {"X-Beets-CSRF": "1", "Origin": "http://localhost"}

    def _bootstrap_authenticated(self, password="correct horse battery staple", username="admin"):
        """First-run creates the credential and an authenticated session; mark
        setup complete so the endpoint runs under the post-setup auth boundary."""
        self.client.post("/api/setup/first-run", json={"username": username, "password": password}, headers=self.HEADERS)
        with mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value={"remote_reachable": True}):
            self.client.post("/api/setup/complete", headers=self.HEADERS)
        self.assertFalse(app_module._first_run_setup_required())

    def test_change_password_rehashes_and_rotates_effective_credential(self):
        old = "correct horse battery staple"
        new = "a-totally-different-passphrase-9x"
        self._bootstrap_authenticated(password=old)

        resp = self.client.post(
            "/api/setup/account",
            json={"current_password": old, "password": new},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 200, resp.get_json())
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["password_changed"])
        self.assertFalse(body["username_changed"])
        # The new password must never be echoed anywhere in the response.
        self.assertNotIn(new, resp.get_data(as_text=True))

        # Stored as a werkzeug hash, not plaintext.
        stored = self.persisted_pwd_file.read_text(encoding="utf-8").strip()
        self.assertNotEqual(stored, new)
        self.assertTrue(stored.startswith(("scrypt:", "pbkdf2:", "argon2:")))

        # Old password no longer authenticates; the new one does.
        self.client.post("/api/logout", headers=self.HEADERS)
        app_module._AUTH_RATE_LIMITS.clear()
        bad = self.client.post("/api/login", json={"username": "admin", "password": old}, headers=self.HEADERS)
        self.assertEqual(bad.status_code, 401)
        good = self.client.post("/api/login", json={"username": "admin", "password": new}, headers=self.HEADERS)
        self.assertEqual(good.status_code, 200, good.get_json())

    def test_wrong_current_password_rejected_and_nothing_changes(self):
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        before = self.persisted_pwd_file.read_text(encoding="utf-8")

        resp = self.client.post(
            "/api/setup/account",
            json={"current_password": "not-the-current-password-xyz", "password": "brand-new-passphrase-123456"},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 401)
        self.assertIn("Current password is incorrect", resp.get_json()["error"])
        # Untouched.
        self.assertEqual(self.persisted_pwd_file.read_text(encoding="utf-8"), before)

    def test_weak_new_password_rejected_with_requirements(self):
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        before = self.persisted_pwd_file.read_text(encoding="utf-8")

        resp = self.client.post(
            "/api/setup/account",
            json={"current_password": old, "password": "short"},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(resp.get_json().get("unmet_requirements"))
        self.assertEqual(self.persisted_pwd_file.read_text(encoding="utf-8"), before)

    def test_change_username_only_leaves_password_intact(self):
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        pwd_before = self.persisted_pwd_file.read_text(encoding="utf-8")

        resp = self.client.post(
            "/api/setup/account",
            json={"current_password": old, "username": "curator"},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(resp.get_json()["username_changed"])
        self.assertFalse(resp.get_json()["password_changed"])
        self.assertEqual(self.persisted_user_file.read_text(encoding="utf-8").strip(), "curator")
        self.assertEqual(self.persisted_pwd_file.read_text(encoding="utf-8"), pwd_before)

    def test_requires_authenticated_session(self):
        self._bootstrap_authenticated()
        self.client.post("/api/logout", headers=self.HEADERS)
        app_module._AUTH_RATE_LIMITS.clear()
        resp = self.client.post(
            "/api/setup/account",
            json={"current_password": "correct horse battery staple", "password": "new-passphrase-abcdefgh"},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 401)

    def test_empty_payload_is_rejected(self):
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        resp = self.client.post(
            "/api/setup/account",
            json={"current_password": old},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Provide a new username", resp.get_json()["error"])

    def test_rate_limited_current_password_check_returns_429(self):
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        app_module._AUTH_RATE_LIMITS.clear()
        with mock.patch.dict(os.environ, {"BEETS_AUTH_RATE_LIMIT": "5", "BEETS_AUTH_RATE_WINDOW": "10"}, clear=False):
            # The IP auth bucket trips once attempts EXCEED the limit (min 5).
            for _ in range(5):
                r = self.client.post(
                    "/api/setup/account",
                    json={"current_password": "wrong-current", "password": "new-passphrase-abcdefgh"},
                    headers=self.HEADERS,
                )
                self.assertEqual(r.status_code, 401)
            over = self.client.post(
                "/api/setup/account",
                json={"current_password": "wrong-current", "password": "new-passphrase-abcdefgh"},
                headers=self.HEADERS,
            )
            self.assertEqual(over.status_code, 429)
            self.assertIn("Retry-After", over.headers)
            # SEC-3: while limited, even the CORRECT current password is refused.
            still_limited = self.client.post(
                "/api/setup/account",
                json={"current_password": old, "password": "new-passphrase-abcdefgh"},
                headers=self.HEADERS,
            )
            self.assertEqual(still_limited.status_code, 429)

    def test_username_with_unicode_line_separator_is_rejected(self):
        """#759 item 1: the username is read back via .splitlines()[0], so a
        value containing a Unicode line break (U+0085/U+2028/U+2029) would be
        silently truncated on read -- stored != login-effective. Validation
        must reject every such character so the two can never diverge."""
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        user_before = self.persisted_user_file.read_text(encoding="utf-8")

        for sep in ("\u0085", " ", " "):
            bad = f"cur{sep}ator"
            # Sanity: this is exactly the truncation the read path would cause.
            self.assertNotEqual(bad.splitlines()[0], bad, sep)
            resp = self.client.post(
                "/api/setup/account",
                json={"current_password": old, "username": bad},
                headers=self.HEADERS,
            )
            self.assertEqual(resp.status_code, 400, (repr(sep), resp.get_json()))
            self.assertIn("Invalid username format", resp.get_json()["error"])

        # No truncated username was ever persisted; the stored value is intact.
        self.assertEqual(self.persisted_user_file.read_text(encoding="utf-8"), user_before)

    def test_password_change_invalidates_other_sessions(self):
        """#759 item 2: rotating the password must force re-auth on every
        OTHER already-authenticated session, while the actor who rotated stays
        signed in and the new credential authenticates."""
        old = "correct horse battery staple"
        new = "a-brand-new-rotation-passphrase-2"
        self._bootstrap_authenticated(password=old)  # self.client authenticated

        # A second, independently authenticated session (another device).
        other = app_module.app.test_client()
        app_module._AUTH_RATE_LIMITS.clear()
        login = other.post("/api/login", json={"username": "admin", "password": old}, headers=self.HEADERS)
        self.assertEqual(login.status_code, 200, login.get_json())
        self.assertTrue(other.get("/api/auth/me").get_json()["authenticated"])

        # Rotate the password from the FIRST session.
        app_module._AUTH_RATE_LIMITS.clear()
        resp = self.client.post(
            "/api/setup/account",
            json={"current_password": old, "password": new},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 200, resp.get_json())

        # The OTHER session is now forced to re-auth (stale epoch -> rejected).
        self.assertFalse(other.get("/api/auth/me").get_json()["authenticated"])
        self.assertEqual(other.get("/api/library").status_code, 401)

        # The actor who rotated stays signed in (re-stamped to the new epoch).
        self.assertTrue(self.client.get("/api/auth/me").get_json()["authenticated"])

        # The new credential authenticates a fresh login.
        app_module._AUTH_RATE_LIMITS.clear()
        good = other.post("/api/login", json={"username": "admin", "password": new}, headers=self.HEADERS)
        self.assertEqual(good.status_code, 200, good.get_json())

    def test_username_only_change_does_not_invalidate_other_sessions(self):
        """#759 item 2 is scoped to the PASSWORD change: a username-only
        change must not rotate the epoch, so other sessions stay valid."""
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)

        other = app_module.app.test_client()
        app_module._AUTH_RATE_LIMITS.clear()
        self.assertEqual(
            other.post("/api/login", json={"username": "admin", "password": old}, headers=self.HEADERS).status_code,
            200,
        )
        self.assertTrue(other.get("/api/auth/me").get_json()["authenticated"])

        app_module._AUTH_RATE_LIMITS.clear()
        resp = self.client.post(
            "/api/setup/account",
            json={"current_password": old, "username": "curator"},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 200, resp.get_json())
        # Other session remains authorized (no password rotation occurred).
        self.assertTrue(other.get("/api/auth/me").get_json()["authenticated"])

    def test_unreadable_epoch_file_fails_closed(self):
        """#759 item 2 (fail-closed): a present-but-unparseable epoch file must
        reject every session rather than collapse to the baseline epoch 0 and
        silently re-admit an already-revoked cookie."""
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)  # actor authenticated at epoch 0
        self.assertTrue(self.client.get("/api/auth/me").get_json()["authenticated"])
        # Corrupt the epoch state (file exists but is not an integer).
        self.session_epoch_file.write_text("not-an-integer", encoding="utf-8")
        self.assertFalse(self.client.get("/api/auth/me").get_json()["authenticated"])
        self.assertEqual(self.client.get("/api/library").status_code, 401)

    def test_blank_or_garbage_epoch_file_fails_closed(self):
        """#759 Finding B: a PRESENT epoch file whose first line is blank,
        whitespace-only, or otherwise not a clean integer must fail closed
        (-1 -> reject), never collapse to baseline epoch 0 and re-admit a
        revoked cookie. Only a cleanly ABSENT file is the no-rotation baseline."""
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)  # actor authenticated at epoch 0
        self.assertTrue(self.client.get("/api/auth/me").get_json()["authenticated"])

        # Includes valid-first-line-then-trailing-garbage ("0\ngarbage"): the
        # reader must validate the whole file, not just the first line, or a
        # revoked epoch-0 cookie is re-admitted.
        for bad in ("\n5", "\n", "   ", "\nxyz", "", "0\ngarbage", "5\ngarbage"):
            with self.subTest(contents=bad):
                self.session_epoch_file.write_text(bad, encoding="utf-8")
                self.assertFalse(
                    self.client.get("/api/auth/me").get_json()["authenticated"]
                )
                self.assertEqual(self.client.get("/api/library").status_code, 401)

        # A cleanly ABSENT file is the legitimate baseline and still authorizes.
        self.session_epoch_file.unlink()
        self.assertTrue(self.client.get("/api/auth/me").get_json()["authenticated"])
        self.assertEqual(self.client.get("/api/library").status_code, 200)

    def test_epoch_file_canonical_validation(self):
        """#759 Finding C (close the whole fail-open class): the reader must
        accept ONLY an exact canonical positive integer (optionally one trailing
        "\\n") and fail closed (-1) on every noncanonical form -- present "0" in
        any spelling, multiple newlines, signed/leading-zero/unicode digits, and
        CR/CRLF forms. It reads bytes + strict ASCII so universal-newline
        translation can't launder CR into "\\n" before validation. Bytes are
        written directly to defeat any OS newline translation on write."""
        from backend import auth_service

        self._bootstrap_authenticated(password="correct horse battery staple")
        self.assertTrue(self.client.get("/api/auth/me").get_json()["authenticated"])

        # Every one of these PRESENT files must fail closed (epoch -1): a
        # present file is never the baseline, and the writer only emits "1"+.
        reject = [
            b"0", b"0\n", b"0\n\n", b"00", b"0000", b"+0", b"-0",
            b"+5", b"05", b"5\r\nx", b"0\ngarbage", b"5\ngarbage",
            b"0\r\rz", b"5\r\n", b" 5", b"5 ", b"\x00",
            "٥".encode("utf-8"),        # Arabic-Indic 5
            "٠٠".encode("utf-8"),  # Arabic-Indic 00
        ]
        for raw in reject:
            with self.subTest(reject=raw):
                self.session_epoch_file.write_bytes(raw)
                self.assertEqual(
                    auth_service._current_session_epoch(), -1,
                    f"present {raw!r} must fail closed (-1)",
                )
                # End-to-end: the epoch-0 bootstrapped session is rejected.
                self.assertEqual(self.client.get("/api/library").status_code, 401)

        # Canonical positive integers parse to their value (writer-friendly
        # single trailing newline tolerated).
        for raw, expected in ((b"1", 1), (b"5", 5), (b"5\n", 5), (b"42", 42)):
            with self.subTest(accept=raw):
                self.session_epoch_file.write_bytes(raw)
                self.assertEqual(auth_service._current_session_epoch(), expected)

        # A cleanly ABSENT file is the ONLY baseline-0 state.
        self.session_epoch_file.unlink()
        self.assertEqual(auth_service._current_session_epoch(), 0)

        # A DANGLING symlink is a PRESENT directory entry, not a clean absence:
        # it must fail closed, never collapse to baseline 0 (independent review).
        try:
            os.symlink(
                str(self.session_epoch_file.parent / "no-such-epoch-target"),
                str(self.session_epoch_file),
            )
        except (OSError, NotImplementedError):
            pass  # symlink creation not permitted on this platform
        else:
            self.assertEqual(auth_service._current_session_epoch(), -1)
            self.assertEqual(self.client.get("/api/library").status_code, 401)

    def test_epoch_bump_failure_aborts_password_change(self):
        """#759 item 2 (fail-closed): if the session epoch cannot be advanced,
        the password rotation must abort with nothing changed -- never rotate
        the password while other sessions stay authorized."""
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        pwd_before = self.persisted_pwd_file.read_text(encoding="utf-8")

        other = app_module.app.test_client()
        app_module._AUTH_RATE_LIMITS.clear()
        self.assertEqual(
            other.post("/api/login", json={"username": "admin", "password": old}, headers=self.HEADERS).status_code,
            200,
        )
        self.assertTrue(other.get("/api/auth/me").get_json()["authenticated"])

        with mock.patch.object(app_module, "_bump_session_epoch", return_value=False):
            resp = self.client.post(
                "/api/setup/account",
                json={"current_password": old, "password": "a-fresh-rotation-passphrase-9"},
                headers=self.HEADERS,
            )
        self.assertEqual(resp.status_code, 500, resp.get_json())
        # Password untouched, other session still valid, old password still works.
        self.assertEqual(self.persisted_pwd_file.read_text(encoding="utf-8"), pwd_before)
        self.assertTrue(other.get("/api/auth/me").get_json()["authenticated"])
        app_module._AUTH_RATE_LIMITS.clear()
        self.assertEqual(
            self.client.get("/api/auth/me").get_json()["authenticated"], True
        )

    def test_plaintext_env_password_is_cleared_so_new_hash_takes_effect(self):
        """A non-blank BEETS_WEB_PASSWORD in the process env shadows the
        persisted hash; the endpoint must clear it so the change is real."""
        env_pwd = "env-set-admin-password-32chars!!"
        # Establish a completed, non-first-run install whose effective
        # password comes from the env var.
        self.setup_complete_file.write_text("done", encoding="utf-8")
        self.setup_state_file.write_text("claimed", encoding="utf-8")
        with mock.patch.dict(os.environ, {"BEETS_WEB_PASSWORD": env_pwd}, clear=False):
            self.assertTrue(app_module._check_password_value(env_pwd))
            with self.client.session_transaction() as sess:
                sess["authenticated"] = True
                sess["user"] = "admin"
            new = "fresh-in-app-managed-passphrase-7"
            resp = self.client.post(
                "/api/setup/account",
                json={"current_password": env_pwd, "password": new},
                headers=self.HEADERS,
            )
            self.assertEqual(resp.status_code, 200, resp.get_json())
            # Env var cleared in-process and the new hash is now effective.
            self.assertEqual(os.environ.get("BEETS_WEB_PASSWORD"), "")
            self.assertTrue(app_module._check_password_value(new))
            self.assertFalse(app_module._check_password_value(env_pwd))

    def _second_session(self, password):
        other = app_module.app.test_client()
        app_module._AUTH_RATE_LIMITS.clear()
        login = other.post("/api/login", json={"username": "admin", "password": password}, headers=self.HEADERS)
        self.assertEqual(login.status_code, 200, login.get_json())
        return other

    def test_env_editor_cannot_set_or_clear_browser_password(self):
        """#977: /api/setup/env must not be a second path to the browser
        password that skips the current-password check and session revocation."""
        import backend.auth_service as auth_service
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        other = self._second_session(old)
        stored_hash = self.persisted_pwd_file.read_text(encoding="utf-8")
        epoch_before = auth_service._current_session_epoch()

        attempts = [
            {"variables": {"BEETS_WEB_PASSWORD": "attacker-chosen-passphrase-123"}},
            {"variables": {}, "clear": ["BEETS_WEB_PASSWORD"]},
            {"variables": {"BEETS_WEB_PASSWORD_FILE": "/tmp/pw"}},
            {"variables": {}, "clear": ["BEETS_WEB_PASSWORD_FILE"]},
        ]
        for payload in attempts:
            with self.subTest(payload=payload):
                resp = self.client.post("/api/setup/env", json=payload, headers=self.HEADERS)
                self.assertEqual(resp.status_code, 400, resp.get_json())
                self.assertIn("Settings > Account", resp.get_json()["error"])
                # Password unchanged, still effective, nothing revoked.
                self.assertEqual(self.persisted_pwd_file.read_text(encoding="utf-8"), stored_hash)
                self.assertTrue(app_module._check_password_value(old))
                self.assertEqual(auth_service._current_session_epoch(), epoch_before)
                self.assertTrue(other.get("/api/auth/me").get_json()["authenticated"])
                self.assertTrue(self.client.get("/api/auth/me").get_json()["authenticated"])

        # QA #989: name variants and other password-file keys are refused too
        # (by name validation / the config-layer gate), still writing nothing.
        variant_attempts = [
            {"variables": {"beets_web_password": "attacker-chosen-passphrase-123"}},
            {"variables": {" BEETS_WEB_PASSWORD": "attacker-chosen-passphrase-123"}},
            {"variables": {"BEETS_WEB_PASSWORD ": "attacker-chosen-passphrase-123"}},
            {"variables": {}, "clear": [" BEETS_WEB_PASSWORD"]},
            {"variables": {}, "clear": ["beets_web_password"]},
            {"variables": {"BEETS_WEB_PERSISTED_PASSWORD_FILE": "/tmp/pw"}},
            {"variables": {"BEETS_WEB_INITIAL_PASSWORD_FILE": "/tmp/pw"}},
            {"variables": {}, "clear": ["BEETS_WEB_PERSISTED_PASSWORD_FILE"]},
        ]
        for payload in variant_attempts:
            with self.subTest(payload=payload):
                resp = self.client.post("/api/setup/env", json=payload, headers=self.HEADERS)
                self.assertEqual(resp.status_code, 400, resp.get_json())
                self.assertEqual(self.persisted_pwd_file.read_text(encoding="utf-8"), stored_hash)
                self.assertTrue(app_module._check_password_value(old))
                self.assertEqual(auth_service._current_session_epoch(), epoch_before)
                self.assertTrue(other.get("/api/auth/me").get_json()["authenticated"])

        # The password is reported as not editable in the env editor.
        variables = {v["name"]: v for v in self.client.get("/api/setup/env").get_json()["variables"]}
        self.assertFalse(variables["BEETS_WEB_PASSWORD"]["editable"])

        # Settings > Account still works and still revokes the other session.
        app_module._AUTH_RATE_LIMITS.clear()
        new = "a-brand-new-rotation-passphrase-977"
        resp = self.client.post(
            "/api/setup/account", json={"current_password": old, "password": new}, headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertFalse(other.get("/api/auth/me").get_json()["authenticated"])
        self.assertTrue(self.client.get("/api/auth/me").get_json()["authenticated"])
        self.assertTrue(app_module._check_password_value(new))

    def test_env_editor_password_refusal_does_not_block_other_keys(self):
        """#977: a mixed save is refused as a whole (nothing written), and a
        save without the password still succeeds."""
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        resp = self.client.post(
            "/api/setup/env",
            json={"variables": {"BEETS_WEB_PASSWORD": "attacker-chosen-passphrase-123", "BEETS_WEB_USERNAME": "x"}},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(app_module._check_password_value(old))
        # QA #989: refused as a whole -- the username half was not applied.
        self.assertNotEqual(app_module._security_auth_username(), "x")
        resp = self.client.post(
            "/api/setup/env", json={"variables": {"BEETS_WEB_USERNAME": "renamed-admin"}}, headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(app_module._security_auth_username(), "renamed-admin")
        self.assertTrue(app_module._check_password_value(old))
        resp = self.client.post(
            "/api/setup/env", json={"variables": {"BEETS_WEB_PASSWORD": "********"}}, headers=self.HEADERS,
        )
        # The masked echo of an unchanged secret is ignored, never refused.
        self.assertEqual(resp.status_code, 200, resp.get_json())

    def _unpin_boot_token(self):
        """CI exports BEETS_WEB_AUTH_TOKEN before boot, which pins it (regenerate
        then rightly refuses); these tests model an install where it is not."""
        patcher = mock.patch.object(routes_setup.config_layers, "pinned_by_boot_environment", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _bearer_status(self, token):
        anon = self.client.application.test_client()
        return anon.get("/api/stats", headers={"Authorization": f"Bearer {token}"}).status_code

    def test_env_editor_cannot_set_or_clear_auth_token(self):
        """A session alone must not mint (or remove) the bearer credential:
        it would outlive a password change and the session revocation."""
        import backend.auth_service as auth_service
        self._bootstrap_authenticated()
        before = auth_service._security_auth_token()
        attacker = "attacker-chosen-bearer-token-AAAAAAAAAAAAAAAAAAAAAA"
        attempts = [
            {"variables": {"BEETS_WEB_AUTH_TOKEN": attacker}},
            {"variables": {"BEETS_WEB_AUTH_TOKEN": attacker, "BEETS_WEB_USERNAME": "renamed"}},
            {"variables": {}, "clear": ["BEETS_WEB_AUTH_TOKEN"]},
            {"variables": {"BEETS_WEB_TOKEN": attacker}},
            {"variables": {"beets_web_auth_token": attacker}},
            {"variables": {" BEETS_WEB_AUTH_TOKEN": attacker}},
            {"variables": {"BEETS_WEB_AUTH_TOKEN_FILE": "/tmp/t"}},
        ]
        for payload in attempts:
            with self.subTest(payload=payload):
                resp = self.client.post("/api/setup/env", json=payload, headers=self.HEADERS)
                self.assertEqual(resp.status_code, 400, resp.get_json())
                self.assertEqual(auth_service._security_auth_token(), before)
                self.assertNotEqual(self._bearer_status(attacker), 200)
        self.assertNotEqual(app_module._security_auth_username(), "renamed")
        variables = {v["name"]: v for v in self.client.get("/api/setup/env").get_json()["variables"]}
        self.assertFalse(variables["BEETS_WEB_AUTH_TOKEN"]["editable"])
        # A masked echo of the token beside a real change still saves the change.
        resp = self.client.post(
            "/api/setup/env",
            json={"variables": {"BEETS_WEB_AUTH_TOKEN": "********", "BEETS_WEB_USERNAME": "renamed"}},
            headers=self.HEADERS,
        )
        self.assertEqual(resp.status_code, 200, resp.get_json())

    def test_attacker_session_cannot_plant_bearer_that_survives_password_change(self):
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        attacker = "attacker-chosen-bearer-token-BBBBBBBBBBBBBBBBBBBBBB"
        self.client.post("/api/setup/env", json={"variables": {"BEETS_WEB_AUTH_TOKEN": attacker}}, headers=self.HEADERS)
        resp = self.client.post("/api/setup/auth-token/regenerate", headers=self.HEADERS)
        self.assertEqual(resp.status_code, 401)
        self.assertNotIn("token", resp.get_json())
        owner = self.client.post(
            "/api/setup/account", json={"current_password": old, "password": "owner-new-passphrase-55x"}, headers=self.HEADERS,
        )
        self.assertEqual(owner.status_code, 200, owner.get_json())
        self.assertEqual(self._bearer_status(attacker), 401)

    def test_regenerate_requires_password_reauth(self):
        import backend.auth_service as auth_service
        self._unpin_boot_token()
        old = "correct horse battery staple"
        self._bootstrap_authenticated(password=old)
        before = auth_service._security_auth_token()
        for body in (None, {"password": ""}, {"password": "wrong-passphrase-123456"}, {"password": 12345}):
            with self.subTest(body=body):
                resp = self.client.post("/api/setup/auth-token/regenerate", json=body, headers=self.HEADERS)
                self.assertEqual(resp.status_code, 401, resp.get_json())
                self.assertNotIn("token", resp.get_json() or {})
                self.assertEqual(auth_service._security_auth_token(), before)
        resp = self.client.post("/api/setup/auth-token/regenerate", json={"password": old}, headers=self.HEADERS)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        token = resp.get_json()["token"]
        self.assertEqual(self._bearer_status(token), 200)
        # The password opened the same short re-auth window reveal uses.
        resp = self.client.post("/api/setup/auth-token/regenerate", headers=self.HEADERS)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._bearer_status(token), 401)

    def test_regenerate_without_password_on_token_only_install(self):
        """No browser password: nothing to re-confirm, so the current bearer
        holder can still rotate the token (nobody is locked out)."""
        self._unpin_boot_token()
        token = "token-only-install-bearer-CCCCCCCCCCCCCCCCCCCCCCCCCC"
        with mock.patch.dict(os.environ, {"BEETS_WEB_AUTH_TOKEN": token, "BEETS_WEB_PASSWORD": ""}, clear=False):
            self.assertFalse(routes_setup._reveal_reauth_applicable())
            bearer = self.client.application.test_client()
            resp = bearer.post(
                "/api/setup/auth-token/regenerate",
                headers={"Authorization": f"Bearer {token}", **self.HEADERS},
            )
            self.assertEqual(resp.status_code, 200, resp.get_json())
            self.assertEqual(self._bearer_status(resp.get_json()["token"]), 200)


class MusicBrainzConnectionTestTests(unittest.TestCase):
    """#892 review 8: "Test connections" must not report MusicBrainz ready
    while Beets has not loaded the musicbrainz plugin."""

    def _call(self, diagnostics):
        headers = {"Origin": "http://localhost", "X-Beets-CSRF": "1"}
        with app_module.app.test_request_context("/api/setup/test/musicbrainz", method="POST", headers=headers), \
             mock.patch.object(routes_setup, "_beets_plugin_diagnostics", return_value=diagnostics), \
             mock.patch("urllib.request.urlopen") as urlopen:
            response = routes_setup.setup_test_musicbrainz()
        data = response.get_json() if hasattr(response, "get_json") else response[0].get_json()
        return data, urlopen

    def test_plugin_not_loaded_is_plugin_disabled_without_a_network_call(self):
        note = "Not loaded, so Beets has no metadata source. Add `musicbrainz` to `plugins:`."
        data, urlopen = self._call({"remote_reachable": True, "loaded_plugins": ["web", "webmanager"],
                                    "musicbrainz_cause": "not_listed", "musicbrainz_note": note})
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "plugin_disabled")
        self.assertEqual(data["cause"], "not_listed")
        self.assertIn(note, data["error"])
        urlopen.assert_not_called()

    def test_unknown_plugin_state_is_never_ready(self):
        # #892 QA R4: engine unreachable, or the plugin loader failed.
        cases = {
            "engine unreachable": {"remote_reachable": False, "loaded_plugins": []},
            "loader failed": {"remote_reachable": True, "plugin_loader_ok": False, "loaded_plugins": []},
        }
        for label, diagnostics in cases.items():
            with self.subTest(label):
                data, urlopen = self._call(diagnostics)
                self.assertFalse(data["ok"])
                self.assertEqual(data["status"], "plugin_unknown")
                self.assertIn("Couldn't confirm the MusicBrainz plugin is loaded", data["error"])
                urlopen.assert_not_called()

    def test_loader_failure_is_never_ready_even_with_musicbrainz_loaded(self):
        # #892 QA X1: the wizard must not say "connection successful" while plugin loading is broken.
        data, urlopen = self._call({"remote_reachable": True, "plugin_loader_ok": False,
                                    "loaded_plugins": ["musicbrainz"]})
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "plugin_unknown")
        self.assertIn("plugin loader reported a problem", data["error"])
        urlopen.assert_not_called()

    def test_verification_that_could_not_run_says_so(self):
        # #892 QA N-3: not "the loader reported a problem".
        for loaded in (["musicbrainz"], []):
            with self.subTest(loaded=loaded):
                data, urlopen = self._call({"remote_reachable": True, "plugin_loader_ok": False,
                                            "plugin_verification_failed": True, "loaded_plugins": loaded})
                self.assertEqual(data["status"], "plugin_unknown")
                self.assertIn("plugin verification could not run", data["error"])
                self.assertNotIn("loader reported", data["error"])
                urlopen.assert_not_called()

    def test_loaded_plugin_with_a_healthy_loader_reaches_musicbrainz(self):
        data, urlopen = self._call({"remote_reachable": True, "plugin_loader_ok": True,
                                    "loaded_plugins": ["musicbrainz"]})
        urlopen.assert_called_once()


if __name__ == "__main__":
    unittest.main()
