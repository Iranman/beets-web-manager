import unittest
from pathlib import Path
try:  # ARCH-001: app.py module family (works under discovery and tests.<module> runs)
    from _app_ast_cache import app_family_source  # noqa: E402
except ImportError:  # pragma: no cover
    from tests._app_ast_cache import app_family_source  # noqa: E402


def _review_page_source(root: Path) -> str:
    """The Import Review page plus its decision module (ARCH-005 moved the
    decision rules out of the page, verbatim, into importReviewDecision.ts).
    The module comes first so rule definitions precede the page that uses them."""
    feature = root / "frontend" / "src" / "features" / "importReview"
    return ((feature / "importReviewDecision.ts").read_text(encoding="utf-8")
            + "\n" + (feature / "ImportReviewPage.tsx").read_text(encoding="utf-8"))



class ImportReviewQualityFilterTests(unittest.TestCase):
    def test_review_page_exposes_music_matching_buckets(self):
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)
        types_source = (root / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")
        app_source = app_family_source()

        self.assertIn("export type QueueFilter =", review_source)
        self.assertIn("| 'ready'", review_source)
        self.assertIn("| 'blocked'", review_source)
        self.assertIn("| 'audio_mismatch'", review_source)
        self.assertIn("| 'failed'", review_source)
        self.assertIn("| 'no_candidate'", review_source)
        self.assertIn("type MatchBucket = 'ready' | 'blocked' | 'audio_mismatch' | 'failed' | 'no_candidate' | 'needs_id'", review_source)
        self.assertIn("const filters", review_source)
        self.assertIn("{ id: 'blocked', label: 'Blocked' }", review_source)
        self.assertIn("{ id: 'audio_mismatch', label: 'Audio Mismatch' }", review_source)
        self.assertIn("{ id: 'failed', label: 'Failed' }", review_source)
        self.assertIn("function itemMatchBucket(item: ReviewItem)", review_source)
        self.assertIn("function hasAudioMismatchEvidence", review_source)
        self.assertIn("function shouldShowBlockedBucket", review_source)
        self.assertIn("function shouldShowReadyBucket", review_source)
        self.assertIn("function storedBlockedNextAction", review_source)
        self.assertIn("function blockedActionHint", review_source)
        self.assertIn("if (item.blocked_reason) return item.blocked_reason", review_source)
        self.assertIn("storedBlockedNextAction(item) ||", review_source)
        self.assertIn("status_key?: string", types_source)
        self.assertIn("blocked_reason?: string", types_source)
        self.assertIn("blocked_next_action?: string", types_source)
        self.assertIn("def _review_blocked_metadata", app_source)
        self.assertIn("\"blocked_reason\": blocked.get(\"reason\", \"\")", app_source)
        self.assertIn("\"blocked_next_action\": blocked.get(\"next_action\", \"\")", app_source)
        self.assertIn("if (hasAudioMismatchEvidence(item)) return 'audio_mismatch'", review_source)
        self.assertIn("const explicitBlocked = new Set", review_source)
        self.assertIn("'not_importable'", review_source)
        self.assertIn("'no_verified_tracks'", review_source)
        self.assertIn("if (item.blocked_reason || explicitBlocked.has(statusKey)) return 'blocked'", review_source)
        self.assertIn("if (preflight && preflight.ok === false) return 'failed'", review_source)
        self.assertIn("function partialFullAlbumMismatch(item: ReviewItem)", review_source)
        self.assertIn("sourceRatio >= 0.8 && matchRatio < 0.25", review_source)
        self.assertIn("function matchReviewNote(item: ReviewItem)", review_source)
        self.assertIn("AcoustID fingerprint mismatch: selected release", review_source)
        self.assertIn("Delete Wrong Audio", review_source)
        # Search runs on the server (title/artist/album/path fields), so paging and totals cover the whole queue.
        self.assertIn("search: debouncedQuery", review_source)
        self.assertNotIn("function searchText(", review_source)
        self.assertIn("if (!shouldShowReadyBucket(item, candidateMbid, selectedMatch, previewState)) return false", review_source)
        self.assertIn("if (!shouldShowBlockedBucket(item, candidateMbid, selectedMatch, previewState)) return false", review_source)
        self.assertIn("if (itemMatchBucket(item) !== filter) return false", review_source)
        self.assertIn("const filterCounts = useMemo", review_source)
        self.assertIn("return shouldShowReadyBucket(i, mbids[i.id] ?? initialMbid(i), selectedMatch, previewState)", review_source)
        self.assertIn("blocked,", review_source)
        self.assertIn("audio_mismatch: audioMismatch", review_source)
        self.assertIn("filters.map((entry)", review_source)


    def test_visible_candidates_feed_selected_match_state(self):
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)

        self.assertIn("preflight_status: 'passed' | 'failed' | 'stale' | 'not_run'", review_source)
        self.assertIn("track_mapping: TrackRow[]", review_source)
        self.assertIn("is_importable: boolean", review_source)
        self.assertIn("confidence_score: number | null", review_source)
        self.assertIn("confidence_level: MatchConfidenceLevel", review_source)
        self.assertIn("auto_fix_eligible: boolean", review_source)
        self.assertIn("missing_track_count: number", review_source)
        self.assertIn("function buildCandidateSelectedMatch(", review_source)
        self.assertIn("onSelectMatchRef.current?.(pendingMatch)", review_source)
        self.assertIn("onSelectMatchRef.current?.(selected)", review_source)
        self.assertIn("onUseCandidateRef.current(selected.release_group_id)", review_source)
        self.assertIn("function applyBlockReason(", review_source)
        self.assertIn("Import blocked because the visible match and Release Group ID field are out of sync.", review_source)
        self.assertIn("Once a visible candidate is selected, show that candidate's state instead of stale stored evidence.", review_source)
        self.assertIn("function shouldShowReadyBucket(", review_source)
        self.assertIn("if (shouldShowBlockedBucket(item, mbid, selectedMatch, targetPreviewState)) return false", review_source)
        self.assertIn("if (!selectedMatch) return false", review_source)
        self.assertIn("if (!selectedMatch.is_importable) return false", review_source)
        self.assertIn("if (selectedMatch.preflight_status !== 'passed') return false", review_source)
        self.assertIn("if (!preview || !preview.safe) return false", review_source)
        self.assertIn("return selectedCount > 0 && previewCount > 0 && selectedCount === previewCount", review_source)

    def test_selected_match_confidence_controls_auto_fix_eligibility(self):
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)

        self.assertIn("function normalizedScoreValue(value: number | string | undefined): number | null", review_source)
        self.assertIn("if (score >= 0.90) return 'high'", review_source)
        self.assertIn("const AUTO_IMPORT_CONFIDENCE_THRESHOLD = 0.60", review_source)
        self.assertIn("export const REVIEW_PAGE_SIZE = 100", review_source)
        self.assertIn("if (score >= AUTO_IMPORT_CONFIDENCE_THRESHOLD) return 'medium'", review_source)
        # #596: both builders also require a proven identity.
        # D04: one shared rule; auto-import also needs matching_decision.action_allowed.
        self.assertIn("auto_fix_eligible: isImportable && identityValidated === true && decision?.action_allowed === true", review_source)
        self.assertIn("&& input.confidenceScore !== null && input.confidenceScore >= AUTO_IMPORT_CONFIDENCE_THRESHOLD", review_source)
        self.assertEqual(review_source.count("const autoFixEligible = eligibility.auto_fix_eligible;"), 2)
        self.assertIn("Review required because this match is below the 60% auto-import threshold.", review_source)
        self.assertIn("Auto-import eligible — ${formatPercent(confidenceScore)} confidence.", review_source)
        self.assertIn("const autoFixRequiresReview = false", review_source)
        self.assertIn("const selectedConfidence = selectedMatch ? selectedMatch.confidence_level : null", review_source)
        self.assertIn("selectedConfidenceText || (item.confidence ? `${item.confidence} confidence` : '')", review_source)
        self.assertIn("const selectedMatchActive = Boolean(selectedMatch)", review_source)
        self.assertIn("const blockedActive = shouldShowBlockedBucket(item, mbid, selectedMatch, targetPreviewState)", review_source)
        self.assertIn("const visibleMatchBucket: MatchBucket = audioMismatchActive", review_source)
        self.assertIn(": blockedActive", review_source)
        self.assertIn("const staleStoredReason = selectedMatchActive && /preflight failed|failed tracklist preflight|rejected selected musicbrainz release/i.test(item.reason || '')", review_source)
        self.assertIn("const visibleMatchNote = (selectedMatchActive && !audioMismatchActive) || decisionBannerShown ? '' : matchNote", review_source)
        self.assertIn("actionLabel(item, selectedMatch, targetPreviewState?.preview)", review_source)
        self.assertIn("Next: {visibleBlockHint}", review_source)

    def test_import_review_target_preview_gates_apply(self):
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)
        client_source = (root / "frontend" / "src" / "api" / "client.ts").read_text(encoding="utf-8")
        types_source = (root / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")

        self.assertIn("type TargetPreviewState", review_source)
        self.assertIn("function targetPreviewKey(item: ReviewItem, selectedMatch?: SelectedMatch): string", review_source)
        self.assertIn("function TargetPathPreviewPanel({ state }: { state?: TargetPreviewState })", review_source)
        self.assertIn("function targetPreviewBlockReason(", review_source)
        self.assertIn("Import blocked until the target path preview finishes.", review_source)
        self.assertIn("Import blocked by target path preview:", review_source)
        self.assertIn("previewImportTarget({", review_source)
        self.assertIn("delete next[item.id]", review_source)
        self.assertIn("Target path preview passed.", review_source)
        self.assertIn("Target preview", review_source)
        self.assertIn("Show target details", review_source)
        self.assertIn("Track matches ({trackData.matched_count}/{trackData.mb_track_count})", review_source)
        self.assertIn("Save ID only", review_source)
        self.assertNotIn("Save Release Group ID", review_source)
        self.assertIn("getReviewQueue({ ...params, limit: REVIEW_PAGE_SIZE, offset, status: serverStatus })", review_source)
        self.assertIn("const params = { origin_type: sourceFilter, search: debouncedQuery, evidence_only: evidenceOnly }", review_source)
        self.assertNotIn("if (!selectedMatch || selectedMatch.source === 'manual') return '';", review_source)
        self.assertNotIn("if (!importLike || !selectedMatch || selectedMatch.source === 'manual') return '';", review_source)

        self.assertIn("export function previewImportTarget", client_source)
        self.assertIn("'/api/folders/import-target-preview'", client_source)
        self.assertIn("export interface ImportTargetPreviewResponse", types_source)
        self.assertIn("next_action?: 'import' | 'verify_or_cleanup_unmatched' | 'resolve_conflict' | 'blocked'", types_source)
        self.assertIn("cleanup_required_count?: number", types_source)
        self.assertIn("rejected_cleanup_count?: number", types_source)
        self.assertIn("album_folder_uses_release_group_id: boolean", types_source)
        self.assertIn("preview.next_action === 'verify_or_cleanup_unmatched'", review_source)
        self.assertIn("Needs cleanup", review_source)
        self.assertIn("Cleanup candidates:", review_source)
        self.assertIn("Rejected cleanup:", review_source)
        self.assertIn("automatic verification", review_source)

    def test_import_review_reconcile_job_endpoint_and_status_unknown(self):
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)
        client_source = (root / "frontend" / "src" / "api" / "client.ts").read_text(encoding="utf-8")
        app_source = app_family_source()

        self.assertIn('@app.post("/api/import/reconcile-job")', app_source)
        self.assertIn('def import_reconcile_job():', app_source)
        self.assertIn('"status": "import_job_missing"', app_source)
        self.assertIn('"status": "returned_to_review"', app_source)
        self.assertIn('"status": "likely_completed"', app_source)
        self.assertIn('retryable?: boolean', client_source)
        self.assertIn('handled?: boolean', client_source)
        self.assertIn('"step": "format_policy_handled"', app_source)
        self.assertIn('"handled": True', app_source)
        self.assertIn('_is_music_format_policy_handled_error(last)', app_source)
        self.assertIn('markPolicyHandled', review_source)
        self.assertIn('if (rec.handled)', review_source)
        # A policy answer counts only when it is about this job (PR #891 C1).
        self.assertIn('if (rec?.handled && !reconcileUnproven(rec, requestKind, currentJobId))', review_source)
        # Only answers that prove the job ended return the item; others stay unknown (PR #891 N4).
        self.assertIn("['returned_to_review', 'not_found', 'import_job_missing', 'cancelled'].includes(rec.status)", review_source)
        self.assertIn("Connection lost — retrying ${consecutiveErrors}/3", review_source)
        self.assertIn("Status unknown — reconciliation needed.", review_source)
        self.assertIn("Job missing — returned to review.", review_source)
        self.assertIn("returned to review", review_source)
        self.assertIn("status unknown", review_source)
        self.assertNotIn("Lost contact with backend — check the Jobs page for live status.", review_source)

    def test_review_queue_uses_lightweight_status_loaders(self):
        root = Path(__file__).resolve().parents[1]
        app_source = app_family_source()

        self.assertIn("def _load_pending_reviews(*, prune_resolved: bool = True, strict: bool = False) -> list:", app_source)
        self.assertIn("_load_pending_reviews(prune_resolved=False)", app_source)
        # ARCH-033 N3: the Beets-backed prune checks run BEFORE the queue lock
        # is taken, so a slow Beets never serializes queue readers/writers.
        self.assertIn("resolutions = _compute_prune_resolutions(_read_pending_snapshot())", app_source)
        self.assertIn("def _import_skipped_items(limit: int = 500, *, deep_scan: bool = True,", app_source)
        self.assertIn('skipped_deep_scan = status_filter == "skipped"', app_source)
        self.assertIn("_import_skipped_items(skipped_limit, deep_scan=skipped_deep_scan, max_log_lines=skipped_max_log_lines)", app_source)
    def test_backend_import_target_preview_is_read_only_and_release_group_based(self):
        root = Path(__file__).resolve().parents[1]
        app_source = app_family_source()

        self.assertIn('@app.post("/api/folders/import-target-preview")', app_source)
        self.assertIn("def _build_import_target_preview(payload: Dict[str, Any])", app_source)
        self.assertIn("beets_adapter.preview_destinations(", app_source)  # Beets' own paths: config
        self.assertIn('"release_group_id"', app_source)
        self.assertIn('"album_folder_uses_release_group_id"', app_source)
        self.assertIn('"next_action": next_action', app_source)
        self.assertIn('"verify_or_cleanup_unmatched"', app_source)
        self.assertIn('"cleanup_required_count": cleanup_required_count', app_source)
        self.assertIn('"rejected_cleanup_count": rejected_cleanup_count', app_source)
        self.assertIn('"target_folder_conflict"', app_source)
        self.assertIn('"placeholder_warning_count"', app_source)
        self.assertIn('"release_id_path_warning_count"', app_source)
        preview_block = app_source[
            app_source.index("def _build_import_target_preview"):
            app_source.index("@app.post(\"/api/folders/import-target-preview\")")
        ]
        self.assertNotIn("jobs.start_python", preview_block)
        self.assertNotIn("_beet_run", preview_block)
        self.assertNotIn(".mkdir(", preview_block)
        self.assertNotIn(".rename(", preview_block)
        self.assertNotIn(".unlink(", preview_block)


    def test_blocked_review_items_offer_guarded_file_cleanup(self):
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)
        client_source = (root / "frontend" / "src" / "api" / "client.ts").read_text(encoding="utf-8")
        types_source = (root / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")
        app_source = app_family_source()

        self.assertIn("function selectedCleanupSourceFiles", review_source)
        self.assertIn("const CLEANUP_TRACK_STATUSES = new Set<TrackRow['status']>([", review_source)
        self.assertIn("'unmatched_extra'", review_source)
        self.assertIn("'ignored_for_this_import'", review_source)
        self.assertIn("'conflicting'", review_source)
        self.assertIn("'acoustid_verified'", review_source)
        self.assertIn("'verified_match'", review_source)
        self.assertIn("selectedCleanupSourceFiles(selectedMatch, targetPreviewState?.preview)", review_source)
        self.assertIn("onCleanupFiles", review_source)
        self.assertNotIn("Verify with fingerprint", review_source)
        # The button names no action; the confirmation dialog says delete vs quarantine.
        self.assertIn("Remove {cleanupFiles.length} rejected file{cleanupFiles.length === 1 ? '' : 's'}…", review_source)
        self.assertIn("const runCleanupFiles = useCallback", review_source)
        self.assertIn("cleanupReviewFiles({", review_source)
        self.assertIn("action: 'quarantine_rejected'", review_source)
        self.assertIn("pending_review_removed || result.remaining_audio_count === 0", review_source)
        self.assertIn("shown · items {pageStart}–{pageEnd} of {total}", review_source)

        self.assertIn("export function cleanupReviewFiles", client_source)
        self.assertIn("'/api/import/review-files/cleanup'", client_source)
        self.assertIn("ImportReviewFileCleanupPayload", client_source)
        self.assertIn("export interface ImportReviewFileCleanupPayload", types_source)
        self.assertIn("export interface ImportReviewFileCleanupResponse", types_source)
        self.assertIn("quarantine_rejected", types_source)
        self.assertIn("pending_review_removed: boolean", types_source)

        self.assertIn('@app.post("/api/import/review-files/cleanup")', app_source)
        self.assertIn("def cleanup_import_review_files():", app_source)
        self.assertIn("_pending_review_matches(folder_path, review_item_id)", app_source)
        self.assertIn("outside_review_folder", app_source)
        self.assertIn("resolved.suffix.lower() not in AUDIO_EXT", app_source)
        self.assertIn("IMPORT_REVIEW_QUARANTINE_DIR", app_source)
        # #380 F3: a client-claimed delete_* is downgraded to restorable quarantine.
        self.assertIn('action = "quarantine_" + action[len("delete_"):]', app_source)
        self.assertIn("_remove_pending_review_for_path(folder_path, log)", app_source)
        self.assertIn("_mark_pending_review_status(", app_source)
        self.assertIn("_record_ai_review_decision(", app_source)

    def test_rejected_file_cleanup_requires_explicit_confirmation(self):
        # 0.5.1 hotfix (REV-01): viewing an item never quarantines or deletes files.
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)

        self.assertIn("function persistSubmittedItemIds", review_source)
        self.assertIn("restoredStaleSubmittedIds", review_source)
        self.assertIn("hiddenByActiveJob", review_source)
        self.assertIn("activeJobHiddenCount", review_source)
        # No view-triggered cleanup effect remains.
        self.assertNotIn("AUTO_QUARANTINE_REJECTED_MAX_FILES", review_source)
        self.assertNotIn("autoCleanupKeysRef", review_source)
        self.assertNotIn("Auto-quarantin", review_source)
        self.assertNotIn("Auto-purg", review_source)
        self.assertEqual(review_source.count("cleanupReviewFiles({"), 1)
        # The button only opens a confirmation listing the files and the action.
        self.assertIn("onCleanupFiles={() => requestCleanupFiles(activeItem)}", review_source)
        request = review_source[review_source.index("const requestCleanupFiles = useCallback"):review_source.index("const runCleanupFiles = useCallback")]
        self.assertIn("selectedCleanupSourceFiles(sm, preview)", request)
        self.assertIn("setConfirmIntent({ kind: 'cleanup_files', item, files, wrongAudio: hasWrongAudioCleanupMismatch(sm, preview) })", request)
        self.assertNotIn("cleanupReviewFiles(", request)
        self.assertIn("else if (intent.kind === 'cleanup_files') void runCleanupFiles(intent.item, intent.files)", review_source)
        self.assertIn("{intent.files.map((file) => (", review_source)
        self.assertIn("'Quarantine Rejected Files'", review_source)
        # #392: this path only quarantines (restorable); it never asks to delete.
        self.assertNotIn("Permanently Delete Rejected Files", review_source)
        self.assertNotIn("'delete_rejected'", review_source)
        run = review_source[review_source.index("const runCleanupFiles = useCallback"):review_source.index("const runDeleteFolder = useCallback")]
        self.assertIn("action: 'quarantine_rejected'", run)
        self.assertIn("allow_delete: false", run)
        self.assertNotIn("allow_delete: true", run)
        self.assertIn("cleanupResultMessage(result)", run)
        self.assertIn("pending_review_removed || result.remaining_audio_count === 0", run)
    def test_saved_revalidated_track_mapping_hydrates_selected_match(self):
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)
        types_source = (root / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")

        self.assertIn("track_mapping?: ImportWithIdPayload['track_mapping']", types_source)
        self.assertIn("track_match_count?: number | null", types_source)
        self.assertIn("function savedSelectedMatch(item: ReviewItem): SelectedMatch | null", review_source)
        self.assertIn("if (!suggestion?.track_mapping?.length) return null", review_source)
        self.assertIn("const saved = savedSelectedMatch(item)", review_source)
        self.assertIn("if (saved) next[item.id] = saved", review_source)
        self.assertIn("const mapping = ((suggestion.track_mapping ?? []) as TrackRow[]).filter(Boolean)", review_source)
        # D04: importability comes from the shared backend-preflight mirror, not the row count alone.
        self.assertIn("const isImportable = eligibility.is_importable;", review_source)
        self.assertIn("&& input.isReleaseGroupUsable && input.hasRepresentativeRelease && input.importableTrackCount > 0", review_source)
    def test_background_import_strip_uses_clear_queue(self):
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)

        self.assertIn("onClearQueue", review_source)
        self.assertIn("Clear queue", review_source)
        self.assertIn("Reconcile all", review_source)
        self.assertIn("onReconcileAll", review_source)
        self.assertNotIn("Refresh queue", review_source)
        # An unknown outcome may still be running: it is not clearable (PR #891).
        self.assertIn("const clearable = list.filter((j) => !isActiveBgJob(j) && !isUnresolvedBgJob(j)).length", review_source)
        self.assertIn("if (isActiveBgJob(job) || isUnresolvedBgJob(job)) next[itemId] = job", review_source)
        self.assertIn("else submittedItemIdsRef.current.delete(itemId)", review_source)
        self.assertIn("status: 'status_unknown'", review_source)
        self.assertIn("'import_job_missing'", review_source)
        self.assertIn("'returned_to_review'", review_source)
        self.assertIn("job.status === 'returned_to_review' && liveIds.has(id)", review_source)

    def test_auto_enqueue_failed_is_failed_not_ready(self):
        root = Path(__file__).resolve().parents[1]
        app_source = app_family_source()
        body = app_source[app_source.index('def _review_queue_status_matches'):app_source.index('def _review_row_has_evidence')]
        self.assertIn('"auto_enqueue_failed"', body)
        self.assertIn('"format_policy_rejected"', body)
        self.assertIn('not_ready_statuses', body)
        self.assertIn('status_key not in not_ready_statuses', body)

    def test_frontend_auto_enqueue_failed_bucket_is_failed(self):
        root = Path(__file__).resolve().parents[1]
        review_source = _review_page_source(root)
        body = review_source[review_source.index('function itemMatchBucket'):review_source.index('function partialFullAlbumMismatch')]
        self.assertIn('const explicitFailed = new Set', body)
        self.assertIn("'auto_enqueue_failed'", body)
        self.assertIn("if (explicitFailed.has(statusKey)) return 'failed';", body)
        failed_block = body[body.index('const explicitFailed'):body.index('const explicitBlocked')]
        blocked_block = body[body.index('const explicitBlocked'):body.index("if (item.blocked_reason")]
        self.assertNotIn("'format_policy_rejected'", failed_block)
        self.assertIn("'format_policy_rejected'", blocked_block)
if __name__ == "__main__":
    unittest.main()
