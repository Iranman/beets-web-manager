"""A percent-encoded secret in a URL query is masked as written (train-1)."""
import unittest

from backend import beets_plugins
from backend.config_service import (
    ConfigRedactionError, ConfigSecretMergeError, _redact_config_content, _restore_redacted_config_secrets,
)

ENCODED = {
    "%73": ("very%73ecretvalue", "verysecretvalue"),
    "%2B": ("abc%2Bdef%40ghijkl", "abc+def@ghijkl"),
    "%2b mixed case": ("abc%2bdef%40Ghijkl", "abc+def@Ghijkl"),
    "partly encoded": ("plainpart%41ndmore", "plainpartAndmore"),
    "plus as space": ("two+words+secretvalue", "two words secretvalue"),
}


def _config(raw: str) -> str:
    return (f"lidarr:\n  url: http://lidarr:8686/api?page=1&apikey={raw}#top\n"
            "plex:\n  token: plexsecretvalue\nplugins: fetchart\n")


def _fragments(raw: str):
    # Every 6-char piece of the written secret, so a half-masked value fails too.
    return {raw[i:i + 6] for i in range(len(raw) - 5)}


class EncodedQuerySecretTests(unittest.TestCase):
    def test_viewer_masks_encoded_query_secret(self):
        for name, (raw, decoded) in ENCODED.items():
            with self.subTest(name):
                shown = _redact_config_content(_config(raw))
                for piece in _fragments(raw) | {decoded}:
                    self.assertNotIn(piece, shown)
                self.assertIn("apikey=[REDACTED]#top", shown)
                self.assertIn("page=1", shown)
                self.assertNotIn("plexsecretvalue", shown)

    def test_preview_diff_masks_encoded_query_secret(self):
        for name, (raw, decoded) in ENCODED.items():
            with self.subTest(name):
                text = _config(raw)
                diff = beets_plugins._preview_diff(text, text.replace("page=1", "page=2"))
                self.assertIn("apikey=********#top", diff)
                for piece in _fragments(raw) | {decoded}:
                    self.assertNotIn(piece, diff)

    def test_other_query_forms_are_masked_where_written(self):
        cases = {
            "decoded copy elsewhere": "u: http://h/?apikey=very%73ecretvalue\nnote: verysecretvalue\n",
            "semicolon separator": "u: http://h/?page=1;apikey=secretvalue99\n",
            "in a comment": "u: http://h/ # http://h/?apikey=secretvalue99\n",
            "short value": "u: http://h/?apikey=abc\n",
        }
        for name, text in cases.items():
            with self.subTest(name):
                shown = _redact_config_content(text)
                diff = beets_plugins._preview_diff(text, text.replace("http://h/", "http://g/"))
                for out in (shown, diff):
                    for leaked in ("verysecretvalue", "very%73ecretvalue", "secretvalue99", "=abc"):
                        self.assertNotIn(leaked, out)
        self.assertIn("page=1;apikey=[REDACTED]", _redact_config_content(cases["semicolon separator"]))

    def test_non_secret_query_fields_are_kept(self):
        text = "u: http://h/?page=1&sort=name;view=all\n"
        self.assertEqual(_redact_config_content(text), text)

    def test_encoded_name_is_still_a_secret_name(self):
        shown = _redact_config_content("u: http://h/?ap%69key=hiddenvalue99\n")
        self.assertNotIn("hiddenvalue99", shown)

    def test_yaml_escaped_query_secret_fails_closed(self):
        # Written through a YAML escape or folded over lines, the value is
        # not in the text as one piece: refuse rather than half-mask it.
        for text in ('u: "http://h/?apikey=very\\x25secretvalue"\n',
                     'u: "http://h/?apikey=very\\\n  secretvalue"\n',
                     "u: >-\n  http://h/?apikey=very\n  secretvalue\n"):
            with self.subTest(text), self.assertRaises(ConfigRedactionError):
                _redact_config_content(text)
            diff = beets_plugins._preview_diff(text, text + "plugins: web\n")
            self.assertNotIn("secretvalue", diff)

    def test_saving_masked_view_never_writes_the_placeholder(self):
        raw, _decoded = ENCODED["%73"]
        stored = _config(raw)
        shown = _redact_config_content(stored)
        # The URL line cannot be mapped back: refused, nothing written.
        with self.assertRaises(ConfigSecretMergeError):
            _restore_redacted_config_secrets(shown, stored)
        # Retyping that line restores the other secrets from disk.
        retyped = shown.replace("apikey=[REDACTED]", f"apikey={raw}")
        self.assertEqual(_restore_redacted_config_secrets(retyped, stored), stored)


if __name__ == "__main__":
    unittest.main()
