"""Tests for the Library page caching fix (2026-07-20).

Root cause of "library takes forever to load every time": /api/library
already had a working request-scoped cache (_lib_cache, 90s TTL), but
_auto_scan_loop's background "quick tick" ran every _QUICK_SCAN_INTERVAL
(120s) and called _invalidate_lib_cache() -- just nuking the cache, never
rebuilding it. Since 120s > the old 90s TTL, and nothing else kept the
cache warm (no frontend polling of /api/library exists despite an old
comment claiming otherwise), the cache was cold far more often than it was
warm: almost every real page visit landed after the last invalidation and
had to pay for a full synchronous rebuild (confirmed ~25s+ for a large
library elsewhere in this codebase's history).

Fixed by extracting the actual library-tree builder out of the
library_full() route into a pure _build_library_payload() function, adding
_refresh_library_cache() (build + store, callable with no Flask request
context), and having both the quick tick and the post-full-scan callback
call _refresh_library_cache() instead of _invalidate_lib_cache() -- so the
cache is proactively kept warm in the background instead of requiring a
user's page load to pay for the rebuild. _LIB_CACHE_TTL was also raised to
180s (comfortably above the 120s background cadence) so a slightly-delayed
tick doesn't force an ad-hoc rebuild in the request path either.

Also covers a second, separate finding from live-verifying the cache fix:
server-side response time (time_starttransfer) dropped to ~0.6s as
expected, but total transfer time was still ~9s, because the ~28.7MB JSON
response was being sent completely uncompressed -- confirmed via curl that
`Accept-Encoding: gzip` from the client was never honored, no
Content-Encoding header at all. _compress_response (a new @app.after_request
hook, general-purpose across the whole app, not just /api/library) fixes
that.

A third, larger finding surfaced only by live browser testing (curl alone
never would have caught it): navigating to /library fired 328 concurrent
`/api/artist-image-url` requests -- one per artist with no cached image,
via Library.tsx's `useArtistArtUrl` hook mounting once per ArtistCard with
no shared concurrency limit. That flooded both the browser's per-origin
connection limit and the backend's Waitress thread pool (WEBCONTROL_THREADS,
default 8), badly enough that /api/library itself -- already fast and
already cached by this point -- got stuck queued for 20+ seconds behind
hundreds of rivals before its request even started. Confirmed live:
repeat "tab back and forth" navigations measured 22184ms and 15268ms
click-to-rendered-content. Fixed with `runArtistImageFetchThrottled`, a
small module-level queue in Library.tsx capping concurrent
/api/artist-image-url calls to `ARTIST_IMAGE_FETCH_CONCURRENCY` (4); the
same three navigations re-measured at 1283ms/1435ms/1114ms after the fix.
"""
import gzip
import re
import unittest
from pathlib import Path
try:  # ARCH-001: app.py module family (works under discovery and tests.<module> runs)
    from _app_ast_cache import app_family_source  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import app_family_source  # noqa: E402
try:  # ARCH-001: app.py module family
    from _app_ast_cache import source_between  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import source_between  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
APP_SOURCE = app_family_source()
LIBRARY_TSX_SOURCE = (ROOT / "frontend" / "src" / "views" / "Library.tsx").read_text(encoding="utf-8")


def _function_source(src: str, start_marker: str, end_marker: str) -> str:
    return source_between(src, start_marker, end_marker)


