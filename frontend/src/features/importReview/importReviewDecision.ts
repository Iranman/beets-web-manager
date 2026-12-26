/**
 * Import Review action decisions (ARCH-005).
 *
 * The backend is the authority: backend/import_review_decision.py implements
 * exactly these rules, and the apply path asks it for the final verdict
 * (POST /api/import-review/decision). This module is the page's instant
 * mirror of that authority. It holds every decision rule the page used to
 * compute inline, as pure functions with no React and no I/O; the page only
 * displays what they return.
 *
 * Both implementations run against the same cases in CI
 * (frontend/tests/fixtures/import_review_decision_cases.json), so a rule changed on
 * one side only fails the build.
 */
import type { ImportTargetPreviewResponse, ReviewEvidence, ReviewItem } from '../../api/types';

export type MatchBucket = 'ready' | 'blocked' | 'audio_mismatch' | 'failed' | 'no_candidate' | 'needs_id';

// 'unverified': a text/MusicBrainz-score match with no fingerprint proof for
// this candidate. It is never shown as high confidence or auto-import eligible.
export type MatchConfidenceLevel = 'high' | 'medium' | 'low' | 'unverified' | 'blocked' | 'not_importable';

export interface TrackRow {
  num: number;
  local_title: string;
  mb_title: string;
  mb_trackid: string;
  status:
    | 'matched'
    | 'fuzzy'
    | 'verified_match'
    | 'acoustid_verified'
    | 'different'
    | 'conflicting'
    | 'missing'
    | 'extra'
    | 'unmatched_extra'
    | 'ignored_for_this_import';
  source_path?: string;
  /** Index of the local file; GET /api/import-review/pending-audio streams it by this, never by path. */
  source_index?: number | null;
}

export type TargetPreviewState = {
  status: 'idle' | 'loading' | 'ready' | 'error';
  key: string;
  preview?: ImportTargetPreviewResponse;
  error?: string;
};

export type SelectedMatch = {
  release_group_id: string;
  representative_release_id: string;
  artist: string;
  album: string;
  year: string;
  track_match_count: number | null;
  total_tracks: number | null;
  local_track_count: number | null;
  track_mapping: TrackRow[];
  preflight_status: 'passed' | 'failed' | 'stale' | 'not_run';
  preflight_reason: string;
  is_release_group_usable: boolean;
  is_importable: boolean;
  // #813: strictly weaker than is_importable — a human may deliberately
  // confirm-and-import this match (valid Release Group, no hard conflict) even
  // when it is not AUTOMATICALLY importable. Gates ONLY the explicit "Confirm
  // match & import" control, never any automatic/ready/auto-fix path.
  manual_import_allowed?: boolean;
  is_partial_import: boolean;
  confidence_score: number | null;
  confidence_level: MatchConfidenceLevel;
  auto_fix_eligible: boolean;
  auto_fix_requires_review: boolean;
  auto_fix_reason: string;
  missing_track_count: number;
  match_count: number | null;
  preflight_ok: boolean | null;
  identity_validated?: boolean | null;
  candidate_identity_error?: string;
  representative_release_group_id?: string;
  rejected_representative_release_id?: string;
  release_group_diagnostics?: Record<string, unknown>;
  source: 'ai' | 'candidate' | 'manual' | 'musicbrainz_acoustid' | 'musicbrainz' | string;
  ai_available?: boolean;
  ai_unavailable_reason?: string;
  matching_method?: string;
  warnings?: string[];
  action_eligibility?: unknown;
  eligibility_reason?: string;
  matching_contract?: Record<string, unknown>;
  acoustid_corroboration?: string;
  fingerprint_conflicts?: string[];
  recording_id_conflicts?: string[];
  title_mismatch_warnings?: string[];
  required_review?: boolean;
};

export const IMPORTABLE_TRACK_STATUSES = new Set<TrackRow['status']>([
  'matched',
  'fuzzy',
  'verified_match',
  'acoustid_verified',
]);

export function sameMbid(left?: string, right?: string): boolean {
  return Boolean(left && right && left.trim().toLowerCase() === right.trim().toLowerCase());
}

export function isMusicBrainzUuid(value?: string): boolean {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test((value ?? '').trim());
}

export function existingAlbumId(item: ReviewItem): number {
  return Number(item.existing_album_id || item.existing_album_ids?.[0] || 0);
}

