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
            "None of the 27 Soulseek results for this album had 'Jr. Gong the Dreadful'. "
            "Fallback sources (YouTube, SoundCloud) are off for this download, so they were not tried.")

    def test_no_peer_shares_it_and_the_fallbacks_were_tried(self):
        exc = _chain("SLSKD failed: x; direct-source fallback also failed: YouTube: no", _not_shared(responses=1),
                     fallback="tried", fallback_labels=["YouTube", "SoundCloud"])
        code = acq.download_failure_code(exc, track_mode=True)
        self.assertEqual(code, "no_peer_has_track")
        self.assertEqual(acq.download_failure_summary(exc, code),
                         "No Soulseek result for this album had 'Jr. Gong the Dreadful'. "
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
                        .startswith("None of the 27 Soulseek results for this album had 'a', 'b', 'c' and 2 more."))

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
            RuntimeError("slskd GET /searches/x timed out"),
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


FB_EMPTY = "; direct-source fallback also failed: YouTube: yt-dlp: no missing tracks downloaded"


class ProviderErrorThenEmptyFallbackTests(unittest.TestCase):
    """QA B1: Soulseek itself failed, then a fallback found nothing: the
    source failed; it is not "no usable copy"."""

    def test_slskd_failures_before_an_empty_fallback(self):
        for slskd in ["slskd POST /searches -> HTTP 401 (slskd rejected the API key; check SLSKD_API_KEY)",
                      "slskd is unavailable; the search could not be completed.",
                      "slskd is not configured (SLSKD_API_KEY)",
                      "slskd GET /x -> HTTP 500",
                      "slskd POST /searches is unreachable"]:
            with self.subTest(slskd=slskd):
                exc = RuntimeError(f"SLSKD failed: {slskd}{FB_EMPTY}")
                self.assertEqual(acq.download_failure_code(exc, track_mode=True), "provider_failed")
                self.assertEqual(acq.download_failure_code(exc), "provider_failed")

    def test_through_the_real_fallback_loop(self):
        for slskd in ["slskd POST /searches -> HTTP 401", "slskd is unavailable; the search could not be completed.",
                      "slskd is not configured (SLSKD_API_KEY)"]:
            with self.subTest(slskd=slskd):
                exc = _run_fallback(RuntimeError(slskd), RuntimeError("yt-dlp: no missing tracks downloaded"))
                self.assertEqual(acq.download_failure_code(exc, track_mode=True), "provider_failed")

    def test_a_refusing_fallback_after_an_empty_search_is_a_source_failure(self):
        refused = RuntimeError("yt-dlp: no missing tracks downloaded; the source refused requests (rate limit or block)")
        refused.provider_error = True
        exc = _run_fallback(_not_shared(), refused)
        self.assertEqual(acq.download_failure_code(exc, track_mode=True), "provider_failed")
        marked_only = RuntimeError("opaque")
        marked_only.provider_error = True
        exc = _run_fallback(_not_shared(), marked_only)
        self.assertEqual(acq.download_failure_code(exc, track_mode=True), "provider_failed")

    def test_n1_provider_texts(self):
        for text in ["slskd stayed busy and would not start a new search after 24 retry attempt(s).",
                     "slskd is blocked by the outbound network policy.",
                     "slskd GET /searches/x returned an unexpected response",
                     "ERROR: [youtube] x: Unable to download API page: HTTP Error 429: Too Many Requests",
                     "yt-dlp YouTube auth failed: Sign in to confirm you're not a bot",
                     "ERROR: [youtube] abc123: Sign in to confirm you're not a bot"]:
            with self.subTest(text=text):
                self.assertEqual(acq.download_failure_code(RuntimeError(text), track_mode=True), "provider_failed")
        # Chosen: a 404 and a missing binary are not "try again later".
        for text in ["slskd POST /transfers/downloads/u -> HTTP 404", "yt-dlp not installed"]:
            with self.subTest(text=text):
                self.assertEqual(acq.download_failure_code(RuntimeError(text)), "download_failed")