class LibraryPayloadExtractionTests(unittest.TestCase):
    """The Library snapshot (ARCH-031) superseded the TTL/quick-tick warming:
    page loads serve the saved snapshot and never walk; walks are job_engine
    jobs under one dedupe key (tests/test_library_snapshot.py covers behaviour)."""

    def test_build_library_payload_is_a_separate_pure_function(self):
        self.assertIn("def _build_library_payload(listings: Optional[Dict[str, Any]] = None", APP_SOURCE)

    def test_page_load_path_never_walks_disk_synchronously(self):
        fn = _function_source(APP_SOURCE, "def _get_library_payload(", "\n\ndef _build_snapshot_inline")
        self.assertIn("library_cache.fast_tree(_build_library_payload_fast)", fn)
        self.assertNotIn("_start_library_snapshot_job(", fn)
        self.assertNotIn("_refresh_library_cache()", fn)
        self.assertNotIn("path_to_id:   Dict[str, int] = {}", fn)
        # Only an in-process block=True caller with no snapshot builds one inline.
        self.assertIn("if cached_payload is None and block:", fn)
        self.assertIn("_build_snapshot_inline(", fn)

    def test_walks_run_as_a_deduped_background_job(self):
        fn = _function_source(
            APP_SOURCE, "def _start_library_snapshot_job(scope: str, trigger: str)", "\n\ndef _maybe_start_full"
        )
        self.assertIn("jobs.start_python(", fn)
        self.assertIn('"dedupe_key": _SNAPSHOT_DEDUPE_KEY', fn)
        self.assertIn("except DuplicateJobError:", fn)

    def test_fast_builder_does_no_disk_access(self):
        fn = _function_source(
            APP_SOURCE, "def _build_library_payload_fast() -> dict:", "\n\ndef get_library_payload("
        )
        for forbidden in ("os.scandir", "os.walk", ".exists()", "os.stat", "request."):
            self.assertNotIn(forbidden, fn)

    def test_builder_does_not_reference_flask_request_object(self):
        fn = _function_source(
            APP_SOURCE, "def _build_library_payload(listings", "\n\n# ── Acquisition queue"
        )
        self.assertNotIn("request.", fn)


class AutoScanLoopNoLongerWalksTests(unittest.TestCase):
    def setUp(self):
        self.fn = _function_source(APP_SOURCE, "def _auto_scan_tick():", "\n\ndef start_auto_scan_schedule")

    def test_legacy_tick_does_not_rebuild_the_library(self):
        # The snapshot schedule owns the Library; the legacy scan no longer
        # walks the music folder every 2 minutes.
        self.assertNotIn("_refresh_library_cache()", self.fn)
        self.assertNotIn("Quick tick", self.fn)

    def test_loop_is_opt_in_before_starting_background_daemon_thread(self):
        startup = _function_source(APP_SOURCE, "if _legacy_local_scan_enabled():", "\n\n")
        self.assertIn("start_auto_scan_schedule()", startup)
        self.assertNotIn("threading.Thread", startup)
        self.assertNotIn("threading.Thread", self.fn)


class RecordScanMarksChangesTests(unittest.TestCase):
    def test_record_scan_marks_changes_instead_of_walking(self):
        fn = _function_source(APP_SOURCE, "def _record_scan():", "\n\ndef _do_scan_job")
        self.assertIn("_invalidate_lib_cache()", fn)
        self.assertNotIn("_refresh_library_cache()", fn)