export function preflightHasAudioMismatch(preflight?: ReviewEvidence['preflight']): boolean {
  return Boolean(preflight?.acoustid_mismatch);
}

export function hasAudioMismatchEvidence(item?: Pick<ReviewItem, 'evidence'>): boolean {
  return preflightHasAudioMismatch(item?.evidence?.preflight);
}

/**
 * The deterministic auto-import verdict for a pending_ai item (ARCH-005):
 * `true` eligible, `false` explicitly refused, `undefined` when the pipeline
 * emitted no verdict (recovery-carrier / quality-upgrade paths).
 *
 * The verdict comes from backend decide_auto_import (reasons like
 * `release_lookup_failed` / `no_release_group_verified`). On the real served
 * Review row the beets-skip producer stores it ONLY at
 * `evidence.deterministic_decision.auto_import.eligible`, so that is the
 * primary source. A top-level `item.auto_import` and
 * `evidence.preflight.matching_decision.action_allowed` are defensive
 * fallbacks for other paths. First present source wins; none present ->
 * undefined. Mirror of backend import_review_decision.pending_ai_auto_import_verdict.
 */
export function pendingAiAutoImportVerdict(item: ReviewItem): boolean | undefined {
  const detAuto = item.evidence?.deterministic_decision?.auto_import;
  if (detAuto && typeof detAuto === 'object' && 'eligible' in detAuto) return Boolean(detAuto.eligible);
  const auto = item.auto_import;
  if (auto && typeof auto === 'object' && 'eligible' in auto) return Boolean(auto.eligible);
  const decision = item.evidence?.preflight?.matching_decision;
  if (decision && typeof decision === 'object' && 'action_allowed' in decision) {
    return Boolean(decision.action_allowed);
  }
  return undefined;
}

export function itemMatchBucket(item: ReviewItem): MatchBucket {
  if (hasAudioMismatchEvidence(item)) return 'audio_mismatch';
  const statusKey = (item.status_key || item.status || '').trim().toLowerCase().replace(/[\s-]+/g, '_');
  const explicitFailed = new Set([
    'auto_enqueue_failed',
    'import_failed',
    'import_failed_needs_reconcile',
    'preflight_failed',
    'failed',
  ]);
  if (explicitFailed.has(statusKey)) return 'failed';
  const explicitBlocked = new Set([
    'blocked',
    'not_importable',
    'target_conflict',
    'purge_required',
    'duplicate_only',
    'duplicate_cleanup',
    'no_verified_tracks',
    'format_policy_rejected',
  ]);
  if (item.blocked_reason || explicitBlocked.has(statusKey)) return 'blocked';
  if (item.type === 'library_no_mb') return 'needs_id';
  if (item.type !== 'pending_ai') return item.mb_valid ? 'ready' : 'no_candidate';
  if (!item.mb_valid && !item.mb_albumid) return 'no_candidate';
  const preflight = item.evidence?.preflight;
  if (preflight && preflight.ok === false) return 'failed';
  // ARCH-005: a "ready" bucket is driven SOLELY by the deterministic verdict,
  // never by mb_valid/preflight.ok alone. An explicit refusal is never ready
  // (it goes to the existing no_candidate review bucket). Absent verdict keeps
  // the current bucket, so only an explicit negative demotes from ready.
  if (pendingAiAutoImportVerdict(item) === false) return 'no_candidate';
  return 'ready';
}

export function selectedImportRows(rows: TrackRow[] = []): TrackRow[] {
  return rows.filter((row) => IMPORTABLE_TRACK_STATUSES.has(row.status) && Boolean(row.source_path));
}

export function selectedImportSourceFiles(
  match?: Pick<SelectedMatch, 'track_mapping' | 'identity_validated'>,
  preview?: ImportTargetPreviewResponse,
): string[] {
  if (match?.identity_validated === false) return [];
  const conflicted = new Set(
    (preview?.tracks ?? [])
      .filter((track) => track.target_conflict && track.source_path)
      .map((track) => track.source_path),
  );
  const files = selectedImportRows(match?.track_mapping ?? [])
    .map((row) => row.source_path || '')
    .filter((path) => path && !conflicted.has(path));
  return [...new Set(files)];
}

