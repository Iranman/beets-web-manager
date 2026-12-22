"""Settings config.yaml viewer and plugin preview: secret leaks (#896).

S-A: a container anchored under a non-secret key and aliased under a secret
key was walked once, as non-secret, so its values were never masked.
S-B: a URL userinfo with no password (``https://TOKEN@host``) was never
masked. It is now masked by position, so a user name that is also an
ordinary word is not masked anywhere else (QA F1).
F3: mapping keys inside a secret value (any type) are masked where they are
written, never elsewhere.
Sec F3: a valid config that YAML cannot construct (custom tag, complex key)
used to skip the YAML pass; comments with userinfo were never masked.
Sec F5: masking cost was text length x number of secrets.
F5/F6: restoring placeholders on save.
"""
import tempfile
import time
import unittest
from pathlib import Path

from backend.config_layers import _secret_spans
from backend.config_service import (
    ConfigRedactionError,
    ConfigSecretMergeError,
    _redact_config_content,
    _restore_redacted_config_secrets,
)

R = "[REDACTED]"


def _preview(text: str) -> str:
    from backend.beets_plugins import preview_recommended_plugins
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "config.yaml"
        path.write_text(text, encoding="utf-8")
        return preview_recommended_plugins(path)["diff"]


class ConfigSecretLeakTests(unittest.TestCase):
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

    def test_mapping_key_under_secret_is_masked_where_written(self):
        out = _redact_config_content("x: {secret: [{HIDDNXYZ: 1}]}\n")
        self.assertNotIn("HIDDNXYZ", out)
        self.assertIn("x: {secret:", out)

    def test_mapping_key_aliased_under_secret_is_masked_at_the_anchor(self):
        out = _redact_config_content("d: &d {HIDDNXYZ: 1}\nx: {token: *d}\n")
        self.assertNotIn("HIDDNXYZ", out)

    def test_non_string_key_under_secret_is_masked_where_written(self):
        out = _redact_config_content("x: {token: {12345678: v}}\ny: 1\n")
        self.assertNotIn("12345678", out)
        self.assertIn("y: 1", out)

    def test_userinfo_in_comment_is_masked(self):
        for text in ("# https://TOKENXYZ@h/p\nx: 1\n", "# https://u:TOKENXYZ@h/p\nx: 1\n"):
            with self.subTest(text=text):
                self.assertNotIn("TOKENXYZ", _redact_config_content(text))

    def test_userinfo_in_comment_is_masked_in_plugin_preview(self):
        diff = _preview("plugins: chroma  # see https://TOKENXYZ@example.com/x\n")
        self.assertIn("fetchart", diff)
        self.assertNotIn("TOKENXYZ", diff)

    def test_config_yaml_cannot_construct_is_still_masked(self):
        for text in ("x: !foo {token: SECRETXYZ}\n", "data: {[a, b]: c}\nplugins: {password: SECRETXYZ}\n"):
            with self.subTest(text=text):
                self.assertNotIn("SECRETXYZ", _redact_config_content(text))

    def test_not_yaml_at_all_masks_secret_keys_by_line(self):
        out = _redact_config_content("x: {token: SECRETXYZ, a: [\nz: {auth:\n    SECRET2XYZ}\nbad: [\n")
        self.assertNotIn("SECRETXYZ", out)
        self.assertNotIn("SECRET2XYZ", out)

    def test_escaped_copy_of_a_literal_secret_fails_closed(self):
        with self.assertRaises(ConfigRedactionError):
            _redact_config_content('data: &v ["SECRET\\u0058YZ", SECRETXYZ]\npassword: *v\n')

    def test_billion_laughs_stays_bounded(self):
        lines = ["a0: &a0 [SECRETXYZ, SECRETXYZ]"]
        for i in range(1, 30):
            lines.append(f"a{i}: &a{i} [*a{i-1}, *a{i-1}, *a{i-1}, *a{i-1}]")
        lines.append("password: *a29")
        start = time.monotonic()
        out = _redact_config_content("\n".join(lines) + "\n")
        self.assertLess(time.monotonic() - start, 5.0)
        self.assertNotIn("SECRETXYZ", out)

    def test_merge_key_bomb_stays_bounded(self):
        lines = ["a0: &a0 {x: y}"] + [f"a{i}: &a{i} {{<<: [*a{i-1}, *a{i-1}]}}" for i in range(1, 30)]
        start = time.monotonic()
        _redact_config_content("\n".join(lines) + "\n")
        self.assertLess(time.monotonic() - start, 5.0)


