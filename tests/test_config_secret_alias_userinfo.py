"""Settings config.yaml viewer: two secret leaks.

S-A: a container anchored under a non-secret key and aliased under a secret
key was walked once, as non-secret, so its values were never masked.
S-B: a user-only URL userinfo (``https://TOKEN@host``) was never masked.
"""
import time
import unittest

from backend.config_service import _redact_config_content


class ConfigSecretAliasUserinfoTests(unittest.TestCase):
    def test_list_anchored_non_secret_aliased_under_secret_is_masked(self):
        out = _redact_config_content("data: &v [SECRETXYZ]\npassword: *v\n")
        self.assertNotIn("SECRETXYZ", out)

    def test_dict_anchored_non_secret_aliased_under_secret_is_masked(self):
        out = _redact_config_content("data: &v {a: SECRETXYZ}\nplex:\n  token: *v\n")
        self.assertNotIn("SECRETXYZ", out)

    def test_user_only_url_userinfo_is_masked(self):
        out = _redact_config_content("lyrics:\n  url: https://TOKENXYZ@example.com/x\n")
        self.assertNotIn("TOKENXYZ", out)
        self.assertIn("example.com/x", out)

    def test_user_and_password_userinfo_is_masked_whole(self):
        out = _redact_config_content("lyrics:\n  url: https://USERXYZ:PASSXYZ@example.com/x\n")
        self.assertNotIn("USERXYZ", out)
        self.assertNotIn("PASSXYZ", out)

    def test_mapping_key_under_secret_is_masked_in_viewer(self):
        out = _redact_config_content("token: [{HIDDNXYZ: value}]\nplugins: HIDDNXYZ\n")
        self.assertNotIn("HIDDNXYZ", out)

    def test_mapping_key_under_secret_is_masked_in_plugin_preview(self):
        import tempfile
        from pathlib import Path
        from backend.beets_plugins import preview_recommended_plugins
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.yaml"
            path.write_text("token: [{HIDDNXYZ: value}]\nplugins: HIDDNXYZ\n", encoding="utf-8")
            diff = preview_recommended_plugins(path)["diff"]
        self.assertIn("fetchart", diff)
        self.assertNotIn("HIDDNXYZ", diff)

    def test_billion_laughs_stays_bounded(self):
        lines = ["a0: &a0 [SECRETXYZ, SECRETXYZ]"]
        for i in range(1, 30):
            lines.append(f"a{i}: &a{i} [*a{i-1}, *a{i-1}, *a{i-1}, *a{i-1}]")
        lines.append("password: *a29")
        start = time.monotonic()
        out = _redact_config_content("\n".join(lines) + "\n")
        self.assertLess(time.monotonic() - start, 5.0)
        self.assertNotIn("SECRETXYZ", out)


if __name__ == "__main__":
    unittest.main()