class ResponseCompressionTests(unittest.TestCase):
    def setUp(self):
        self.fn = _function_source(
            APP_SOURCE, "def _compress_response(response):", "\n\n@app.after_request\ndef _set_security_headers"
        )

    def test_registered_before_set_security_headers_so_it_runs_after(self):
        # Flask executes after_request hooks in reverse registration order,
        # so _compress_response must be REGISTERED first (appear earlier in
        # the file) to RUN last -- after CSP header computation has already
        # read the plaintext HTML body via get_data(as_text=True). Gzipping
        # first would hand that hook undecodable bytes.
        compress_pos = APP_SOURCE.index("def _compress_response(response):")
        security_headers_pos = APP_SOURCE.index("def _set_security_headers(response):")
        self.assertLess(compress_pos, security_headers_pos)

    def test_skips_direct_passthrough_responses(self):
        self.assertIn("if response.direct_passthrough:", self.fn)

    def test_skips_already_encoded_responses(self):
        self.assertIn('if response.headers.get("Content-Encoding"):', self.fn)

    def test_requires_client_to_accept_gzip(self):
        self.assertIn('accept_encoding = request.headers.get("Accept-Encoding", "")', self.fn)
        self.assertIn('"gzip" not in accept_encoding.lower()', self.fn)

    def test_only_compresses_json_and_text_mimetypes(self):
        self.assertIn("_COMPRESSIBLE_MIMETYPE_PREFIXES", APP_SOURCE)
        self.assertIn('_COMPRESSIBLE_MIMETYPE_PREFIXES = ("application/json", "text/")', APP_SOURCE)

    def test_skips_tiny_responses(self):
        self.assertIn("_COMPRESS_MIN_BYTES", self.fn)

    def test_falls_back_to_uncompressed_if_compression_did_not_help(self):
        self.assertIn("if len(compressed) >= len(data):", self.fn)
        self.assertIn("return response", self.fn)

    def test_sets_content_encoding_and_vary_headers(self):
        self.assertIn('response.headers["Content-Encoding"] = "gzip"', self.fn)
        self.assertIn('response.headers["Content-Length"] = str(len(compressed))', self.fn)
        self.assertIn("Accept-Encoding", self.fn)

    def test_never_raises_on_unexpected_response_shape(self):
        self.assertIn("except Exception:", self.fn)
        self.assertIn("pass", self.fn)

    def test_gzip_round_trips_losslessly(self):
        # Real behavioral check of the actual stdlib call used, not just a
        # source-pattern match.
        original = (b'{"artists": [{"name": "Test Artist", "albums": []}]}' * 50)
        compressed = gzip.compress(original, compresslevel=6)
        self.assertLess(len(compressed), len(original))
        self.assertEqual(gzip.decompress(compressed), original)


class ArtistImageFetchThrottlingTests(unittest.TestCase):
    def test_throttled_queue_helper_exists(self):
        self.assertIn("function runArtistImageFetchThrottled", LIBRARY_TSX_SOURCE)

    def test_concurrency_cap_is_small_not_unlimited(self):
        match = re.search(r"ARTIST_IMAGE_FETCH_CONCURRENCY = (\d+)", LIBRARY_TSX_SOURCE)
        self.assertIsNotNone(match, "ARTIST_IMAGE_FETCH_CONCURRENCY constant not found")
        cap = int(match.group(1))
        # Must be small enough to actually protect the backend thread pool
        # (WEBCONTROL_THREADS defaults to 8) and the browser's per-origin
        # connection limit, but > 0 so images still load.
        self.assertGreater(cap, 0)
        self.assertLessEqual(cap, 6)

    def test_use_artist_art_url_goes_through_the_throttle_not_direct(self):
        fn = _function_source(
            LIBRARY_TSX_SOURCE,
            "function useArtistArtUrl(artist: LibraryArtist, libraryVersion?: number, withCredit = false) {",
            "\n\n// The photo credit",
        )
        self.assertIn("runArtistImageFetchThrottled(() => getArtistImageUrl(artistName))", fn)
        # The historical bug: calling getArtistImageUrl directly, once per
        # ArtistCard, with no shared cap -- confirmed live as 328 simultaneous
        # requests for a 773-artist library.
        self.assertNotIn("getArtistImageUrl(artistName)\n      .then(", fn)

    def test_queue_defers_work_past_the_concurrency_cap_instead_of_dropping_it(self):
        fn = _function_source(
            LIBRARY_TSX_SOURCE,
            "function runArtistImageFetchThrottled<T>(task: () => Promise<T>): Promise<T> {",
            "\n\n// Falls back to an album cover immediately",
        )
        self.assertIn("artistImageFetchQueue.push(run)", fn)
        self.assertIn("artistImageFetchQueue.shift()", fn)
        self.assertIn("activeArtistImageFetches < ARTIST_IMAGE_FETCH_CONCURRENCY", fn)
        # A finished fetch must free its slot for the next queued one.
        self.assertIn("activeArtistImageFetches -= 1", fn)


if __name__ == "__main__":
    unittest.main()
