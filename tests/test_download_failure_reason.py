"""Why a download failed, in honest words (production v0.19.0 jobs 2afbca7a, bd0e9532).

A Soulseek search that worked but holds no requested track is not a source
failure; a missing-track job says "track", not "album"; provider_failed is
kept for a source that itself failed. Sentences carry only fixed text,
counts, requested titles and source labels, never provider text.
"""
import socket
import types
import unittest
import urllib.error
from unittest import mock

import tests.test_acquisition_queue_cache as base

acq = batch_model = slskd_service = None


def setUpModule():
    global acq, batch_model, slskd_service
    base.setUpModule()
    acq = base.acq
    import backend.acquisition_batch as batch_model
    import backend.slskd_service as slskd_service


PEER_TEXT = ("Best Soulseek candidate only matched 0/1 requested missing track(s) (1.02) "
             "(top wanted matches: @kevinb721:0 match(es), @jandor64:0 match(es))")


def _not_shared(titles=("Jr. Gong the Dreadful",), responses=27):
    return slskd_service.SoulseekTrackNotShared(list(titles), responses, PEER_TEXT)


def _chain(outer_text, cause, **attrs):
    """``outer_text`` raised from ``cause``, with attributes, as the run raises it."""
    try:
        try:
            raise cause
        except Exception as inner:
            outer = RuntimeError(outer_text)
            for k, v in attrs.items():
                setattr(outer, k, v)
            raise outer from inner
    except RuntimeError as exc:
        return exc


