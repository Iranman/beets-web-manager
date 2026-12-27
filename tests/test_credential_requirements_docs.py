"""Community C6: the documented credential rules match the code, and no
parameterless GET /api endpoint, nor the log, ever returns a configured
credential value."""
import io
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:  # ARCH-001: patch app.py and the modules extracted from it
    from _app_family import patch_app_family  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_family import patch_app_family  # noqa: E402

# app.py needs this at import when this module runs alone (same as test_plex_sync_service).
os.environ.setdefault("WEB_MANAGER_DATA_DIR", str(Path(tempfile.gettempdir()) / "bwm-test-data-credential-docs"))

ROOT = Path(__file__).resolve().parents[1]
CONFIGURATION = (ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")


class DocumentedRulesMatchCodeTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"BEETS_WEB_PASSWORD_MIN_LENGTH": "", "BEETS_WEB_AUTH_MIN_LENGTH": ""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_placeholder_list_matches(self):
        from backend import auth_service
        section = CONFIGURATION.split("### Rules the server enforces", 1)[1].split("###", 1)[0]
        for word in auth_service._PLACEHOLDER_AUTH_SECRETS:
            self.assertIn(f"`{word}`", section, word)

    def test_documented_defaults_and_rules(self):
        from backend import auth_service
        self.assertEqual(auth_service._browser_password_min_length(), 16)
        self.assertEqual(auth_service._MIN_AUTH_SECRET_LENGTH, 32)
        ok = "correct horse battery staple"
        self.assertTrue(auth_service._browser_password_is_usable(ok))  # no classes required
        self.assertFalse(auth_service._browser_password_is_usable("a" * 15))
        self.assertFalse(auth_service._browser_password_is_usable(ok + "?"))
        self.assertFalse(auth_service._browser_password_is_usable(ok + "${X}"))
        self.assertFalse(auth_service._browser_password_is_usable("please-changeme-now-1234"))
        self.assertFalse(auth_service._auth_secret_is_usable("x" * 31))
        self.assertEqual(len(auth_service.generate_secure_auth_token()), 43)


class DocumentedComposeForwardingTests(unittest.TestCase):
    """CONFIGURATION.md names which credential variables the stack .env reaches."""

    def test_forwarded_list_matches_compose_files(self):
        forwarded = ("BEETS_WEB_USERNAME", "BEETS_WEB_PASSWORD", "BEETS_WEB_AUTH_TOKEN",
                     "BEETS_WEB_AUTH_DISABLED", "BEETS_TRUSTED_PROXIES")
        not_forwarded = ("BEETS_WEB_SECRET_KEY", "BEETS_WEB_SESSION_COOKIE_SECURE",
                         "BEETS_WEB_PASSWORD_MIN_LENGTH", "BEETS_WEB_AUTH_MIN_LENGTH")
        for name in ("docker-compose.yml", "docker-compose.full.yml", "docker-compose.dev.yml"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotIn("env_file", text, name)
            for key in forwarded:
                self.assertIn(f"{key}: ${{{key}", text, f"{name} {key}")
            for key in not_forwarded:
                self.assertNotIn(f"{key}:", text, f"{name} {key}")
        for key in forwarded + not_forwarded:
            self.assertIn(f"`{key}`", CONFIGURATION.split("**Which of these the stack `.env` can set.**", 1)[1].split("\n\n", 1)[0])


_SENTINELS = {
    "BEETS_WEB_AUTH_TOKEN": "c6tokSENTINEL0000000000000000000000000000001",
    "BEETS_WEB_PASSWORD": "c6pwdSENTINEL00000000002",
    "LIDARR_API_KEY": "c6lidarrSENTINEL000003",
    "SLSKD_API_KEY": "c6slskdSENTINEL0000004",
    "PLEX_TOKEN": "c6plexSENTINEL00000005",
    "ACOUSTID_API_KEY": "c6acoustSENTINEL00006",
    "OPENAI_API_KEY": "c6openaiSENTINEL00007",
    "DISCOGS_TOKEN": "c6discogsSENTINEL0008",
    "LISTENBRAINZ_TOKEN": "c6lbSENTINEL000000009",
}
# Streams and media, plus /api/wanted/lidarr, which starts a job (202).
_SKIP_PARTS = ("stream", "events", "download", "art", "audio", "play", "/api/wanted/lidarr")


class NoCredentialInGetResponsesTests(unittest.TestCase):
    def test_every_parameterless_api_get_masks_credentials(self):
        import app as app_module

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, dict(_SENTINELS, BEETS_WEB_AUTH_DISABLED="0", WEB_MANAGER_DATA_DIR=tmp)), \
                patch_app_family(app_module, "WEB_MANAGER_DATA_DIR", Path(tmp)), \
                patch_app_family(app_module, "_GENERATED_AUTH_TOKEN_FILE", Path(tmp) / ".auth_token"):
            buf = io.StringIO()
            handler = logging.StreamHandler(buf)
            root = logging.getLogger()
            root.addHandler(handler)
            self.addCleanup(root.removeHandler, handler)
            app_module.app.config["TESTING"] = True
            app_module._AUTH_RATE_LIMITS.clear()
            client = app_module.app.test_client()
            headers = {"Authorization": "Bearer " + _SENTINELS["BEETS_WEB_AUTH_TOKEN"]}
            checked = 0
            for rule in app_module.app.url_map.iter_rules():
                if "GET" not in rule.methods or rule.arguments or not rule.rule.startswith("/api"):
                    continue
                if any(part in rule.rule for part in _SKIP_PARTS):
                    continue
                body = client.get(rule.rule, headers=headers).get_data(as_text=True)
                checked += 1
                for name, value in _SENTINELS.items():
                    self.assertNotIn(value, body, f"{name} leaked by GET {rule.rule}")
            self.assertGreater(checked, 30)
            logs = buf.getvalue()
            for name, value in _SENTINELS.items():
                self.assertNotIn(value, logs, f"{name} leaked into the log")


if __name__ == "__main__":
    unittest.main()
