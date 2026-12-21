"""Tests for surfacing singleton items (already-imported tracks with no
album row, album_id NULL) in the Import Review "Needs MB ID" queue.

Root cause of the reported symptom ("library shows more items for review
than the actual review page"): /api/library counted 620 albums as
"Missing MusicBrainz ID", but every single one turned out (verified live)
to be a singleton whose one track was already fully imported -- not an
unimported disk folder. The existing library_no_mb query in
import_review_queue() only scans the `albums` table, which structurally
can never contain a singleton (no album row exists), so all 620 were
permanently invisible in Import Review. Fixed by adding a second query for
singleton items, reusing the same "library_no_mb" type (so existing
counts/filters pick them up automatically) with a target_kind="item"
marker for correct labeling/actions, plus a new
/api/items/<iid>/attach-recording endpoint (mirroring album_add_mbids's
direct modify+write+move pattern) to actually resolve them, wired to the
already-existing but previously-unused /api/items/<iid>/ai-suggest.
"""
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
# ARCH-005 moved the decision rules (action labels included), verbatim, into
# importReviewDecision.ts; the source here is that module followed by the page.
_REVIEW_FEATURE = ROOT / "frontend" / "src" / "features" / "importReview"
IMPORT_REVIEW_SOURCE = ((_REVIEW_FEATURE / "importReviewDecision.ts").read_text(encoding="utf-8") + "\n"
                        + (_REVIEW_FEATURE / "ImportReviewPage.tsx").read_text(encoding="utf-8"))
CLIENT_SOURCE = (ROOT / "frontend" / "src" / "api" / "client.ts").read_text(encoding="utf-8")
TYPES_SOURCE = (ROOT / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")


def _function_source(src: str, start_marker: str, end_marker: str) -> str:
    return source_between(src, start_marker, end_marker)


class SingletonReviewQueryTests(unittest.TestCase):
    """The Review Queue split moved these rows to /api/library/missing-mb-ids
    (backend/library_service.library_missing_mb_payload); behavior is covered
    in tests/test_library_missing_mb_ids.py."""

    def setUp(self):
        src = (ROOT / "backend" / "library_service.py").read_text(encoding="utf-8")
        self._fn = src[src.index("def _missing_mb_album_row("):]

    def test_queries_items_with_no_album_row(self):
        self.assertIn("composite_workflows.get_unmatched_review_items(limit=0, offset=0, include_singletons=True)",
                      self._fn)

    def test_reuses_library_no_mb_type_so_existing_filters_pick_it_up(self):
        self.assertIn('"type": "library_no_mb"', self._fn)
        self.assertIn('"target_kind": "item"', self._fn)

    def test_still_respects_music_root_path_guard(self):
        self.assertIn("if not _is_music_root_path(_s(r.get(\"path\"))):", self._fn)

    def test_import_review_queue_no_longer_reads_beets(self):
        fn = _function_source(APP_SOURCE, "def import_review_queue():", "@app.post(\"/api/import/cleanup-stale\")")
        self.assertNotIn("composite_workflows", fn)
        self.assertNotIn('"library_no_mb"', fn.replace('status_filter == "library_no_mb"', ""))



class AttachRecordingEndpointTests(unittest.TestCase):
    def setUp(self):
        self._fn = _function_source(
            APP_SOURCE, 'def item_attach_recording(iid: int):', "def _item_ai_abs_path("
        )

    def test_route_registered(self):
        self.assertIn('@app.post("/api/items/<int:iid>/attach-recording")', APP_SOURCE)

    def test_validates_mb_trackid_is_a_real_uuid(self):
        self.assertIn("if not _MB_UUID_RE.match(mb_trackid):", self._fn)

    def test_mutates_only_through_the_engine_transaction_boundary(self):
        """Wave 24 final review section 31: this endpoint used to mirror
        album_add_mbids's direct local modify+mbsync+write+move subprocess
        pattern as a fallback whenever the engine transaction didn't
        report `applied` -- a production mutation fallback that test
        compatibility must never justify. It now mutates only through
        beets_client.plan_album_mb_track_repair /
        apply_album_mb_track_repair, and fails closed (raises, no local
        subprocess call) when the engine transaction does not succeed.
        """
        self.assertIn("composite_workflows.plan_album_mb_track_repair(", self._fn)
        self.assertIn("composite_workflows.apply_album_mb_track_repair(", self._fn)
        self.assertIn("refusing local fallback mutation", self._fn)
        self.assertNotIn('"modify", "--yes", "--nowrite", f"mb_trackid={mb_trackid}"', self._fn)
        self.assertNotIn('["mbsync", query]', self._fn)
        self.assertNotIn('["write", "--yes", query]', self._fn)
        self.assertNotIn('["move", query]', self._fn)

    def test_runs_as_a_background_job_not_inline(self):
        self.assertIn("jobs.start_python(_do,", self._fn)

    def test_invalidates_library_cache_after_success(self):
        self.assertIn("_invalidate_lib_cache()", self._fn)


class FrontendSingletonWiringTests(unittest.TestCase):
    def test_client_wrappers_present(self):
        self.assertIn("export function suggestItem(itemId: number)", CLIENT_SOURCE)
        # attachRecording grew an options param (confirmed_conflicts,
        # candidate) to support the recording-candidate-evidence feature --
        # check the signature start rather than the full original one-liner.
        self.assertIn("export function attachRecording(", CLIENT_SOURCE)
        self.assertIn("itemId: number,", CLIENT_SOURCE)
        self.assertIn("mbTrackId: string,", CLIENT_SOURCE)
        self.assertIn("/api/items/${itemId}/attach-recording", CLIENT_SOURCE)

    def test_review_item_type_carries_target_kind(self):
        self.assertIn("target_kind?: 'album' | 'item';", TYPES_SOURCE)

    def test_suggest_handler_routes_item_rows_to_item_level_endpoint(self):
        fn = _function_source(IMPORT_REVIEW_SOURCE, "const runSuggest = useCallback(", "const startApply = useCallback(")
        self.assertIn("await suggestItem(item.item_id)", fn)

    def test_apply_handler_routes_item_rows_to_attach_recording(self):
        fn = _function_source(IMPORT_REVIEW_SOURCE, "export function applySubmission(", "export function confirmImportSubmission(")
        self.assertIn("request: { kind: 'attach_recording', itemId: item.item_id, recordingId: representativeId }", fn)
        # Must be checked before the plain album branch, not after, so a
        # target_kind="item" row can't fall through to matchAlbum(0, ...).
        item_branch = fn.index("target_kind === 'item'")
        album_branch = fn.index("kind: 'match_album'")
        self.assertLess(item_branch, album_branch)

    def test_action_label_reflects_recording_not_album(self):
        self.assertIn("item.target_kind === 'item' ? 'Attach recording ID' : 'Match album'", IMPORT_REVIEW_SOURCE)

    def test_mbid_field_label_reflects_recording_for_item_rows(self):
        self.assertIn("item.target_kind === 'item' ? 'MusicBrainz Recording ID or URL' : 'MusicBrainz Release or Release Group ID/URL'", IMPORT_REVIEW_SOURCE)

    def test_album_only_actions_stay_hidden_for_item_rows(self):
        # isLibraryNoMb (gates "Prepare MB Submission" / "Add MBIDs", both
        # album-only concepts) must still require album_id, so it stays
        # false for target_kind="item" rows without needing its own check.
        self.assertIn("const isLibraryNoMb = item.type === 'library_no_mb' && Boolean(item.album_id);", IMPORT_REVIEW_SOURCE)


if __name__ == "__main__":
    unittest.main()