class FailureCodeTests(unittest.TestCase):
    def test_no_peer_shares_the_track(self):
        """Job 2afbca7a: 27 responses, none with the track, fallback off."""
        exc = _not_shared()
        exc.fallback, exc.fallback_labels = "off", ["YouTube", "SoundCloud"]
        code = acq.download_failure_code(exc, track_mode=True)
        self.assertEqual(code, "no_peer_has_track")
        self.assertEqual(
            acq.download_failure_summary(exc, code),
            "No Soulseek user shares 'Jr. Gong the Dreadful'. 27 Soulseek responses checked. "
            "Fallback sources (YouTube, SoundCloud) are off for this download, so they were not tried.")

    def test_no_peer_shares_it_and_the_fallbacks_were_tried(self):
        exc = _chain("SLSKD failed: x; direct-source fallback also failed: YouTube: no", _not_shared(responses=1),
                     fallback="tried", fallback_labels=["YouTube", "SoundCloud"])
        code = acq.download_failure_code(exc, track_mode=True)
        self.assertEqual(code, "no_peer_has_track")
        self.assertEqual(acq.download_failure_summary(exc, code),
                         "No Soulseek user shares 'Jr. Gong the Dreadful'. 1 Soulseek response checked. "
                         "YouTube, SoundCloud were also tried.")

    def test_no_fallback_available(self):
        exc = _chain("SLSKD failed: x; no direct-source fallback is available", _not_shared(), fallback="unavailable")
        self.assertTrue(acq.download_failure_summary(exc, acq.download_failure_code(exc, track_mode=True))
                        .endswith(" No fallback source is available."))

    def test_peers_that_had_it_failed_is_a_track_level_no_results(self):
        """Job bd0e9532: five peers had it and failed; the rest did not have it."""
        exhausted = _chain("SLSKD could not find a usable candidate after 5 failed candidate(s): " + PEER_TEXT,
                           _not_shared(("The Big Blue",), 17), failed_candidates=5)
        exc = _chain(f"SLSKD failed: {exhausted}; direct-source fallback also failed: YouTube: y", exhausted,
                     fallback="tried", fallback_labels=["YouTube", "SoundCloud"])
        code = acq.download_failure_code(exc, track_mode=True)
        self.assertEqual(code, "no_track_results")
        self.assertEqual(acq.download_failure_summary(exc, code),
                         "No download source had a usable copy of 'The Big Blue'. 5 Soulseek copies failed. "
                         "YouTube, SoundCloud were also tried.")

    def test_track_mode_says_track_not_album(self):
        exc = RuntimeError("No Soulseek results for 'A B'")
        self.assertEqual(acq.download_failure_code(exc), "no_results")
        self.assertEqual(acq.download_failure_code(exc, track_mode=True), "no_track_results")
        self.assertEqual(acq.download_failure_summary(exc, "no_track_results", ["Song A", "Song B"]),
                         "No download source had a usable copy of 'Song A', 'Song B'.")
        self.assertEqual(acq.download_failure_summary(exc, "no_track_results"),
                         batch_model.failure_reason("no_track_results"))
        self.assertNotIn("album", batch_model.failure_reason("no_track_results"))

    def test_many_titles_are_shortened(self):
        exc = _not_shared(("a", "b", "c", "d", "e"))
        self.assertTrue(acq.download_failure_summary(exc, "no_peer_has_track")
                        .startswith("No Soulseek user shares 'a', 'b', 'c' and 2 more."))

    def test_a_source_name_alone_is_not_a_provider_failure(self):
        for text, code in [
            (PEER_TEXT, "download_failed"),
            ("Best Soulseek candidate only has 3/12 audio file(s); refusing incomplete album candidate", "no_results"),
            ("yt-dlp: no missing tracks downloaded", "no_results"),
            ("SoundCloud: no SoundCloud result downloaded", "no_results"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(acq.download_failure_code(RuntimeError(text)), code)

    def test_real_provider_errors_stay_provider_failed(self):
        for exc in [
            RuntimeError("slskd is unavailable; the search could not be completed."),
            RuntimeError("SLSKD failed: HTTP 500; no direct-source fallback is available"),
            RuntimeError("SLSKD failed: HTTP Error 401: Unauthorized"),
            RuntimeError("SLSKD failed: <urlopen error [Errno 111] Connection refused>"),
            RuntimeError("yt-dlp: read timed out"),
            _chain("SLSKD search failed", urllib.error.URLError("x")),
            _chain("SLSKD search failed", socket.timeout()),
        ]:
            with self.subTest(exc=str(exc)):
                self.assertEqual(acq.download_failure_code(exc), "provider_failed")

    def test_the_sentence_never_carries_provider_text(self):
        exc = _not_shared()
        summary = acq.download_failure_summary(exc, acq.download_failure_code(exc))
        self.assertNotIn("@", summary)
        self.assertNotIn("kevinb721", summary)
        for code in ("provider_failed", "no_results", "verification_failed"):
            self.assertEqual(acq.download_failure_summary(RuntimeError("@peer /music/x"), code),
                             batch_model.failure_reason(code))


class FailureContractTests(unittest.TestCase):
    def test_the_job_state_names_the_track(self):
        states = []

        def run(log, cancel_event, update_state):
            exc = _not_shared(())
            exc.fallback = "off"
            raise exc
        job = acq._with_failure_contract(run, [{"disc": 1, "track": 2, "title": "Jr. Gong the Dreadful"}])
        log = []
        with self.assertRaises(RuntimeError):
            job(log, None, lambda **kw: states.append(kw))
        self.assertEqual(states[-1]["error_code"], "no_peer_has_track")
        self.assertEqual(states[-1]["error_summary"],
                         "No Soulseek user shares 'Jr. Gong the Dreadful'. 27 Soulseek responses checked. "
                         "Fallback sources are off for this download.")
        self.assertIn("[download] Stopped: no_peer_has_track", log)

    def test_fallback_off_is_recorded_on_the_slskd_error(self):
        run = types.SimpleNamespace(
            log=[], cancel_event=None, job_wanted_tracks=[],
            req=types.SimpleNamespace(try_source_fallback=False, source_fallback_methods=["ytdlp", "soundcloud"]))
        exc = _not_shared()
        with self.assertRaises(slskd_service.SoulseekTrackNotShared) as ctx:
            acq._AlbumDownloadRun._try_direct_sources_after_slskd(run, exc)
        self.assertEqual((ctx.exception.fallback, ctx.exception.fallback_labels), ("off", ["YouTube", "SoundCloud"]))

    def test_a_batch_row_takes_the_childs_track_sentence(self):
        sentence = "No Soulseek user shares 'X'. 3 Soulseek responses checked."
        child = types.SimpleNamespace(state={"error_code": "no_peer_has_track", "error_summary": sentence})
        with mock.patch.object(acq.jobs, "get", return_value=child):
            self.assertEqual(acq._acq_child_failure("c1", RuntimeError("x"), False), ("no_peer_has_track", sentence))
        child.state = {"error_code": "no_results", "error_summary": "raw @peer text"}
        with mock.patch.object(acq.jobs, "get", return_value=child):
            self.assertEqual(acq._acq_child_failure("c1", RuntimeError("x"), False),
                             ("no_results", batch_model.failure_reason("no_results")))


if __name__ == "__main__":
    unittest.main()