export function actionLabel(item: ReviewItem, selectedMatch?: SelectedMatch, preview?: ImportTargetPreviewResponse): string {
  if (selectedMatch?.identity_validated === false) return 'Import blocked';
  if (item.type === 'library_no_mb') return item.target_kind === 'item' ? 'Attach recording ID' : 'Match album';
  const selectedCount = selectedMatch ? selectedImportSourceFiles(selectedMatch, preview).length : 0;
  const previewCount = preview?.tracks_to_import_count ?? selectedCount;
  if (selectedMatch?.is_partial_import) {
    const n = Math.max(0, Math.min(selectedCount || previewCount, previewCount));
    return existingAlbumId(item)
      ? `Repair ${n} matched track${n === 1 ? '' : 's'}`
      : `Import ${n} matched track${n === 1 ? '' : 's'}`;
  }
  if (selectedMatch?.auto_fix_eligible && selectedMatch.identity_validated === true) {
    return existingAlbumId(item) ? 'Complete Verified Repair' : 'Complete Verified Import';
  }
  return existingAlbumId(item) ? 'Repair with ID' : 'Import with ID';
}

export function targetPreviewBlockReason(
  item: ReviewItem,
  selectedMatch?: SelectedMatch,
  targetPreviewState?: TargetPreviewState,
): string {
  const importLike = item.type === 'pending_ai' && !existingAlbumId(item);
  if (!importLike || !selectedMatch) return '';
  if (!selectedMatch.is_importable) return '';
  if (!targetPreviewState || targetPreviewState.status === 'idle') {
    return 'Import blocked until the target path preview is available.';
  }
  if (targetPreviewState.status === 'loading') {
    return 'Import blocked until the target path preview finishes.';
  }
  if (targetPreviewState.status === 'error') {
    return targetPreviewState.error || 'Import blocked because the target path preview failed.';
  }
  const preview = targetPreviewState.preview;
  if (!preview) return 'Import blocked until the target path preview is available.';
  if (!preview.safe) {
    if (preview.next_action === 'verify_or_cleanup_unmatched') {
      return 'Import blocked: no verified tracks selected after automatic verification; purge/quarantine the unmatched source file or choose another match.';
    }
    return preview.blocked_reasons?.[0]
      ? `Import blocked by target path preview: ${preview.blocked_reasons[0]}.`
      : 'Import blocked because the target path preview is not safe.';
  }
  const selectedCount = selectedImportSourceFiles(selectedMatch, preview).length;
  const previewCount = preview.tracks_to_import_count ?? selectedCount;
  if (previewCount < 1 || selectedCount < 1) return 'Import blocked: no verified tracks selected for import.';
  if (previewCount !== selectedCount) return 'Import blocked: selected file count does not match target preview.';
  return '';
}

export const IDENTITY_REJECTED_REASON = 'Import blocked: representative release does not belong to selected Release Group.';

// Backend _AI_ARTIST_REJECTION_PREFIX: the artist gate's rejection text.
const AI_ARTIST_REJECTION_PREFIX = 'Rejected: artist mismatch.';

/** The identity fields of a suggestion that may have rejected a candidate. */
export type IdentityRejectionSource = {
  identity_validated?: boolean | null;
  candidate_identity_error?: string;
  mb_releasegroupid?: string;
  representative_mb_albumid?: string;
  mb_albumid?: string;
  /** The suggestion's backend album preflight: authoritative for this same candidate (D04). */
  preflight?: ReviewEvidence['preflight'] | null;
  preflight_note?: string;
  review_evidence?: Pick<ReviewEvidence, 'deterministic_decision'>;
};

/**
 * The backend's identity rejection that still applies to a candidate, or null.
 * The candidate track comparison only checks Release Group membership, so an
 * artist-gate rejection the suggestion recorded for the same Release Group (or
 * release) must survive when a match is rebuilt from that comparison. Any other
 * stored rejection (membership) is recomputed by that comparison, so it is not
 * kept (#580).
 */
export function identityRejectionFor(
  releaseGroupId: string,
  releaseId: string,
  source?: IdentityRejectionSource,
): string | null {
  if (source?.identity_validated !== false) return null;
  const error = (source.candidate_identity_error || '').trim();
  if (!error.startsWith(AI_ARTIST_REJECTION_PREFIX)) return null;
  const sameCandidate = sameMbid(releaseGroupId, source.mb_releasegroupid)
    || sameMbid(releaseId, source.representative_mb_albumid || source.mb_albumid);
  return sameCandidate ? error : null;
}