class FallbackOutcomeWinsTests(unittest.TestCase):
    """QA B2: no Soulseek result had the track, then a fallback copy got
    further: its outcome is the job's."""

    def test_each_fallback_outcome(self):
        for direct, code in [("Import did not finish; the folder was queued for review", "queued_for_review"),
                             ("Import job failed", "import_failed"),
                             ("Downloaded audio did not fingerprint-verify as requested", "verification_failed")]:
            with self.subTest(code=code):
                exc = _run_fallback(_not_shared(), RuntimeError(direct))
                self.assertEqual(acq.download_failure_code(exc, track_mode=True), code)

    def test_n2_a_track_mismatch_names_the_track(self):
        exc = _run_fallback(_not_shared(), RuntimeError("Downloaded audio did not fingerprint-verify as requested"))
        self.assertEqual(acq.download_failure_summary(exc, "verification_failed", ["The Big Blue"]),
                         "The downloaded files did not match 'The Big Blue', so they were not imported.")
        self.assertEqual(acq.download_failure_summary(exc, "verification_failed"),
                         batch_model.failure_reason("verification_failed"))
        self.assertNotIn("album", batch_model.failure_reason("import_failed"))


class YtdlpRefusalTests(unittest.TestCase):
    """QA B1: a missing-track yt-dlp run that was only refused (429, bot
    check) says so, instead of "no missing tracks downloaded"."""

    def _download(self, error):
        import sys
        import tempfile
        import threading
        import backend.ytdlp_guard as guard
        import backend.ytdlp_service as yts

        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, query, download=False):
                return {"entries": [{"url": "https://soundcloud.com/a/good", "duration": 200}]}

            def download(self, targets):
                raise RuntimeError(error)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ready = threading.Event()
        ready.set()
        with mock.patch.dict(sys.modules, {"yt_dlp": types.SimpleNamespace(YoutubeDL=FakeYDL)}), \
                mock.patch.object(yts, "_ytdlp_ready", ready), mock.patch.object(guard, "resolve_public_target"):
            with self.assertRaises(RuntimeError) as ctx:
                yts._ytdlp_missing_tracks_download("Artist", "Album", "", tmp.name, [],
                                                   [{"disc": 1, "track": 1, "title": "Song", "duration_ms": 200_000}],
                                                   source="soundcloud")
        return ctx.exception

    def test_rate_limited(self):
        exc = self._download("ERROR: [soundcloud] 1: HTTP Error 429: Too Many Requests")
        self.assertTrue(getattr(exc, "provider_error", False))
        self.assertEqual(acq.download_failure_code(_run_fallback(_not_shared(), exc), track_mode=True),
                         "provider_failed")

    def test_nothing_found_is_still_no_copy(self):
        exc = self._download("ERROR: [soundcloud] 1: Unable to extract")
        self.assertFalse(getattr(exc, "provider_error", False))
        self.assertEqual(str(exc), "yt-dlp: no missing tracks downloaded")


class MusicNamesNeverTriggerProviderFailedTests(unittest.TestCase):
    """QA C1: search text, titles and file names are music, not errors."""

    WORDS = ["Forbidden", "Unauthorized", "Unreachable", "Timed Out", "Rate Limit", "Not Configured",
             "Too Many Requests", "Connection Refused", "HTTP 500", "Sign in to confirm you're not a bot"]

    def test_names_in_every_message_form(self):
        for word in self.WORDS:
            for exc, code in [
                (RuntimeError(f"No Soulseek results for '{word} Twisted into Form'"), "no_track_results"),
                (RuntimeError(f"SLSKD failed: No Soulseek results for '{word}'{FB_EMPTY}"), "no_track_results"),
                (_partial("YouTube: yt-dlp: no missing tracks downloaded",
                          RuntimeError("yt-dlp: no missing tracks downloaded"), remaining=f"1.02 {word}"),
                 "tracks_partly_imported"),
                (RuntimeError(f"Best Soulseek candidate only matched 0/1 requested missing track(s) (1.02): {word}.flac"),
                 "download_failed"),
            ]:
                with self.subTest(word=word, text=str(exc)[:60]):
                    self.assertEqual(acq.download_failure_code(exc, track_mode=True), code)

    def test_the_marker_is_set_where_slskd_raises(self):
        self.assertTrue(slskd_service.SlskdProviderError("x").provider_error)
        self.assertEqual(acq.download_failure_code(_chain("SLSKD failed: opaque", slskd_service.SlskdProviderError("x"))),
                         "provider_failed")


def _partial(fallback_text, fallback_err, remaining="1.02 Second Song"):
    """slskd imported 1 of 2 tracks, then the fallback for the rest failed (as
    _slskd_fill_remaining_tracks raises it)."""
    inner = RuntimeError(f"SLSKD failed: partial SLSKD candidate left unresolved track(s): {remaining}"
                         f"; direct-source fallback also failed: {fallback_text}")
    inner.fallback, inner.fallback_labels, inner.fallback_errors = "tried", ["YouTube"], [fallback_err]
    return _chain("SLSKD imported 1/2 requested missing track(s), but direct-source fallback for the remaining "
                  f"track(s) failed: {inner}", inner,
                  partial_import={"imported": 1, "total": 2, "remaining": [remaining.split(" ", 1)[1]]})