class NoCollateralMaskingTests(unittest.TestCase):
    """QA F1: a user name or a key inside a secret is masked only where it
    is written, never wherever the same word appears."""

    def test_music_userinfo_keeps_directory(self):
        out = _redact_config_content("directory: /music\nsubsonic:\n  url: https://music@nas:4533\n")
        self.assertIn("directory: /music\n", out)
        self.assertIn("https://" + R + "@nas:4533", out)

    def test_admin_userinfo_keeps_user_line(self):
        out = _redact_config_content("subsonic:\n  url: https://admin@host\n  user: admin\n")
        self.assertIn("  user: admin\n", out)
        self.assertNotIn("https://admin@", out)

    def test_user_userinfo_masks_no_key_name(self):
        text = "lastfm:\n  user: myuser\nusername_hint: x\nsubsonic:\n  url: https://user@host/\n"
        out = _redact_config_content(text)
        self.assertIn("  user: myuser\n", out)
        self.assertIn("username_hint: x\n", out)

    def test_key_under_secret_keeps_directory(self):
        out = _redact_config_content("token: [{music: v}]\ndirectory: /music\n")
        self.assertIn("directory: /music\n", out)

    def test_keys_in_auth_block_mask_no_key_name_elsewhere(self):
        text = "auth:\n  user: me\n  password: hunter22\nlastfm:\n  user: bob\n"
        out = _redact_config_content(text)
        self.assertIn("  user: bob\n", out)
        self.assertEqual(_restore_redacted_config_secrets(out, text), text)


class MaskingCostTests(unittest.TestCase):
    """Sec F5: one pass over the text, however many secrets there are."""

    def test_many_secrets_one_pass(self):
        secrets = [f"TOK{i:08d}" for i in range(20000)]
        text = "".join(f"s: {s}\n" for s in secrets)
        start = time.monotonic()
        spans = _secret_spans(text, secrets)
        self.assertLess(time.monotonic() - start, 3.0)
        self.assertEqual(len(spans), 20000)

    def test_overlapping_secrets_are_masked_whole(self):
        self.assertEqual(_secret_spans("xxabcdefghxx", ["abcd", "cdefgh"]), [(2, 10)])

    def test_twenty_thousand_keys_under_auth(self):
        n = 20000
        text = ("x: {auth: {" + ", ".join(f"KEY{i:08d}: v" for i in range(n)) + "}}\n"
                + "".join(f"y{i}: z\n" for i in range(n)))
        start = time.monotonic()
        out = _redact_config_content(text)
        self.assertLess(time.monotonic() - start, 30.0)
        self.assertNotIn("KEY00000001", out)
        self.assertIn("y19999: z\n", out)

    def test_oversized_config_is_refused_with_a_plain_message(self):
        with self.assertRaises(ConfigRedactionError) as ctx:
            _redact_config_content("x: 1\n" * 1_000_001)
        self.assertIn("too large", str(ctx.exception))