export function applyBlockReason(
  item: ReviewItem,
  mbid: string,
  selectedMatch?: SelectedMatch,
  targetPreviewState?: TargetPreviewState,
): string {
  const releaseGroupId = mbid.trim();
  if (!releaseGroupId) {
    return item.target_kind === 'item'
      ? 'Enter or select a MusicBrainz recording ID first.'
      : 'Enter or select a MusicBrainz Release Group ID first.';
  }
  const importLike = item.type === 'pending_ai' && !existingAlbumId(item);
  if (!importLike) {
    // A repair retags an existing album, so a rejected identity blocks it too.
    if (selectedMatch?.identity_validated === false) {
      return selectedMatch.candidate_identity_error || IDENTITY_REJECTED_REASON;
    }
    if (selectedMatch?.preflight_status === 'failed') {
      // The backend reason, never a guess: a failed status can be an
      // identity refusal whose tracklist passed.
      return selectedMatch.preflight_reason || 'Import blocked because this candidate failed preflight.';
    }
    return '';
  }
  if (!selectedMatch) {
    return 'Select the visible MusicBrainz match first so its track comparison controls the import.';
  }
  if (!sameMbid(selectedMatch.release_group_id, releaseGroupId)) {
    return 'Import blocked because the visible match and Release Group ID field are out of sync.';
  }
  if (!isMusicBrainzUuid(selectedMatch.release_group_id)) {
    return 'Import blocked because this candidate does not include a valid MusicBrainz Release Group ID.';
  }
  if (!isMusicBrainzUuid(selectedMatch.representative_release_id)) {
    return 'Import blocked because this candidate does not include a representative release for tracklist comparison.';
  }
  if (selectedMatch.identity_validated === false) {
    return selectedMatch.candidate_identity_error || IDENTITY_REJECTED_REASON;
  }
  if (!selectedMatch.track_mapping.length) {
    return 'Import blocked until the visible candidate track comparison finishes.';
  }
  if (selectedMatch.preflight_status === 'not_run' || selectedMatch.preflight_status === 'stale') {
    return 'Import blocked until preflight is refreshed for the selected visible candidate.';
  }
  if (selectedMatch.preflight_status === 'failed') {
    return selectedMatch.preflight_reason || 'Import blocked because this candidate failed preflight.';
  }
  if (!selectedMatch.is_importable) {
    return selectedMatch.preflight_reason || 'Import blocked because the selected match is not importable.';
  }
  const previewBlock = targetPreviewBlockReason(item, selectedMatch, targetPreviewState);
  if (previewBlock) return previewBlock;
  return '';
}

export function storedBlockedReason(item: ReviewItem): string {
  if (item.blocked_reason) return item.blocked_reason;
  const text = [item.status, item.reason].filter(Boolean).join(' ');
  return /\bblock(?:ed|ing)?\b/i.test(text) ? item.reason || item.status || 'Import blocked.' : '';
}

export function storedBlockedNextAction(item: ReviewItem): string {
  return item.blocked_next_action || '';
}

export function actionBlockReasonForFilter(
  item: ReviewItem,
  mbid: string,
  selectedMatch?: SelectedMatch,
  targetPreviewState?: TargetPreviewState,
): string {
  const selectedBlock = selectedMatch ? applyBlockReason(item, mbid, selectedMatch, targetPreviewState) : '';
  return selectedBlock || storedBlockedReason(item);
}

export function shouldShowBlockedBucket(
  item: ReviewItem,
  mbid: string,
  selectedMatch?: SelectedMatch,
  targetPreviewState?: TargetPreviewState,
): boolean {
  if (item.type === 'skipped' || hasAudioMismatchEvidence(item)) return false;
  return Boolean(actionBlockReasonForFilter(item, mbid, selectedMatch, targetPreviewState));
}

