"""Error-surfacing for submission provider failures.

Two swallow sites previously hid the real cause behind a generic string and
logged only the exception TYPE name:

  A. routes_submissions.submission_reference_url() -- a yt-dlp RuntimeError
     (e.g. YouTube bot/sign-in gating) became "Could not extract metadata
     from this URL." with "RuntimeError" the only thing logged.
  B. backend.missing_mb_batch.prove_row() -- a MusicBrainz ProviderError
     became a bare "... failed: ProviderError" with no detail.

These tests assert the real (scrubbed) cause now reaches the user and the
logs, while the generic fallback still applies to genuinely unexpected types
and the CodeQL #34 sanitization for non-yt-dlp sources is preserved.
"""
import json
import unittest
from unittest import mock

import app as app_module
import routes_submissions
from routes_submissions import _reference_url_error_message, _YtdlpUnsupportedUrlError

import backend.missing_mb_batch as mb
from backend.provider_boundary import ProviderError, ProviderOutcome

try:
    import test_missing_mb_batch as base
except ImportError:  # pragma: no cover
    import tests.test_missing_mb_batch as base


_BOT_MESSAGE = ("[youtube] eH_yVTVJw3I: Sign in to confirm you're not a bot. "
                "Use --cookies-from-browser or --cookies for the authentication.")


class ReferenceUrlMessageMappingTests(unittest.TestCase):
    def test_bot_gate_detail_maps_to_youtube_signin_message(self):
        msg = _reference_url_error_message(RuntimeError(_BOT_MESSAGE), _BOT_MESSAGE)
        self.assertIn("YouTube is requiring sign-in", msg)
        self.assertIn("MusicBrainz, Discogs, or Bandcamp", msg)

    def test_unsupported_url_error_maps_to_actionable_message(self):
        ex = _YtdlpUnsupportedUrlError("Unsupported URL for yt-dlp metadata extraction.")
        msg = _reference_url_error_message(ex, str(ex))
        self.assertIn("isn't supported", msg)
        self.assertIn("MusicBrainz, Discogs, or Bandcamp", msg)

    def test_generic_detail_is_appended_not_discarded(self):
        msg = _reference_url_error_message(RuntimeError("video is private"), "video is private")
        self.assertEqual(msg, "Could not extract metadata from this URL: video is private")

    def test_empty_detail_falls_back_to_generic(self):
        self.assertEqual(_reference_url_error_message(RuntimeError(), ""),
                         "Could not extract metadata from this URL.")


class ReferenceUrlEndpointSurfacingTests(unittest.TestCase):
    def _call(self, source, exc):
        payload = {"url": "https://www.youtube.com/watch?v=eH_yVTVJw3I", "album_id": 1}
        with app_module.app.test_request_context(
            "/api/submissions/reference-url", method="POST",
            data=json.dumps(payload), content_type="application/json",
        ), mock.patch.object(routes_submissions, "_validate_reference_url", return_value=payload["url"]), \
           mock.patch.object(routes_submissions, "_reference_url_source", return_value=source), \
           mock.patch.object(routes_submissions, "_extract_ytdlp_info", side_effect=exc), \
           mock.patch.object(routes_submissions, "_submission_draft", return_value={}), \
           mock.patch.object(routes_submissions, "_save_submission_draft", return_value={}), \
           self.assertLogs(routes_submissions.app.logger, level="WARNING") as logs:
            response = routes_submissions.submission_reference_url()
        data = response.get_json() if hasattr(response, "get_json") else response[0].get_json()
        return data, "\n".join(logs.output)

    def test_youtube_bot_gate_surfaces_signin_message_and_logs_full_detail(self):
        data, log_text = self._call("youtube", RuntimeError(_BOT_MESSAGE))
        self.assertEqual(data["reference"]["status"], "error")
        self.assertIn("YouTube is requiring sign-in", data["reference"]["error"])
        # Full real cause reaches the logs (not just "RuntimeError").
        self.assertIn("Sign in to confirm", log_text)

    def test_unsupported_url_surfaces_actionable_message(self):
        data, _ = self._call("bandcamp", _YtdlpUnsupportedUrlError("Unsupported URL for yt-dlp metadata extraction."))
        self.assertIn("isn't supported", data["reference"]["error"])

    def test_credential_like_text_is_scrubbed_from_surfaced_error(self):
        leak = "extraction failed token=SECRETVALUE for https://user:pw@host/x"
        data, log_text = self._call("youtube", RuntimeError(leak))
        blob = json.dumps(data) + log_text
        self.assertNotIn("SECRETVALUE", blob)
        self.assertNotIn("user:pw@host", blob)

    def test_unexpected_exception_type_keeps_generic_fallback(self):
        # Not a RuntimeError/_YtdlpUnsupportedUrlError -> final except Exception.
        data, log_text = self._call("youtube", TypeError("boom internal detail"))
        self.assertEqual(data["reference"]["error"], "Could not extract metadata from this URL.")
        self.assertNotIn("boom internal detail", log_text)

    def test_non_ytdlp_source_runtimeerror_stays_generic(self):
        # A RuntimeError from a non-yt-dlp branch (here MusicBrainz, via
        # _extract_release_input) may carry unsafe text: keep the fixed
        # message (CodeQL #34) and log only the type name.
        payload = {"url": "https://musicbrainz.org/release/" + "a" * 8 + "-0000-0000-0000-" + "b" * 12, "album_id": 1}
        with app_module.app.test_request_context(
            "/api/submissions/reference-url", method="POST",
            data=json.dumps(payload), content_type="application/json",
        ), mock.patch.object(routes_submissions, "_validate_reference_url", return_value=payload["url"]), \
           mock.patch.object(routes_submissions, "_reference_url_source", return_value="musicbrainz"), \
           mock.patch.object(routes_submissions, "_extract_release_input",
                             side_effect=RuntimeError("LEAK /internal/path detail")), \
           mock.patch.object(routes_submissions, "_submission_draft", return_value={}), \
           mock.patch.object(routes_submissions, "_save_submission_draft", return_value={}), \
           self.assertLogs(routes_submissions.app.logger, level="WARNING") as logs:
            response = routes_submissions.submission_reference_url()
        data = response.get_json() if hasattr(response, "get_json") else response[0].get_json()
        log_text = "\n".join(logs.output)
        self.assertEqual(data["reference"]["error"], "Could not extract metadata from this URL.")
        self.assertNotIn("/internal/path", log_text)
        self.assertNotIn("/internal/path", json.dumps(data))


class MissingMbBatchEvidenceDetailTests(base._Case):
    def setUp(self):
        self.w = base._World(self)

    def test_provider_error_detail_reaches_log_not_just_type_name(self):
        row = self.w.add_album(1)
        err = ProviderError(ProviderOutcome.UNAVAILABLE, "HTTP 503 from MusicBrainz", status_code=503)
        with mock.patch.object(mb, "prove_album", side_effect=err), \
                self.assertLogs(mb._app_logger, level="WARNING") as logs:
            proof = mb.prove_row(row)
        self.assertEqual(proof["reasons"], ["evidence_unavailable"])
        log_text = "\n".join(logs.output)
        self.assertIn("ProviderError", log_text)
        self.assertIn("HTTP 503 from MusicBrainz", log_text)


if __name__ == "__main__":
    unittest.main()