class RestorePlaceholderTests(unittest.TestCase):
    def test_masked_line_identical_to_a_literal_line_is_refused(self):
        """F5: the literal [REDACTED] line must not stand in for a masked one."""
        stored = "urls:\n  - https://TOKENABC@example.com\n  - https://" + R + "@example.com\n"
        shown = _redact_config_content(stored)
        self.assertNotIn("TOKENABC", shown)
        with self.assertRaises(ConfigSecretMergeError):
            _restore_redacted_config_secrets(shown, stored)

    def test_literal_placeholder_line_alone_still_saves(self):
        stored = "note: see " + R + " here\nplex:\n  token: abcdef123\n"
        shown = _redact_config_content(stored)
        self.assertEqual(_restore_redacted_config_secrets(shown, stored), stored)

    def test_refusal_names_every_line(self):
        """F6: the user is told which lines to retype."""
        stored = "a: 1\nlyrics:\n  url: https://TOKENABC@example.com\nplex:\n  token: abcdef123\n"
        shown = _redact_config_content(stored).replace('token: "' + R + '"', 'token: "x' + R + '"')
        with self.assertRaises(ConfigSecretMergeError) as ctx:
            _restore_redacted_config_secrets(shown, stored)
        self.assertEqual(ctx.exception.error_code, "config_redacted_placeholder")
        self.assertIn("line 3", str(ctx.exception))
        self.assertIn("line 5 (plex.token)", str(ctx.exception))

    def test_literal_line_inside_a_secret_block_does_not_count(self):
        """B1: the literal copy sits in a collapsed secret block, so the counts
        matched (1 = 1) and an unchanged save wrote [REDACTED] over the token."""
        stored = "token:\n  - https://" + R + "@host\nlyrics:\n  - https://TOKENXYZ@host\n"
        shown = _redact_config_content(stored)
        self.assertNotIn("TOKENXYZ", shown)
        with self.assertRaises(ConfigSecretMergeError) as ctx:
            _restore_redacted_config_secrets(shown, stored)
        self.assertIn("line 3", str(ctx.exception))  # the lyrics URL in the shown text

    def test_many_placeholder_lines_restore_quickly(self):
        """N5: the counts are computed once per save, not once per line."""
        stored = "urls:\n" + "".join(f"  - https://TOKEN{i:04d}@host{i}\n" for i in range(200))
        stored += "notes:\n" + "".join(f"  - n{i} {R}\n" for i in range(200))
        stored += "".join(f"filler{i}: value {i}\n" for i in range(3000))
        shown = _redact_config_content(stored)
        # No secret block collapses here, so line i of shown is line i of stored.
        retyped = "".join(
            (s if line.startswith("  - https://") else line) + "\n"
            for line, s in zip(shown.splitlines(), stored.splitlines())
        )
        start = time.monotonic()
        self.assertEqual(_restore_redacted_config_secrets(retyped, stored), stored)
        with self.assertRaises(ConfigSecretMergeError):
            _restore_redacted_config_secrets(shown, stored)
        self.assertLess(time.monotonic() - start, 8.0)

    def test_secret_inside_the_placeholder_text_keeps_secret_lines_restorable(self):
        """QA N3: a secret that is a substring of "[REDACTED]" must not break
        the placeholder of an untouched secret line."""
        stored = "lyrics:\n  url: https://TOKENXYZ@host\nplex:\n  password: EDAC\n"
        shown = _redact_config_content(stored)
        self.assertIn('password: "' + R + '"', shown)
        retyped = shown.replace("https://" + R + "@host", "https://TOKENXYZ@host")
        self.assertEqual(_restore_redacted_config_secrets(retyped, stored), stored)


class PlaceholderTouchingSecretTests(unittest.TestCase):
    """N7: an occurrence touching an existing placeholder was dropped whole,
    leaving the secret text outside the placeholder visible (main masked it)."""

    def test_secret_around_a_placeholder_is_masked(self):
        out = _redact_config_content('a: &v "abc' + R + 'xyz"\ntoken: *v\n')
        self.assertNotIn("abc", out)
        self.assertNotIn("xyz", out)

    def test_secret_overlapping_a_placeholder_is_masked(self):
        out = _redact_config_content('password: "ED]hunter22"\nnote: "' + R + 'hunter22"\n')
        self.assertNotIn("hunter22", out)

    def test_secret_after_a_placeholder_is_masked(self):
        out = _redact_config_content('data: &v "' + R + 'SECRETXYZ"\npassword: *v\n')
        self.assertNotIn("SECRETXYZ", out)


class LineBreakAndQuoteTests(unittest.TestCase):
    def test_key_on_a_line_with_unicode_line_breaks_is_masked(self):
        """N1: shown was split with splitlines(), the original on "\\n"."""
        for sep in ("\u2028", "\u2029", "\u0085", "\r"):
            with self.subTest(sep=repr(sep)):
                out = _redact_config_content(f"a: 1{sep}x: {{token: {{HIDDNXYZ: 1}}}}\n")
                self.assertNotIn("HIDDNXYZ", out)

    def test_apostrophe_in_password_is_masked_in_viewer(self):
        """#892 G5: a quote ended the URL authority, so no userinfo was found."""
        out = _redact_config_content("lyrics:\n  url: https://user:SE'CRETXYZ@host\n")
        self.assertNotIn("CRETXYZ", out)

    def test_apostrophe_in_password_is_a_secret_value(self):
        from backend.config_layers import config_secret_values
        self.assertIn("SE'CRETXYZ", config_secret_values("url: https://user:SE'CRETXYZ@host\n"))

    def test_apostrophe_in_password_is_masked_by_the_preview_line_masker(self):
        from backend.beets_plugins import _mask_url_userinfo
        for body in ("url: https://user:SE'CRETXYZ@host", 'url: https://user:SE"CRETXYZ@host'):
            with self.subTest(body=body):
                self.assertNotIn("CRETXYZ", _mask_url_userinfo(body))


if __name__ == "__main__":
    unittest.main()