class PartialImportTests(unittest.TestCase):
    """QA C2: one track was imported; only the rest are missing."""

    def test_fallback_found_nothing(self):
        exc = _partial("YouTube: yt-dlp: no missing tracks downloaded", RuntimeError("yt-dlp: no missing tracks downloaded"))
        code = acq.download_failure_code(exc, track_mode=True)
        self.assertEqual(code, "tracks_partly_imported")
        self.assertEqual(acq.download_failure_summary(exc, code, ["First Song", "Second Song"]),
                         "1 of 2 requested tracks was imported; 'Second Song' is still missing. "
                         "YouTube was also tried.")

    def test_fallback_copy_did_not_match(self):
        exc = _partial("YouTube: Downloaded audio did not fingerprint-verify as requested",
                       RuntimeError("did not fingerprint-verify"))
        code = acq.download_failure_code(exc, track_mode=True)
        self.assertEqual(code, "tracks_partly_imported")
        self.assertEqual(acq.download_failure_summary(exc, code, ["First Song", "Second Song"]),
                         "1 of 2 requested tracks was imported; 'Second Song' is still missing. "
                         "The downloaded copy did not match, so it was not imported. YouTube was also tried.")

    def test_fallback_off(self):
        exc = RuntimeError("SLSKD imported 1/2 requested missing track(s), but these remain: 1.02 Second Song")
        exc.partial_import = {"imported": 1, "total": 2, "remaining": ["Second Song"]}
        exc.fallback, exc.fallback_labels = "off", ["YouTube"]
        self.assertEqual(acq.download_failure_summary(exc, acq.download_failure_code(exc, track_mode=True)),
                         "1 of 2 requested tracks was imported; 'Second Song' is still missing. "
                         "Fallback sources (YouTube) are off for this download, so they were not tried.")

    def test_the_partial_text_without_the_marker(self):
        exc = RuntimeError("SLSKD imported 1/2 requested missing track(s), but these remain: 1.02 Second Song")
        self.assertEqual(acq.download_failure_code(exc), "tracks_partly_imported")
        self.assertEqual(acq.download_failure_summary(exc, "tracks_partly_imported", ["First Song", "Second Song"]),
                         batch_model.failure_reason("tracks_partly_imported"))
        # Nothing imported is not partial.
        self.assertEqual(acq.download_failure_code(RuntimeError(
            "SLSKD imported 0/2 requested missing track(s), but these remain: 1.01 A, 1.02 B")), "import_failed")


def _run_fallback(slskd_err, direct_err):
    """``_try_direct_sources_after_slskd`` with one YouTube fallback raising ``direct_err``."""
    def dl(tracks, direct_method=None):
        raise direct_err
    run = types.SimpleNamespace(
        log=[], cancel_event=None, job_wanted_tracks=[{"disc": 1, "track": 2, "title": "Song"}],
        req=types.SimpleNamespace(try_source_fallback=True, source_fallback_methods=["ytdlp"], auto_import=True),
        _available_fallbacks=lambda: ["ytdlp"], _download_ytdlp_selection=dl)
    try:
        acq._AlbumDownloadRun._try_direct_sources_after_slskd(run, slskd_err)
    except Exception as exc:
        return exc
    raise AssertionError("expected the fallback to fail")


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
                         "None of the 27 Soulseek results for this album had 'Jr. Gong the Dreadful'. "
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
        sentence = "None of the 3 Soulseek results for this album had 'X'."
        child = types.SimpleNamespace(state={"error_code": "no_peer_has_track", "error_summary": sentence})
        with mock.patch.object(acq.jobs, "get", return_value=child):
            self.assertEqual(acq._acq_child_failure("c1", RuntimeError("x"), False), ("no_peer_has_track", sentence))
        # QA C3: a missing-track mismatch keeps the child's track sentence.
        track = "The downloaded files did not match 'X', so they were not imported."
        child.state = {"error_code": "verification_failed", "error_summary": track}
        with mock.patch.object(acq.jobs, "get", return_value=child):
            self.assertEqual(acq._acq_child_failure("c1", RuntimeError("x"), False), ("verification_failed", track))
        child.state = {"error_code": "no_results", "error_summary": "raw @peer text"}
        with mock.patch.object(acq.jobs, "get", return_value=child):
            self.assertEqual(acq._acq_child_failure("c1", RuntimeError("x"), False),
                             ("no_results", batch_model.failure_reason("no_results")))


if __name__ == "__main__":
    unittest.main()