export function shouldShowReadyBucket(
  item: ReviewItem,
  mbid: string,
  selectedMatch?: SelectedMatch,
  targetPreviewState?: TargetPreviewState,
): boolean {
  if (item.type === 'skipped' || hasAudioMismatchEvidence(item)) return false;
  // ARCH-005: a refused deterministic verdict is never Ready, even when the
  // selected match is importable (decide_auto_import can refuse a folder whose
  // chosen candidate is itself verified/importable, e.g. release_lookup_failed).
  if (pendingAiAutoImportVerdict(item) === false) return false;
  if (shouldShowBlockedBucket(item, mbid, selectedMatch, targetPreviewState)) return false;
  if (!selectedMatch) return false;
  if (!selectedMatch.is_importable) return false;
  if (!sameMbid(selectedMatch.release_group_id, mbid)) return false;
  if (!isMusicBrainzUuid(selectedMatch.release_group_id)) return false;
  if (!isMusicBrainzUuid(selectedMatch.representative_release_id)) return false;
  if (selectedMatch.preflight_status !== 'passed') return false;
  const preview = targetPreviewState?.status === 'ready' ? targetPreviewState.preview : undefined;
  if (!preview || !preview.safe) return false;
  if ((preview.real_conflict_count ?? 0) > 0) return false;
  const selectedCount = selectedImportSourceFiles(selectedMatch, preview).length;
  const previewCount = preview.tracks_to_import_count ?? selectedCount;
  return selectedCount > 0 && previewCount > 0 && selectedCount === previewCount;
}

export function blockedActionHint(reason: string): string {
  const value = reason.toLowerCase();
  if (value.includes('music format preferences') || value.includes('format policy')) return 'Choose another source or update Music Format Preferences before retrying.';
  if (value.includes('target path')) return 'Fix the target path conflict, then retry this item.';
  if (value.includes('out of sync') || value.includes('visible musicbrainz match')) return 'Select the visible candidate again so the ID field and comparison agree.';
  if (value.includes('release group id') || value.includes('valid musicbrainz')) return 'Use Find Match or enter a valid MusicBrainz Release or Release Group ID.';
  // The tracklist matched; never suggest deleting a correct album's audio.
  if (value.includes('identity was not verified') || value.includes('identity not verified')) return 'Review the identity evidence, then confirm the match by hand or choose another candidate.';
  if (value.includes('preflight') || value.includes('tracklist') || value.includes('not importable')) return 'Choose a release that matches the files, or delete the source folder if the audio is wrong.';
  if (value.includes('no verified tracks') || value.includes('selected file count')) return 'Adjust the selected track mapping before importing.';
  return 'Resolve this block before importing; uncertain audio stays in review.';
}

/** One decision input: the item, the ID in the field, the selected match and the target preview. */
export interface ImportReviewDecisionEntry {
  item: ReviewItem;
  mbid: string;
  selected_match?: SelectedMatch | null;
  target_preview_state?: TargetPreviewState | null;
}

/** The decision payload; identical in shape to the backend's. */
export interface ImportReviewDecision {
  match_bucket: MatchBucket;
  blocked: boolean;
  ready: boolean;
  can_apply: boolean;
  apply_block_reason: string;
  block_reason: string;
  next_action: string;
  action_label: string;
  selected_source_files: string[];
}

/** The full decision for one entry (mirror of backend import_review_decision.decide). */
export function decideImportReview(entry: ImportReviewDecisionEntry): ImportReviewDecision {
  const item = entry.item;
  const mbid = entry.mbid ?? '';
  const selectedMatch = entry.selected_match ?? undefined;
  const targetPreviewState = entry.target_preview_state ?? undefined;
  const preview = targetPreviewState?.preview;
  const applyReason = applyBlockReason(item, mbid, selectedMatch, targetPreviewState);
  const blockReason = applyReason || storedBlockedReason(item);
  const nextAction = applyReason
    ? blockedActionHint(applyReason)
    : storedBlockedNextAction(item) || (blockReason ? blockedActionHint(blockReason) : '');
  return {
    match_bucket: itemMatchBucket(item),
    blocked: shouldShowBlockedBucket(item, mbid, selectedMatch, targetPreviewState),
    ready: shouldShowReadyBucket(item, mbid, selectedMatch, targetPreviewState),
    can_apply: !applyReason,
    apply_block_reason: applyReason,
    block_reason: blockReason,
    next_action: nextAction,
    action_label: actionLabel(item, selectedMatch, preview),
    selected_source_files: selectedMatch ? selectedImportSourceFiles(selectedMatch, preview) : [],
  };
}
