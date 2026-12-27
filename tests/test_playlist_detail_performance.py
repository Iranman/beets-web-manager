import unittest
from pathlib import Path
try:  # ARCH-001: app.py module family (works under discovery and tests.<module> runs)
    from _app_ast_cache import app_family_source  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import app_family_source  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
APP_SOURCE = app_family_source()
PAGE_SOURCE = (ROOT / "frontend" / "src" / "views" / "Playlists.tsx").read_text(encoding="utf-8")
CLIENT_SOURCE = (ROOT / "frontend" / "src" / "api" / "client.ts").read_text(encoding="utf-8")
TYPES_SOURCE = (ROOT / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")
HOOKS_SOURCE = (ROOT / "frontend" / "src" / "lib" / "hooks.ts").read_text(encoding="utf-8")
# Downloads and pipeline runs moved to the Workbench panel; shared poll helpers live beside it.
PLAYLIST_FEATURE_DIR = ROOT / "frontend" / "src" / "features" / "playlists"
PANEL_SOURCE = (PLAYLIST_FEATURE_DIR / "PlaylistPipelinePanel.tsx").read_text(encoding="utf-8")
SHARED_SOURCE = (PLAYLIST_FEATURE_DIR / "playlistShared.tsx").read_text(encoding="utf-8")


class PlaylistDetailPerformanceTests(unittest.TestCase):
    def test_playlist_tracks_endpoint_has_summary_and_rows_mode(self):
        route = APP_SOURCE[
            APP_SOURCE.index('@app.get("/api/playlists/<path:name>/tracks")'):
            APP_SOURCE.index('def _playlist_record_pipeline(')
        ]
        self.assertIn('mode = _s(request.args.get("mode") or "full")', route)
        self.assertIn('_playlist_detail_summary_payload(clean_name)', route)
        self.assertIn('_playlist_rows_page_payload(clean_name)', route)
        self.assertIn('_playlist_detail_payload(clean_name)', route)
        self.assertIn('"duration_ms"', route)

    def test_list_and_detail_summaries_share_the_partition(self):
        # The saved-playlist list counts each playlist with the detail view's partition
        # (production F1: "60/60 in Beets" while the opened playlist said 35/25). The
        # partition reads the cached library index, so the list never builds one per playlist.
        list_region = APP_SOURCE[
            APP_SOURCE.index('def _playlist_manifest_list_summary('):
            APP_SOURCE.index('def _playlist_summary_waiting_count(')
        ]
        self.assertNotIn('_playlist_library_index()', list_region)
        self.assertIn('_playlist_partition_rows(name, desired, states)', list_region)
        # One playlist's summary counts come from the same partition as its rows tabs
        # (cached library index), so header, pipeline counts and tabs agree.
        region = APP_SOURCE[
            APP_SOURCE.index('def _playlist_detail_summary_payload('):
            APP_SOURCE.index('def _playlist_m3u_reference_track_rows(')
        ]
        self.assertNotIn('_playlist_library_index()', region)
        self.assertIn('_playlist_partition_rows(clean_name)', region)
        self.assertIn('_playlist_manifest_list_summary(clean_name, manifest, groups)', region)
        self.assertIn('"tracks_loaded": False', region)
        self.assertIn('"detail_mode": "summary"', region)

    def test_rows_payload_is_paged_and_partial(self):
        region = APP_SOURCE[
            APP_SOURCE.index('def _playlist_rows_page_payload('):
            APP_SOURCE.index('def _playlist_detail_payload(')
        ]
        self.assertIn('limit = _playlist_int_request_arg("limit", 100, low=1, high=250)', region)
        self.assertIn('_playlist_page_slice(groups[group], offset, limit)', region)
        self.assertIn('_playlist_detail_summary_payload(clean_name, groups)', region)
        self.assertIn('"detail_mode": "rows"', region)
        self.assertIn('"partial_tracks_loaded": True', region)
        self.assertIn('"has_more": has_more', region)
        self.assertIn('"rows": rows', region)
        # The four tabs partition the playlist; exact totals ride along with every page.
        self.assertIn('"group_totals": group_totals', region)
        self.assertIn("count: groupTotals?.available ?? matchedCount", PAGE_SOURCE)

    def test_saved_playlist_view_loads_summary_then_paged_rows(self):
        self.assertIn("options?: { mode?: 'summary' | 'full' }", CLIENT_SOURCE)
        self.assertIn("?mode=${encodeURIComponent(options.mode)}", CLIENT_SOURCE)
        self.assertIn('export function getPlaylistRows(', CLIENT_SOURCE)
        self.assertIn("const qs = new URLSearchParams({ mode: 'rows' });", CLIENT_SOURCE)
        self.assertIn("getPlaylistDetails(playlist.name, { mode: 'summary' })", PAGE_SOURCE)
        self.assertIn('handleLoadPlaylistRows', PAGE_SOURCE)
        self.assertIn('getPlaylistRows(savedPlaylistName, {', PAGE_SOURCE)
        self.assertNotIn('handleLoadFullPlaylistDetails', PAGE_SOURCE)
        self.assertNotIn("getPlaylistDetails(savedPlaylistName, { mode: 'full' })", PAGE_SOURCE)
        self.assertIn('tracks_loaded?: boolean', TYPES_SOURCE)
        self.assertIn('partial_tracks_loaded?: boolean', TYPES_SOURCE)
        self.assertIn('const partialDetailRows = Boolean(savedDetail?.partial_tracks_loaded)', PAGE_SOURCE)
        self.assertIn('const loadedRowsAreComplete = savedDetailRowsLoaded && !partialDetailRows', PAGE_SOURCE)
        self.assertIn("detail_mode?: 'summary' | 'full' | 'rows' | string", TYPES_SOURCE)
        self.assertIn('export interface PlaylistRowsResponse', TYPES_SOURCE)

    def test_playlist_polling_uses_bounded_intervals_and_summary_refreshes(self):
        self.assertIn('PLAYLIST_SYNC_STATUS_POLL_MS = 60_000', PAGE_SOURCE)
        self.assertIn('PLAYLIST_DOWNLOAD_POLL_MS = 3_000', PANEL_SOURCE)
        self.assertIn('PLAYLIST_PIPELINE_JOB_POLL_MS = 5_000', PAGE_SOURCE)
        self.assertIn('PLAYLIST_PIPELINE_JOB_POLL_MS = 5_000', PANEL_SOURCE)
        self.assertIn('PLAYLIST_HIDDEN_POLL_MS = 15_000', SHARED_SOURCE)
        self.assertIn('playlistPollDelay(PLAYLIST_PIPELINE_JOB_POLL_MS)', PAGE_SOURCE)
        self.assertIn('playlistPollDelay(PLAYLIST_DOWNLOAD_POLL_MS)', PANEL_SOURCE)
        for source in (PAGE_SOURCE, PANEL_SOURCE):
            self.assertNotIn('window.setTimeout(poll, 1500)', source)
            self.assertNotIn('window.setTimeout(poll, 2000)', source)
        self.assertNotIn('getPlaylistDetails(playlist.name);', PAGE_SOURCE)
        self.assertIn("getPlaylistDetails(playlist.name, { mode: 'summary' })", PAGE_SOURCE)
        self.assertIn('JOB_POLL_MS = 3_000', HOOKS_SOURCE)
        # WB-01 Q1-D02: while anything runs the shared list is re-read at the single-job cadence.
        self.assertIn('GLOBAL_JOBS_RUNNING_POLL_MS = JOB_POLL_MS', HOOKS_SOURCE)
        self.assertIn('GLOBAL_JOBS_FAILED_POLL_MS = 60_000', HOOKS_SOURCE)
        # A running job is re-read at JOB_POLL_MS; a 404 stops polling (WB-01 review round 3).
        self.assertIn("return q.state.data?.status === 'running' ? JOB_POLL_MS : false;", HOOKS_SOURCE)
        self.assertNotIn('setTimeout(resolve, 1500)', HOOKS_SOURCE)
        self.assertNotIn('running > 0 ? 5_000', HOOKS_SOURCE)


if __name__ == "__main__":
    unittest.main()