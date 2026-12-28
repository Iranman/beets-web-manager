import { errorMessage, isEngineOffline, sentences } from '../../lib/errors';
import { SingletonReviewActions } from './SingletonReviewActions';
import {
  Dialog,
  DialogBackdrop,
  DialogPanel,
  DialogTitle,
  Disclosure,
  DisclosureButton,
  DisclosurePanel,
  Switch,
} from '@headlessui/react';
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import Card from '@mui/material/Card';
import CardContent from '@mui/material/CardContent';
import Chip from '@mui/material/Chip';
import LinearProgress from '@mui/material/LinearProgress';
import TextField from '@mui/material/TextField';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { KeyboardEvent as ReactKeyboardEvent } from 'react';
import { Link, useNavigate } from 'react-router';
import { apiGet } from '../../lib/api';
import {
  albumAddMbids,
  apiErrorBody,
  attachRecording,
  cleanupReviewFiles,
  cleanupStaleReview,
  confirmAttachRecording,
  deleteReviewFolder,
  deletePendingReview,
  getFolderStats,
  getJob,
  getLibraryMissingMbIds,
  getReleaseArt,
  getReviewQueue,
  importWithId,
  matchAlbum,
  decideImportReviewRemote,
  previewImportTarget,
  revalidateImportReview,
  reconcileImportJob,
  reimportDisk,
  suggestAlbum,
  suggestFolder,
  suggestItem,
  validateManualMusicBrainzId,
} from '../../api/client';
import { ReconciliationReviewPanel } from './ReconciliationReviewPanel';
import { MissingIdsBatchPanel } from './MissingIdsBatchPanel';
import { MbidLink, getRecoveryIdentity, getRecoveryStage, isValidMbid } from './MbidLink';
import type { MbEntity } from './MbidLink';
import { RecoveryReviewCard } from './RecoveryReviewCard';
import { AltCandidatesPanel } from './AltCandidatesPanel';
import {
  sameMbid,
  isMusicBrainzUuid,
  existingAlbumId,
  hasAudioMismatchEvidence,
  itemMatchBucket,
  pendingAiAutoImportVerdict,
  selectedImportRows,
  selectedImportSourceFiles,
  actionLabel,
  applyBlockReason,
  storedBlockedReason,
  storedBlockedNextAction,
  shouldShowBlockedBucket,
  shouldShowReadyBucket,
  blockedActionHint,
  identityRejectionFor,
} from './importReviewDecision';
import { SleeveNowPlaying, SleevePlayButton, useSleevePlayer } from '../../components/SleevePlayer';
import type { IdentityRejectionSource, MatchBucket, MatchConfidenceLevel, TrackRow, TargetPreviewState, SelectedMatch } from './importReviewDecision';
import { MusicBrainzUnavailableNotice, acoustidNotCheckedText, fingerprintNotCheckedLabel } from '../../components/MusicBrainzUnavailableNotice';
import { AlbumPlaceholder } from '../../components/SleeveArt';
import type {
  AiSuggestResponse,
  ReviewPreflight,
  AiSuggestion,
  AttachRecordingResponse,
  DeleteReviewFolderResponse,
  FolderStatsResponse,
  ImportReviewFileCleanupResponse,
  ImportReviewManualIdResponse,
  ImportReviewRevalidateJobStart,
  ImportReviewRevalidateResponse,
  ImportReviewRevalidateResult,
  ImportTargetPreviewResponse,
  ImportWithIdPayload,
  JobStartResponse,
  LibraryMissingMbKind,
  LibraryMissingMbResponse,
  RecordingLocalEvidence,
  ReimportDiskPayload,
  ReviewCandidate,
  ReviewCounts,
  ReviewOriginCounts,
  ReviewOriginType,
  ReviewEvidence,
  ReviewItem,
  ReviewItemType,
  ReviewRecordingCandidate,
} from '../../api/types';

/** Unified filter for the Review Queue. Type-based (pending_ai, skipped; sent to the
 *  server) and state-based (ready, blocked, audio_mismatch, no_candidate, failed; the
 *  loaded page only) filters live in one row. Library rows missing MusicBrainz IDs
 *  are not import decisions: they are on Workbench > Missing IDs (mode="missing_ids"). */
export type QueueFilter =
  | 'all'
  | 'pending_ai'
  | 'skipped'
  | 'ready'
  | 'blocked'
  | 'audio_mismatch'
  | 'no_candidate'
  | 'failed';

type SourceFilter = ReviewOriginType;
type ReviewBucket = Exclude<ReviewItemType, 'all'>;

type ActionState = {
  status: 'idle' | 'running' | 'success' | 'warning' | 'error';
  message: string;
  jobId?: string;
};


type ManualValidationState = {
  status: 'idle' | 'checking' | 'valid' | 'error';
  message: string;
  statusLines?: string[];
  musicbrainzUrl?: string;
  entityType?: ImportReviewManualIdResponse['entity_type'];
  releaseGroupCandidates?: NonNullable<ImportReviewManualIdResponse['release_group_candidates']>;
  selectedRecordingCandidate?: ReviewRecordingCandidate;
};


/** Everything a confirmed apply/import submits, captured when its dialog
 * opens. The run functions submit exactly this and never re-read live page
 * state, so a result landing while the dialog is open (Find Match, manual-ID
 * validation, a reload) cannot change the identity the user confirmed. */
type ApplySnapshot = {
  mbid: string;
  selectedMatch?: SelectedMatch;
  targetPreviewState?: TargetPreviewState;
  suggestion?: AiSuggestResponse;
};

type ConfirmIntent =
  | { kind: 'apply'; item: ReviewItem; mbid: string; entity: MbEntity; snapshot: ApplySnapshot }
  // #813: an explicit, human-confirmed import of a match that is NOT
  // automatically importable but IS manual_import_allowed (valid Release
  // Group, no hard conflict, safe target preview). Runs the controlled
  // import-with-id path; the human click is the authorization.
  | {
    kind: 'confirm_import';
    item: ReviewItem;
    releaseGroupId: string;
    representativeReleaseId: string;
    selectedMatch: SelectedMatch;
    targetPreviewState?: TargetPreviewState;
  }
  | { kind: 'dismiss'; item: ReviewItem }
  | { kind: 'delete_folder'; item: ReviewItem; folderStats?: FolderStatsResponse }
  | { kind: 'cleanup_files'; item: ReviewItem; files: string[]; wrongAudio: boolean }
  | { kind: 'attach_recording_confirm'; item: ReviewItem; mbid: string; candidate: ReviewRecordingCandidate }
  | { kind: 'revalidate'; ids: string[] }
  | { kind: 'clean_stale' }
  | { kind: 'return_unknown'; item: ReviewItem; jobId: string };

type BgJobStatus =
  | 'running'
  | 'still_running'
  | 'status_unknown'
  | 'import_job_missing'
  | 'returned_to_review'
  | 'success'
  | 'failed'
  | 'cancelled'
  | 'dismissed';

type BgJob = {
  jobId: string;
  status: BgJobStatus;
  label: string;
  message: string;
  item: ReviewItem;
  retryCount?: number;
  /** Kept with the job so a resumed poller applies the same success rule. */
  keepReviewAfterSuccess?: boolean;
  /** Which request started the job: reconciliation can only find import-folder
   * jobs by path, so for any other request "not found" proves nothing. */
  requestKind?: JobKind;
};

const JOB_FAILED_MESSAGE = 'The job failed. Open the job to see its log; Return to review lets you try again.';
const OUTCOME_STILL_UNKNOWN = 'Outcome still unknown: the server could not confirm whether the import finished. Open the job, use Retry status later, or Return to review anyway after checking the Library.';
const CANNOT_CONFIRM = "Web Manager can't confirm this automatically. Open Jobs to check whether it ran, or Return to review anyway.";

function outcomeUnknownMessage(err: unknown): string {
  return `Outcome unknown. ${plainRequestError(err, 'Checking whether the import finished')}`;
}

type JobKind = 'attach_recording' | 'match_album' | 'reimport' | 'import';

/** Answers the server derives from the source folder, not from a job it
 * found. Only an import-folder job (kind 'import') can be judged by them; a
 * record without a kind (saved by an older page) is treated the same as any
 * other non-folder job. */
const PATH_ONLY_RECONCILE = ['returned_to_review', 'not_found', 'import_job_missing', 'likely_completed'];

function reconcileUnproven(rec: { status: string; handled?: boolean; job_id?: string }, kind: JobKind | undefined, jobId: string): boolean {
  if (kind === 'import') return false;
  // The lookup also finds, by folder, the earlier Import job that put the
  // folder into review, and path-only answers echo the requested id. For any
  // other request only this very job's own status counts; without a stored
  // job id nothing can be proven.
  return !jobId || rec.job_id !== jobId || PATH_ONLY_RECONCILE.includes(rec.status);
}

/** The request kind of a background job. A record saved before kinds were
 * stored is an import-folder job when its item is a pending folder with no
 * existing library album; anything else stays unknown. */
function jobKindOf(job: BgJob): JobKind | undefined {
  if (job.requestKind) return job.requestKind;
  // A recovery (missing-track) folder targets an existing album even when the
  // item has no existing_album_id, so it is never a plain import.
  const recovery = job.item.evidence?.recovery_carrier || job.item.suggestion?.recovery_existing_album_id || getRecoveryIdentity(job.item);
  return job.item.type === 'pending_ai' && job.item.path && !existingAlbumId(job.item) && !recovery ? 'import' : undefined;
}

/** Reconciliation answers that prove the job is not running and did not
 * import; any other answer leaves the outcome unknown. */
function reconcileReturnsToReview(rec: { status: string }): boolean {
  return ['returned_to_review', 'not_found', 'import_job_missing', 'cancelled'].includes(rec.status);
}

function isActiveBgJob(job?: BgJob): boolean {
  return job?.status === 'running';
}

/** The job may still be running on the server: its outcome is not known. */
function isUnresolvedBgJob(job?: BgJob): boolean {
  return job?.status === 'status_unknown' || job?.status === 'still_running';
}

function isMissingBgJob(job?: BgJob): boolean {
  return job?.status === 'import_job_missing' || job?.status === 'returned_to_review';
}

const filters: Array<{ id: QueueFilter; label: string }> = [
  { id: 'all', label: 'All' },
  { id: 'pending_ai', label: 'Needs match' },
  { id: 'ready', label: 'Ready to Import' },
  { id: 'blocked', label: 'Blocked' },
  { id: 'audio_mismatch', label: 'Audio Mismatch' },
  { id: 'no_candidate', label: 'No Candidate' },
  { id: 'failed', label: 'Failed' },
  { id: 'skipped', label: 'Skipped' },
];

const originFilters: Array<{ id: SourceFilter; label: string }> = [
  { id: 'all', label: 'All' },
  { id: 'playlist', label: 'Playlist' },
  { id: 'batch_import', label: 'Batch' },
  { id: 'manual_import', label: 'Manual' },
  { id: 'downloads', label: 'Downloads' },
  { id: 'missing_track_acquisition', label: 'Missing Tracks' },
  { id: 'cleanup_leftover', label: 'Cleanup Leftovers' },
  { id: 'unknown', label: 'Unknown source' },
];

const typeLabels: Record<ReviewBucket, string> = {
  pending_ai: 'Needs match',
  skipped: 'Skipped',
  library_no_mb: 'Needs MB ID',
};

const typeTones: Record<ReviewBucket, string> = {
  pending_ai: 'border-amber-500/30 bg-amber-950/40 text-amber-200',
  skipped: 'border-graphite-700 bg-graphite-900 text-graphite-100',
  library_no_mb: 'border-cyan-500/30 bg-cyan-950/40 text-cyan-200',
};

const matchLabels: Record<MatchBucket, string> = {
  ready: 'Ready match',
  blocked: 'Blocked',
  audio_mismatch: 'Audio mismatch',
  failed: 'Failed preflight',
  no_candidate: 'No MB candidate',
  needs_id: 'Needs ID',
};

const matchTones: Record<MatchBucket, string> = {
  ready: 'border-emerald-500/30 bg-emerald-950/40 text-emerald-200',
  blocked: 'border-amber-500/40 bg-amber-950/40 text-amber-200',
  audio_mismatch: 'border-rose-500/40 bg-rose-950/40 text-rose-200',
  failed: 'border-rose-500/30 bg-rose-950/40 text-rose-200',
  no_candidate: 'border-graphite-700 bg-graphite-850 text-graphite-200',
  needs_id: 'border-cyan-500/30 bg-cyan-950/40 text-cyan-200',
};
const AUTO_IMPORT_CONFIDENCE_THRESHOLD = 0.60;

const POSSIBLY_IMPORTED_KEY = 'importReview_possiblyImported';

function persistSubmittedItemIds(ids: Set<string>) {
  try {
    if (ids.size) localStorage.setItem('importReview_submittedIds', JSON.stringify([...ids]));
    else localStorage.removeItem('importReview_submittedIds');
  } catch {}
}
/** Rows per page; the server sorts and filters the whole list before slicing. */
export const REVIEW_PAGE_SIZE = 100;
const SEARCH_DEBOUNCE_MS = 300;

export type ReviewPageMode = 'queue' | 'missing_ids';

const missingKindFilters: Array<{ id: LibraryMissingMbKind; label: string }> = [
  { id: 'all', label: 'All' },
  { id: 'album', label: 'Albums (no Release or Release Group ID)' },
  { id: 'item', label: 'Tracks (no Recording ID)' },
];

type PageResponse = {
  items: ReviewItem[];
  total: number;
  counts: ReviewCounts;
  originCounts: ReviewOriginCounts;
  kindCounts?: LibraryMissingMbResponse['counts'];
};


function wait(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** A revalidation of more than 25 items runs as a job (#396): the start
 * answer has a job_id and no counts. */
function isRevalidateJobStart(response: ImportReviewRevalidateResponse): response is ImportReviewRevalidateJobStart {
  return typeof (response as ImportReviewRevalidateJobStart).job_id === 'string'
    && typeof (response as ImportReviewRevalidateResult).reviewed_count !== 'number';
}

export const REVALIDATE_JOB_STORAGE_KEY = 'importReview_revalidateJobId';
const REVALIDATE_JOB_POLL_MS = 2500;

/** Counts from a finished revalidation job, or null when the job result has
 * none (a persisted result over 1 MB keeps only its scalar summary). */
export function revalidateJobCounts(result: Record<string, unknown> | undefined | null): ImportReviewRevalidateResult | null {
  if (!result) return null;
  const summary = (result.summary as { scalars?: Record<string, unknown> } | undefined)?.scalars;
  const source = typeof result.reviewed_count === 'number' ? result : summary;
  if (!source || typeof source.reviewed_count !== 'number') return null;
  const num = (value: unknown) => (typeof value === 'number' ? value : 0);
  return {
    ok: source.ok !== false,
    reviewed_count: num(source.reviewed_count),
    updated_count: num(source.updated_count),
    queued_count: num(source.queued_count),
    failed_count: num(source.failed_count),
    items: Array.isArray(result.items) ? (result.items as ImportReviewRevalidateResult['items']) : [],
  };
}

export function revalidateSummaryText(result: ImportReviewRevalidateResult): string {
  return `Revalidated ${result.reviewed_count}; queued ${result.queued_count}; updated ${result.updated_count}; failed ${result.failed_count}.`;
}

function isEditableTarget(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  const tag = element?.tagName?.toLowerCase() ?? '';
  return tag === 'input' || tag === 'textarea' || tag === 'select' || Boolean(element?.isContentEditable);
}

function hasModifierKey(e: { altKey: boolean; ctrlKey: boolean; metaKey: boolean; shiftKey: boolean }): boolean {
  return e.altKey || e.ctrlKey || e.metaKey || e.shiftKey;
}

// Character shortcuts ([, ], i) compare e.key, so Shift and AltGr are allowed:
// many layouts need them to type [ or ] (AltGr is reported as Ctrl+Alt on Windows).
// Only real Ctrl/Meta/Alt chords are ignored.
function isCommandChord(e: KeyboardEvent): boolean {
  const altGraph = e.getModifierState?.('AltGraph') || (e.ctrlKey && e.altKey);
  if (altGraph) return e.metaKey;
  return e.ctrlKey || e.metaKey || e.altKey;
}

function reviewQueueSnapshot(items: ReviewItem[], counts: ReviewCounts): string {
  return JSON.stringify({
    counts,
    ids: items.map((item) => [item.id, reviewItemStateKey(item)]),
  });
}

function hasUnsavedManualId(validations: Record<string, ManualValidationState>): boolean {
  return Object.values(validations).some((state) => state.status === 'idle' && Boolean(state.message));
}

function reviewInteractionIsExpanded(): boolean {
  return Boolean(document.querySelector('[role="dialog"], [aria-modal="true"], [aria-expanded="true"]'));
}

function isMusicLibraryPath(path?: string): boolean {
  return /^\/(?:music|data\/media\/music)\//.test(path?.replace(/\\/g, '/') ?? '');
}

function countFor(counts: ReviewCounts, filter: ReviewItemType): number {
  return counts[filter] ?? 0;
}

function originCountFor(counts: ReviewOriginCounts, filter: SourceFilter): number {
  return counts[filter] ?? 0;
}

function itemOriginType(item: ReviewItem): SourceFilter {
  return item.origin_type ?? 'unknown';
}

function originLabel(filter: SourceFilter): string {
  return originFilters.find((entry) => entry.id === filter)?.label ?? 'Unknown source';
}

function itemOriginLabel(item: ReviewItem): string {
  if (item.origin_label) return item.origin_label;
  const origin = itemOriginType(item);
  if (origin === 'playlist' && item.source_playlist_name) return `Playlist: ${item.source_playlist_name}`;
  return originLabel(origin);
}

function itemMatchesSourceFilter(item: ReviewItem, sourceFilter: SourceFilter): boolean {
  return sourceFilter === 'all' || itemOriginType(item) === sourceFilter;
}

function suggestionWithOrigin(item: ReviewItem, suggestion?: AiSuggestion): AiSuggestion {
  return {
    ...(suggestion ?? {}),
    origin_type: itemOriginType(item),
    origin_label: itemOriginLabel(item),
    origin_id: item.origin_id,
    source_playlist_id: item.source_playlist_id,
    source_playlist_name: item.source_playlist_name,
    source_batch_id: item.source_batch_id,
    source_folder: item.source_folder || item.path,
    created_by_workflow: item.created_by_workflow,
  };
}

function itemTitle(item: ReviewItem): string {
  return item.title || item.album || item.folder_name || '(unknown)';
}

export function reviewItemStateKey(item: ReviewItem): string {
  const preflight = item.evidence?.preflight;
  // The recovery stage is recomputed live on the server (_refresh_recovery_stage),
  // so include it here: otherwise a Download-Missing stage transition
  // (searching -> downloading -> ...) is invisible to the queue poll and the
  // "updates available" banner never fires for a recovery in progress.
  const stage = getRecoveryStage(item);
  return [
    item.id,
    item.path || '',
    item.status || '',
    item.mb_albumid || '',
    item.mb_releasegroupid || '',
    item.reason || '',
    item.sort_ts ?? '',
    preflight ? [preflight.ok, preflight.matches, preflight.expected, preflight.release_group, preflight.error].join(':') : '',
    stage ? `${stage.stage}:${stage.stage_index}` : '',
  ].join('::');
}


function audioMismatchPreflightDetail(preflight?: ReviewEvidence['preflight']): string {
  if (!preflight?.acoustid_mismatch) return '';
  const selected = Number(preflight.acoustid_target_hits ?? 0);
  const top = Number(preflight.acoustid_top_hits ?? 0);
  const topRelease = preflight.acoustid_top_release ? ` Top release: ${preflight.acoustid_top_release}.` : '';
  return `AcoustID fingerprint mismatch: selected release ${selected} hit(s), strongest alternate ${top} hit(s).${topRelease}`;
}


function audioMismatchDetail(item?: Pick<ReviewItem, 'evidence'>): string {
  return audioMismatchPreflightDetail(item?.evidence?.preflight);
}


function partialFullAlbumMismatch(item: ReviewItem): boolean {
  const preflight = item.evidence?.preflight;
  if (!preflight || preflight.ok) return false;
  const audioCount = Number(preflight.audio_count ?? 0);
  const expected = Number(preflight.expected ?? 0);
  const sourceRatio = Number(preflight.source_match_ratio ?? 0);
  const matchRatio = Number(preflight.match_ratio ?? 0);
  return audioCount > 0 && audioCount <= 2 && expected >= 8 && sourceRatio >= 0.8 && matchRatio < 0.25;
}

function wrongSourceEvidenceNote(item?: ReviewItem): string {
  if (!item) return '';
  const mismatch = audioMismatchDetail(item);
  if (mismatch) return mismatch;
  if (partialFullAlbumMismatch(item)) {
    const preflight = item.evidence?.preflight;
    return `Folder has ${preflight?.audio_count ?? 0} audio file(s), but the selected release has ${preflight?.expected ?? 0} tracks.`;
  }
  return '';
}

export function deleteFolderResultMessage(result: DeleteReviewFolderResponse): string {
  const deleted = Array.isArray(result.deleted) ? result.deleted.length : 0;
  const quarantined = Array.isArray(result.quarantined) ? result.quarantined.length : 0;
  const total = typeof result.files_removed === 'number' && Number.isFinite(result.files_removed)
    ? result.files_removed
    : deleted + quarantined;
  if (total <= 0) return 'Delete Folder finished. No files needed to be deleted or quarantined.';
  const parts = [
    deleted ? `${deleted} deleted` : '',
    quarantined ? `${quarantined} moved to quarantine` : '',
  ].filter(Boolean);
  return `Delete Folder finished: ${total} file${total === 1 ? '' : 's'}${parts.length ? ` (${parts.join(', ')})` : ''}.`;
}

function deleteFolderActionLabel(item?: ReviewItem): string {
  return wrongSourceEvidenceNote(item) ? 'Delete Wrong Audio' : 'Delete Folder';
}

// The actionable next steps for a pending_ai folder with no valid release-group
// ID. Kept as its own constant so the refused-folder decision banner can surface
// just the guidance (without repeating the "no valid ID" diagnostic lead) while
// the standalone match note keeps its full wording. #813 follow-up.
export const UNRESOLVED_ID_GUIDANCE =
  'Use Find Match, enter a MusicBrainz ID, or delete the source folder if the files are wrong.';
// Same guidance without the "enter a MusicBrainz ID" clause, for the decision
// banner's non-verified variant whose sentence already says "enter a MusicBrainz
// ID" — so it reads once, not twice.
export const UNRESOLVED_ID_GUIDANCE_SHORT =
  'Use Find Match, or delete the source folder if the files are wrong.';
const UNRESOLVED_ID_NOTE = `No valid MusicBrainz release-group ID is selected yet. ${UNRESOLVED_ID_GUIDANCE}`;

function matchReviewNote(item: ReviewItem): string {
  const preflight = item.evidence?.preflight;
  if (hasAudioMismatchEvidence(item)) {
    return `${audioMismatchDetail(item)} Do not import this selection; choose a matching release or delete the wrong source folder.`;
  }
  if (partialFullAlbumMismatch(item)) {
    return `This folder has ${preflight?.audio_count ?? 0} audio file(s), but the selected release has ${preflight?.expected ?? 0} tracks. Treat it as a partial or wrong-source folder until a matching release is selected.`;
  }
  if (preflight && preflight.ok === false) {
    return `The selected release failed tracklist preflight (${preflight.matches ?? 0}/${preflight.expected ?? 0}). Pick a release that matches this folder before importing.`;
  }
  if (item.type === 'pending_ai' && !item.mb_valid) {
    return UNRESOLVED_ID_NOTE;
  }
  return '';
}

function scoreValue(candidate: ReviewCandidate): number | string | undefined {
  return candidate.match_total ?? candidate.score ?? candidate.acoustid_release_hits;
}

function formatScore(value: number | string | undefined): string {
  if (typeof value === 'number') {
    return value <= 1 ? value.toFixed(2) : String(Math.round(value));
  }
  return value ? String(value) : '-';
}

function formatPercent(value: number | string | undefined): string {
  const score = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(score)) return '-';
  return `${Math.round(score * 100)}%`;
}

function normalizedScoreValue(value: number | string | undefined): number | null {
  const score = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(score) || score < 0) return null;
  if (score <= 1) return score;
  if (score <= 100) return score / 100;
  return null;
}

function scoreClass(value: number | string | undefined): string {
  const score = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(score)) return 'text-muted';
  if (score >= 80) return 'text-emerald-300';
  if (score >= 60) return 'text-amber-300';
  if (score >= 0.8) return 'text-emerald-300';
  if (score >= 0.6) return 'text-amber-300';
  return 'text-muted';
}

function confidenceClass(confidence?: string): string {
  if (confidence === 'high') return 'text-emerald-300';
  if (confidence === 'medium') return 'text-amber-300';
  if (confidence === 'low') return 'text-rose-300';
  return 'text-muted';
}

function confidenceLevelForScore(score: number | null): MatchConfidenceLevel {
  if (score === null) return 'low';
  if (score >= 0.90) return 'high';
  if (score >= AUTO_IMPORT_CONFIDENCE_THRESHOLD) return 'medium';
  return 'low';
}

/** High / auto-import-eligible confidence needs fingerprint (AcoustID) proof
 * for THIS candidate. A MusicBrainz search score or title similarity alone
 * (e.g. MB score 100 with fingerprint status no_result) reads "unverified",
 * never "High confidence (100%)". Display only: no import gate reads this. */
function capUnverifiedConfidence(level: MatchConfidenceLevel, fingerprintConfirmed: boolean): MatchConfidenceLevel {
  return !fingerprintConfirmed && (level === 'high' || level === 'medium') ? 'unverified' : level;
}

function hasFingerprintRow(rows: TrackRow[]): boolean {
  return rows.some((row) => row.status === 'acoustid_verified');
}

function confidenceLevelFromAi(confidence?: string): MatchConfidenceLevel {
  if (confidence === 'high') return 'high';
  if (confidence === 'medium') return 'medium';
  return 'low';
}

function confidenceLabel(level: MatchConfidenceLevel): string {
  if (level === 'high') return 'High confidence';
  // A confidence band, not a verdict: eligibility comes only from auto_fix_eligible (D04).
  if (level === 'medium') return 'Medium confidence';
  if (level === 'unverified') return 'Unverified: no fingerprint match';
  if (level === 'blocked') return 'Blocked';
  if (level === 'not_importable') return 'Not importable';
  return 'Low confidence';
}

function confidenceClassForLevel(level: MatchConfidenceLevel): string {
  if (level === 'high') return 'text-emerald-300';
  if (level === 'medium' || level === 'unverified') return 'text-amber-300';
  if (level === 'blocked' || level === 'not_importable') return 'text-rose-300';
  return 'text-muted';
}

function confidenceChipColor(level: MatchConfidenceLevel): 'success' | 'warning' | 'error' | 'default' {
  if (level === 'high') return 'success';
  if (level === 'medium' || level === 'unverified') return 'warning';
  if (level === 'blocked' || level === 'not_importable') return 'error';
  return 'default';
}

function selectedMatchAutomationReason(
  confidenceLevel: MatchConfidenceLevel,
  confidenceScore: number | null,
  isImportable: boolean,
  preflightStatus: SelectedMatch['preflight_status'],
  isReleaseGroupUsable: boolean,
  hasRepresentativeRelease: boolean,
  importableTrackCount: number,
  missingTrackCount: number,
  unmatchedExtraCount: number,
  preflightReason: string,
  isPartialImport: boolean,
  matchCount: number | null,
  totalTracks: number | null,
  identityProven: boolean,
  autoReady: boolean,
): string {
  if (!isReleaseGroupUsable) {
    return 'Auto-import blocked because this candidate does not include a valid MusicBrainz Release Group ID.';
  }
  if (!hasRepresentativeRelease) {
    return 'Auto-import blocked because this candidate does not include a representative release for tracklist comparison.';
  }
  if (!importableTrackCount) {
    return 'Auto-import blocked until at least one local track is verified for this Release Group.';
  }
  if (preflightStatus === 'failed') {
    return preflightReason || 'Auto-import blocked because this candidate failed tracklist preflight.';
  }
  if (preflightStatus === 'not_run' || preflightStatus === 'stale') {
    return 'Auto-import blocked until preflight is refreshed for this selected candidate.';
  }
  if (!isImportable) {
    return preflightReason || 'Auto-import blocked because this selected match is not importable.';
  }
  if (confidenceScore === null || confidenceScore < AUTO_IMPORT_CONFIDENCE_THRESHOLD || confidenceLevel === 'low') {
    return 'Review required because this match is below the 60% auto-import threshold.';
  }
  if (isPartialImport && matchCount !== null && totalTracks !== null) {
    const importCount = importableTrackCount || matchCount;
    const pieces = [`Partial import ready: ${importCount} verified track${importCount === 1 ? '' : 's'} will import.`];
    if (unmatchedExtraCount > 0) {
      pieces.push(`${unmatchedExtraCount} unmatched file${unmatchedExtraCount === 1 ? '' : 's'} will stay in review.`);
    }
    if (missingTrackCount > 0) {
      pieces.push(`${missingTrackCount} album track${missingTrackCount === 1 ? '' : 's'} can be acquired later.`);
    }
    return pieces.join(' ');
  }
  const missingSuffix = missingTrackCount > 0
    ? ` ${missingTrackCount} album track${missingTrackCount === 1 ? '' : 's'} can be acquired later.`
    : '';
  if (!identityProven) {
    return `Review required because the artist identity is unresolved.${missingSuffix}`;
  }
  if (!autoReady) {
    return `Review required: the backend has not cleared this match for automatic import.${missingSuffix}`;
  }
  if (confidenceLevel === 'unverified') {
    // Gate unchanged; only the wording: a text/MB-score-only match never reads "100% confidence".
    return `Auto-import eligible — tracklist match only, no fingerprint confirmation.${missingSuffix}`;
  }
  return `Auto-import eligible — ${formatPercent(confidenceScore)} confidence.${missingSuffix}`;
}
function candidateName(candidate: ReviewCandidate): string {
  const base = [candidate.album || '(unknown album)', candidate.artist || '(unknown artist)'].join(' - ');
  const date = candidate.date || candidate.year;
  return date ? `${base} (${date})` : base;
}

/**
 * A small square recognition thumbnail for an edition candidate, showing release-level
 * Cover Art Archive art fetched-and-stored by the server. Purely visual: it never touches
 * identity, matching, or any action. Falls back to the ivory jacket on no id / miss / error so
 * the layout never shifts and no broken-image icon shows; while the art is being asked for, the
 * sleeve stays plain (no placeholder flash before real art).
 */
export function EditionArtThumb({
  mbid,
  album,
  artist,
  size = 36,
}: {
  mbid?: string;
  album?: string;
  artist?: string;
  size?: number;
}) {
  const [artUrl, setArtUrl] = useState('');
  const [artFailed, setArtFailed] = useState(false);
  const [pending, setPending] = useState(() => isMusicBrainzUuid(mbid));
  useEffect(() => {
    let cancelled = false;
    setArtUrl('');
    setArtFailed(false);
    setPending(isMusicBrainzUuid(mbid));
    if (!isMusicBrainzUuid(mbid)) return undefined;
    getReleaseArt(mbid as string, artist, album, 'release')
      .then((res) => {
        if (!cancelled) setArtUrl(res.ok && res.url ? res.url : '');
      })
      .catch(() => {
        if (!cancelled) setArtFailed(true);
      })
      .finally(() => {
        if (!cancelled) setPending(false);
      });
    return () => {
      cancelled = true;
    };
  }, [mbid, album, artist]);
  const showArt = Boolean(artUrl) && !artFailed;
  return (
    <span className="ops-sleeve shrink-0" style={{ width: size, height: size }} aria-hidden={showArt ? undefined : true}>
      {showArt ? (
        <img
          alt={`${album || 'release'} cover art`}
          className="ops-sleeve-img"
          decoding="async"
          height={size}
          loading="lazy"
          src={artUrl}
          width={size}
          onError={() => setArtFailed(true)}
        />
      ) : pending ? null : (
        <AlbumPlaceholder />
      )}
    </span>
  );
}

function candidateFormat(candidate: ReviewCandidate): string {
  if (candidate.format_summary) return candidate.format_summary;
  if (candidate.mediums?.length) {
    return candidate.mediums
      .map((medium) => `${medium.format || 'Medium'} (${medium.tracks || 0})`)
      .join(' + ');
  }
  return candidate.formats?.length ? candidate.formats.join(' + ') : '';
}

function candidateLabelCatalog(candidate: ReviewCandidate): string {
  if (candidate.label_entries?.length) {
    return candidate.label_entries
      .map((entry) => [entry.label, entry.catalog_number].filter(Boolean).join(' / '))
      .filter(Boolean)
      .join('; ');
  }
  const label = candidate.label || candidate.labels?.[0] || '';
  const catalog = candidate.catalog_numbers?.join(', ') || '';
  return [label, catalog].filter(Boolean).join(' / ');
}

function candidateMeta(candidate: ReviewCandidate): string[] {
  const parts = [
    candidate.country ? `Country ${candidate.country}` : '',
    candidate.date || candidate.year ? `Date ${candidate.date || candidate.year}` : '',
    candidate.tracks ? `${candidate.tracks} tracks` : '',
    candidateFormat(candidate),
    candidateLabelCatalog(candidate),
    candidate.barcode ? `Barcode ${candidate.barcode}` : '',
    candidate.cover_art === true
      ? `Cover art ${candidate.cover_art_count || 1}`
      : candidate.cover_art === false
        ? 'No cover art'
        : 'Cover art unknown',
  ];
  return parts.filter(Boolean);
}


// A malformed id must never yield a dead outbound link: validate the UUID
// (reusing MbidLink's isValidMbid) before building any musicbrainz.org URL.
function musicBrainzUrl(mbAlbumId?: string): string {
  return isValidMbid(mbAlbumId) ? `https://musicbrainz.org/release/${mbAlbumId.trim().toLowerCase()}` : '';
}

function musicBrainzReleaseGroupUrl(mbReleaseGroupId?: string): string {
  return isValidMbid(mbReleaseGroupId) ? `https://musicbrainz.org/release-group/${mbReleaseGroupId.trim().toLowerCase()}` : '';
}

function musicBrainzRecordingUrl(mbTrackId?: string): string {
  return isValidMbid(mbTrackId) ? `https://musicbrainz.org/recording/${mbTrackId.trim().toLowerCase()}` : '';
}

function pathFilename(path?: string): string {
  return (path || '').split(/[\\/]/).filter(Boolean).pop() || '';
}

function valueLabel(value: unknown): string {
  if (value === null || value === undefined || value === '') return '-';
  return String(value);
}

function evidenceYear(value: unknown): string {
  const text = valueLabel(value);
  const match = text.match(/^((?:19|20)\d{2})/);
  return match ? match[1] : text === '-' ? '' : text;
}

function missingIdType(item: ReviewItem): string {
  if (item.missing_id_type) return item.missing_id_type;
  if (item.target_kind === 'item') return 'Recording ID';
  if (!item.mb_releasegroupid) return 'Release Group ID';
  if (!item.mb_albumid) return 'Release ID';
  return 'MusicBrainz ID';
}

function recordingCandidateKey(candidate: ReviewRecordingCandidate, fallback: number): string {
  const mbTrackId = candidate.mb_trackid?.trim().toLowerCase();
  if (mbTrackId) return `recording:${mbTrackId}`;
  return [
    'evidence',
    String(candidate.candidate_index ?? fallback),
    candidate.recording_title || candidate.title || '',
    candidate.recording_artist || candidate.artist || '',
  ].join(':').toLowerCase();
}

function asRecordingCandidate(raw: unknown): ReviewRecordingCandidate | null {
  if (!raw || typeof raw !== 'object') return null;
  const candidate = raw as ReviewRecordingCandidate;
  const hasRecordingShape = Boolean(
    candidate.mb_trackid
      || candidate.recording_title
      || candidate.recording_artist
      || candidate.selected_release
      || candidate.linked_releases?.length
      || candidate.decision
      || candidate.safety_result,
  );
  return hasRecordingShape ? candidate : null;
}

function compactRecordingCandidates(rawCandidates: unknown[]): ReviewRecordingCandidate[] {
  const seen = new Set<string>();
  const candidates: ReviewRecordingCandidate[] = [];
  rawCandidates.forEach((raw, index) => {
    const candidate = asRecordingCandidate(raw);
    if (!candidate) return;
    const key = recordingCandidateKey(candidate, index);
    if (!key || seen.has(key)) return;
    seen.add(key);
    candidates.push(candidate);
  });
  return candidates;
}

function firstUsableRecordingCandidateList(...sources: Array<unknown[] | undefined>): unknown[] {
  for (const source of sources) {
    if (source && compactRecordingCandidates(source).length > 0) return source;
  }
  return [];
}

function confirmedCandidateEvidence(
  suggestion: AiSuggestion | undefined,
  explicitCandidates: ReviewRecordingCandidate[],
): ReviewRecordingCandidate | null {
  const candidate = asRecordingCandidate(suggestion?.candidate_evidence);
  if (!candidate || !isMusicBrainzUuid(candidate.mb_trackid)) return null;
  if (suggestion?.mb_trackid && sameMbid(candidate.mb_trackid, suggestion.mb_trackid)) return candidate;
  if (explicitCandidates.some((explicit) => sameMbid(explicit.mb_trackid, candidate.mb_trackid))) return candidate;
  return null;
}

function responseRecordingCandidateInputs(response?: AiSuggestResponse): unknown[] {
  if (!response) return [];
  const suggestion = response.suggestions ?? response.suggestion;
  const candidateList = firstUsableRecordingCandidateList(
    suggestion?.recording_candidates,
    response.recording_candidates,
    response.evidence?.recording_candidates,
    suggestion?.review_evidence?.recording_candidates,
  );
  if (candidateList.length) return candidateList;

  const explicitRaw: unknown[] = [
    suggestion?.selected_recording_candidate,
    response.evidence?.selected_recording_candidate,
    response.selected_candidate,
  ];
  const explicitCandidates = compactRecordingCandidates(explicitRaw);
  const candidateEvidence = confirmedCandidateEvidence(suggestion, explicitCandidates);
  return candidateEvidence ? [...explicitRaw, candidateEvidence] : explicitRaw;
}

function itemEvidenceRecordingCandidateInputs(item?: ReviewItem): unknown[] {
  const evidence = item?.evidence;
  if (!evidence) return [];
  const candidateList = firstUsableRecordingCandidateList(evidence.recording_candidates);
  return candidateList.length ? candidateList : [evidence.selected_recording_candidate];
}

// Temporary compatibility adapter: prefer the newest AI-suggest response and
// fall back to persisted item evidence only until the shared matching-result
// contract gives the frontend one canonical recording-candidate shape.
function recordingCandidatesFrom(response?: AiSuggestResponse, item?: ReviewItem): ReviewRecordingCandidate[] {
  const responseCandidates = compactRecordingCandidates(responseRecordingCandidateInputs(response));
  if (responseCandidates.length) return responseCandidates;
  return compactRecordingCandidates(itemEvidenceRecordingCandidateInputs(item));
}

function backendSelectedRecordingCandidate(response: AiSuggestResponse | undefined, item: ReviewItem): ReviewRecordingCandidate | undefined {
  const responseCandidates = compactRecordingCandidates(responseRecordingCandidateInputs(response));
  const useCurrentResponse = responseCandidates.length > 0;
  const suggestion = useCurrentResponse ? response?.suggestions ?? response?.suggestion : undefined;
  const explicitRaw: unknown[] = useCurrentResponse
    ? [suggestion?.selected_recording_candidate, response?.evidence?.selected_recording_candidate, response?.selected_candidate]
    : [item.evidence?.selected_recording_candidate];
  const explicitCandidates = compactRecordingCandidates(explicitRaw);
  const candidateEvidence = useCurrentResponse ? confirmedCandidateEvidence(suggestion, explicitCandidates) : null;
  const selectedByExplicitField = [...explicitCandidates, ...(candidateEvidence ? [candidateEvidence] : [])]
    .find((candidate) => isMusicBrainzUuid(candidate.mb_trackid));
  if (selectedByExplicitField) return selectedByExplicitField;
  if (useCurrentResponse && isMusicBrainzUuid(suggestion?.mb_trackid)) {
    return responseCandidates.find((candidate) => sameMbid(candidate.mb_trackid, suggestion?.mb_trackid));
  }
  return undefined;
}

function recordingCandidateMatchingEnteredId(candidates: ReviewRecordingCandidate[], mbid: string): ReviewRecordingCandidate | undefined {
  if (!isMusicBrainzUuid(mbid)) return undefined;
  return candidates.find((candidate) => sameMbid(candidate.mb_trackid, mbid));
}

function localEvidenceForItem(item: ReviewItem, response?: AiSuggestResponse): RecordingLocalEvidence {
  const suggestion = response?.suggestions ?? response?.suggestion;
  const evidence = response?.evidence ?? suggestion?.review_evidence ?? item.evidence;
  const current = evidence?.current ?? {};
  const sourcePath = current.source_path || item.path || '';
  return {
    filename: current.filename || pathFilename(sourcePath),
    source_path: sourcePath,
    title: current.title || item.title || '',
    artist: current.artist || item.artist || '',
    album: current.album || item.album || '',
    albumartist: current.albumartist || item.albumartist || '',
    year: current.year ?? item.year ?? '',
    track: current.track ?? item.track ?? '',
    disc: current.disc ?? item.disc ?? '',
    duration: current.duration || item.duration || '',
    duration_seconds: current.duration_seconds ?? item.duration_seconds,
    mb_trackid: current.mb_trackid || item.mb_trackid || '',
    mb_albumid: current.mb_albumid || item.mb_albumid || '',
    mb_releasegroupid: current.mb_releasegroupid || item.mb_releasegroupid || '',
    fingerprint_status: fingerprintNotCheckedLabel(
      current.fingerprint_status || evidence?.fingerprint?.status || evidence?.fingerprint?.acoustid_status,
      evidence?.fingerprint?.unavailable_reason,
    ) || current.fingerprint_status || evidence?.fingerprint?.status || evidence?.fingerprint?.acoustid_status || 'not checked',
  };
}

/** Why a Find Match result is "not checked" rather than "no match" (#252
 * NF-4): a provider outage or missing key. '' when every source answered. */
function notCheckedReason(response: { musicbrainz_unavailable?: boolean; acoustid_status?: string | null }): string {
  const parts: string[] = [];
  if (response.musicbrainz_unavailable) parts.push('MusicBrainz was unavailable.');
  const acoustid = acoustidNotCheckedText(response.acoustid_status);
  if (acoustid) parts.push(acoustid);
  return parts.join(' ');
}

const FIND_MATCH_NOT_APPLIED: ActionState = {
  status: 'warning',
  message: 'Find Match finished while another action on this item was running, so its result was not applied. Run Find Match again once that action is done.',
};

function notCheckedMessage(notChecked: string): string {
  return `Not checked: ${notChecked} This is not a "no match"; run Find Match again once the service is back.`;
}

type RecordingCandidateMetric = {
  label: string;
  value: string;
  toneClass: string;
};

function numericMetricValue(value: unknown): number | null {
  const score = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(score) ? score : null;
}

function normalizedMetricValue(value: unknown): { value: string; toneClass: string } {
  const score = numericMetricValue(value);
  if (score !== null && score >= 0 && score <= 1) {
    return { value: formatPercent(score), toneClass: scoreClass(score) };
  }
  return { value: valueLabel(value), toneClass: 'text-muted' };
}

function rawMetricValue(value: unknown): { value: string; toneClass: string } {
  return { value: valueLabel(value), toneClass: 'text-muted' };
}

function recordingCandidateMetric(candidate: ReviewRecordingCandidate): RecordingCandidateMetric {
  if (candidate.confidence_score !== null && candidate.confidence_score !== undefined) {
    return { label: 'Match confidence', ...normalizedMetricValue(candidate.confidence_score) };
  }
  if (candidate.match_total !== null && candidate.match_total !== undefined) {
    const score = numericMetricValue(candidate.match_total);
    if (score !== null && score >= 0 && score <= 1) {
      return { label: 'Match confidence', ...normalizedMetricValue(candidate.match_total) };
    }
    return { label: 'Candidate score', ...rawMetricValue(candidate.match_total) };
  }
  if (candidate.acoustid_score !== null && candidate.acoustid_score !== undefined) {
    return { label: 'AcoustID score', ...normalizedMetricValue(candidate.acoustid_score) };
  }
  if (candidate.score !== null && candidate.score !== undefined) {
    return { label: 'Candidate score', ...rawMetricValue(candidate.score) };
  }
  return { label: 'Confidence', ...rawMetricValue(candidate.confidence) };
}

function recordingCandidateRowLabel({
  isBackendSelected,
  matchesEnteredId,
  isFirstBackendCandidate,
}: {
  isBackendSelected: boolean;
  matchesEnteredId: boolean;
  isFirstBackendCandidate: boolean;
}): string {
  if (isBackendSelected) return 'Backend selected candidate';
  if (matchesEnteredId) return 'Candidate matching entered ID';
  if (isFirstBackendCandidate) return 'First backend candidate';
  return 'Backend alternate candidate';
}
function humanizeCode(value?: string | null): string {
  return (value || '').replace(/_/g, ' ');
}

function DetailRow({
  label,
  value,
  href,
  mono = false,
}: {
  label: string;
  value?: unknown;
  href?: string;
  mono?: boolean;
}) {
  const text = valueLabel(value);
  return (
    <div className="min-w-0">
      <div className="text-xs font-semibold text-muted">{label}</div>
      {href && text !== '-' ? (
        <a className={`${mono ? 'font-mono' : ''} break-all text-xs text-sky-300 underline decoration-sky-300`} href={href} target="_blank" rel="noreferrer">
          {text}
        </a>
      ) : (
        <div className={`${mono ? 'font-mono' : ''} break-words text-xs text-graphite-100`}>{text}</div>
      )}
    </div>
  );
}

function MatchSummaryRow({ label, field }: { label: string; field?: { status?: string; score?: number; local?: string; suggested?: string; delta_seconds?: number | null } }) {
  if (!field) return null;
  const status = field.status || 'unknown';
  const score = typeof field.score === 'number' ? ` ${formatPercent(field.score)}` : '';
  const delta = typeof field.delta_seconds === 'number' ? ` (${field.delta_seconds}s delta)` : '';
  const detail = field.local || field.suggested
    ? `${valueLabel(field.local)} vs ${valueLabel(field.suggested)}`
    : delta;
  const tone = status === 'yes'
    ? 'text-emerald-300'
    : status === 'conflict' || status === 'no'
      ? 'text-rose-300'
      : status === 'fuzzy' || status === 'tolerance'
        ? 'text-amber-300'
        : 'text-muted';
  return (
    <div className="flex items-start justify-between gap-3 border-b border-graphite-800 py-1.5 last:border-b-0">
      <div className="min-w-0">
        <div className="text-xs font-medium text-graphite-200">{label}</div>
        {detail ? <div className="truncate text-xs text-muted">{detail}</div> : null}
      </div>
      <div className={`shrink-0 text-xs font-semibold ${tone}`}>{status}{score}</div>
    </div>
  );
}

function RecordingCandidateRow({
  candidate,
  isBackendSelected,
  matchesEnteredId,
  isFirstBackendCandidate,
  onUseCandidate,
}: {
  candidate: ReviewRecordingCandidate;
  isBackendSelected: boolean;
  matchesEnteredId: boolean;
  isFirstBackendCandidate: boolean;
  onUseCandidate: (mbid: string) => void;
}) {
  const metric = recordingCandidateMetric(candidate);
  const recordingUrl = candidate.musicbrainz_url || candidate.mb_url || musicBrainzRecordingUrl(candidate.mb_trackid);
  const releaseUrl = musicBrainzUrl(candidate.mb_albumid || candidate.selected_release?.mb_albumid);
  const rgUrl = candidate.mb_releasegroupurl || musicBrainzReleaseGroupUrl(candidate.mb_releasegroupid || candidate.selected_release?.mb_releasegroupid);
  const releaseLabel = [
    candidate.release_title || candidate.album || candidate.selected_release?.album,
    candidate.release_year || candidate.year || candidate.selected_release?.year,
    candidate.country || candidate.selected_release?.country,
    candidate.medium_format || candidate.media_format || candidate.selected_release?.medium_format || candidate.selected_release?.media_format,
  ].filter(Boolean).join(' / ');
  const label = recordingCandidateRowLabel({ isBackendSelected, matchesEnteredId, isFirstBackendCandidate });
  const canUseRecordingId = isMusicBrainzUuid(candidate.mb_trackid);
  return (
    <div className={`rounded border px-2 py-2 text-xs ${matchesEnteredId ? 'border-sky-500/40 bg-sky-950/40' : 'border-graphite-700 bg-graphite-900'}`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold text-graphite-50">{label}</span>
        {matchesEnteredId ? <Chip size="small" color="info" label="Entered ID" /> : null}
        <span className={metric.toneClass}>{metric.label}: {metric.value}</span>
        {candidate.match_method || candidate.source ? <span className="text-muted">{candidate.match_method || candidate.source}</span> : null}
        {candidate.safety_result ? <span className="font-medium text-graphite-200">{candidate.safety_result}</span> : null}
      </div>
      <div className="mt-1 min-w-0 font-medium text-graphite-100">
        {candidate.recording_artist || candidate.artist || '(unknown artist)'} - {candidate.recording_title || candidate.title || '(unknown title)'}
      </div>
      <div className="mt-0.5 min-w-0 text-muted">{releaseLabel || 'No linked release context'}</div>
      {candidate.reason ? <div className="mt-1 text-muted">{candidate.reason}</div> : null}
      {candidate.conflicts?.length ? <div className="mt-1 font-medium text-amber-200">Conflicts: {candidate.conflicts.join(', ')}</div> : null}
      <div className="mt-2 flex flex-wrap gap-2">
        <Button size="small" variant={matchesEnteredId ? 'contained' : 'outlined'} onClick={() => onUseCandidate(candidate.mb_trackid || '')} disabled={!canUseRecordingId}>
          Use Recording ID
        </Button>
        {recordingUrl ? <Button size="small" variant="text" href={recordingUrl} target="_blank" rel="noreferrer">Recording</Button> : null}
        {releaseUrl ? <Button size="small" variant="text" href={releaseUrl} target="_blank" rel="noreferrer">Release</Button> : null}
        {rgUrl ? <Button size="small" variant="text" href={rgUrl} target="_blank" rel="noreferrer">Release Group</Button> : null}
      </div>
    </div>
  );
}

function RecordingIdEvidencePanel({
  item,
  response,
  mbid,
  onUseCandidate,
}: {
  item: ReviewItem;
  response?: AiSuggestResponse;
  mbid: string;
  onUseCandidate: (mbid: string) => void;
}) {
  const local = localEvidenceForItem(item, response);
  const candidates = recordingCandidatesFrom(response, item);
  const backendSelectedCandidate = backendSelectedRecordingCandidate(response, item);
  const candidateMatchingEnteredId = recordingCandidateMatchingEnteredId(candidates, mbid);
  const displayCandidate = backendSelectedCandidate || candidateMatchingEnteredId || candidates[0];
  const displayMetric = displayCandidate ? recordingCandidateMetric(displayCandidate) : null;
  const displayReason = displayCandidate && backendSelectedCandidate && sameMbid(displayCandidate.mb_trackid, backendSelectedCandidate.mb_trackid)
    ? 'Backend selected candidate'
    : displayCandidate && candidateMatchingEnteredId && sameMbid(displayCandidate.mb_trackid, candidateMatchingEnteredId.mb_trackid)
      ? 'Candidate matching entered ID'
      : displayCandidate
        ? 'First backend candidate'
        : '';
  const decision = displayCandidate?.decision;
  const localYear = evidenceYear(local.year);
  const suggestedYear = evidenceYear(displayCandidate?.release_year ?? displayCandidate?.year ?? displayCandidate?.selected_release?.year ?? displayCandidate?.release_date);
  const linkedReleases = displayCandidate?.linked_releases ?? [];

  return (
    <div className="mt-3 rounded border border-cyan-500/30 bg-cyan-950/40 p-3 text-xs text-graphite-200">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold text-graphite-50">Recording ID review</span>
        <Chip size="small" color="info" label={`Missing ID type: ${missingIdType(item)}`} />
        {displayReason ? <Chip size="small" variant="outlined" label={displayReason} /> : null}
        {displayCandidate?.safety_result ? <Chip size="small" variant="outlined" label={displayCandidate.safety_result} /> : null}
        {displayCandidate?.recommended_action ? <Chip size="small" variant="outlined" label={displayCandidate.recommended_action} /> : null}
      </div>

      <div className="mt-3 grid gap-3 lg:grid-cols-2">
        <div className="rounded border border-graphite-700 bg-graphite-950/40 p-3">
          <div className="font-semibold text-graphite-50">Local file evidence</div>
          <div className="mt-2 grid grid-cols-2 gap-2">
            <DetailRow label="Filename" value={local.filename} />
            <DetailRow label="Fingerprint status" value={local.fingerprint_status} />
            <DetailRow label="Current title tag" value={local.title} />
            <DetailRow label="Current artist tag" value={local.artist} />
            <DetailRow label="Current album tag" value={local.album} />
            <DetailRow label="Current album artist tag" value={local.albumartist} />
            <DetailRow label="Current year/date tag" value={local.year} />
            <DetailRow label="Current track number" value={local.track} />
            <DetailRow label="Disc" value={local.disc} />
            <DetailRow label="Duration" value={local.duration || local.duration_seconds} />
          </div>
        </div>

        <div className="rounded border border-graphite-700 bg-graphite-950/40 p-3">
          <div className="font-semibold text-graphite-50">Suggested MusicBrainz / AcoustID match</div>
          {displayCandidate ? (
            <div className="mt-2 grid grid-cols-2 gap-2">
              <DetailRow label="Displayed candidate" value={displayReason} />
              {displayMetric ? <DetailRow label={displayMetric.label} value={displayMetric.value} /> : null}
              {displayCandidate.mb_trackid ? (
                <div><MbidLink entity="recording" id={displayCandidate.mb_trackid} status="suggested" label="Suggested Recording ID" /></div>
              ) : (
                <DetailRow label="Suggested Recording ID" value={displayCandidate.mb_trackid} mono />
              )}
              <DetailRow label="Recording title" value={displayCandidate.recording_title || displayCandidate.title} />
              <DetailRow label="Recording artist credit" value={displayCandidate.recording_artist || displayCandidate.artist} />
              {(displayCandidate.mb_albumid || displayCandidate.selected_release?.mb_albumid) ? (
                <div><MbidLink entity="release" id={displayCandidate.mb_albumid || displayCandidate.selected_release?.mb_albumid} status="suggested" label="Release ID" /></div>
              ) : (
                <DetailRow label="Release ID" value="-" mono />
              )}
              {(displayCandidate.mb_releasegroupid || displayCandidate.selected_release?.mb_releasegroupid) ? (
                <div><MbidLink entity="release-group" id={displayCandidate.mb_releasegroupid || displayCandidate.selected_release?.mb_releasegroupid} status="suggested" label="Release Group ID" /></div>
              ) : (
                <DetailRow label="Release Group ID" value="-" mono />
              )}
              <DetailRow label="Release title" value={displayCandidate.release_title || displayCandidate.album || displayCandidate.selected_release?.album} />
              <DetailRow label="Release year/date" value={displayCandidate.release_year || displayCandidate.year || displayCandidate.release_date || displayCandidate.selected_release?.year || displayCandidate.selected_release?.date} />
              <DetailRow label="Backend status" value={displayCandidate.safety_result || displayCandidate.safety_key} />
              <DetailRow label="Recommended action" value={displayCandidate.recommended_action} />
              <DetailRow label="Identity proof" value={humanizeCode(displayCandidate.decision?.identity_proof)} />
              <DetailRow label="Confidence state" value={humanizeCode(displayCandidate.decision?.confidence_state)} />
              <DetailRow
                label="Attach without review"
                value={displayCandidate.decision?.action_eligibility?.attach_without_review ? 'Allowed by backend' : 'Requires confirmation'}
              />
              <DetailRow label="Eligibility" value={displayCandidate.decision?.eligibility_reason} />
            </div>
          ) : (
            <div className="mt-2 text-graphite-200">Use Find Match or Enter MusicBrainz ID to load backend recording evidence.</div>
          )}
          {displayCandidate?.reason ? <div className="mt-2 text-graphite-200">{displayCandidate.reason}</div> : null}
          {displayCandidate?.decision?.hard_conflicts?.length ? (
            <div className="mt-2 font-medium text-rose-200">Hard conflicts: {displayCandidate.decision.hard_conflicts.map(humanizeCode).join(', ')}</div>
          ) : null}
          {displayCandidate?.conflicts?.length ? <div className="mt-2 font-medium text-amber-200">Backend conflicts: {displayCandidate.conflicts.join(', ')}</div> : null}
          {displayCandidate?.decision?.review_reasons?.length ? (
            <div className="mt-2 text-amber-200">Review reasons: {displayCandidate.decision.review_reasons.map(humanizeCode).join(', ')}</div>
          ) : null}
          {displayCandidate?.decision?.warnings?.length ? (
            <div className="mt-2 text-graphite-200">Warnings: {displayCandidate.decision.warnings.map(humanizeCode).join(', ')}</div>
          ) : null}
          {decision?.year_match?.status === 'conflict' ? (
            <div className="mt-2 rounded border border-amber-500/30 bg-amber-950/40 px-2 py-1.5 text-amber-200">
              <div className="font-semibold">Year conflict</div>
              <div>Local {localYear || 'unknown'} vs Suggested {suggestedYear || 'unknown'}</div>
            </div>
          ) : null}
        </div>
      </div>

      {decision ? (
        <div className="mt-3 rounded border border-graphite-700 bg-graphite-950/40 p-3">
          <div className="font-semibold text-graphite-50">Backend match evidence</div>
          <div className="mt-1 divide-y divide-graphite-100">
            <MatchSummaryRow label="Title" field={decision.title_match} />
            <MatchSummaryRow label="Artist" field={decision.artist_match} />
            <MatchSummaryRow label="Album" field={decision.album_match} />
            <MatchSummaryRow label="Year" field={decision.year_match} />
            <MatchSummaryRow label="Duration" field={decision.duration_match} />
            <MatchSummaryRow label="Release group" field={decision.release_group_match} />
          </div>
        </div>
      ) : null}

      {linkedReleases.length > 1 ? (
        <div className="mt-3 rounded border border-graphite-700 bg-graphite-950/40 p-3">
          <div className="font-semibold text-graphite-50">Same recording appears on {linkedReleases.length} releases</div>
          <div className="mt-1 text-muted">
            {displayCandidate?.matching_local_release_found ? 'Backend marked a local album/year release context.' : 'No backend local album/year preference was reported.'}
          </div>
          <div className="mt-2 grid gap-2 md:grid-cols-2">
            {linkedReleases.slice(0, 4).map((release, index) => {
              return (
                <div key={`${release.mb_albumid || index}`} className="rounded border border-graphite-700 bg-graphite-900 px-2 py-1.5">
                  <div className="truncate font-medium text-graphite-100">{release.album || '(unknown release)'}</div>
                  <div className="truncate text-muted">{[release.artist, release.year || release.date, release.country, release.medium_format || release.media_format].filter(Boolean).join(' / ')}</div>
                  {release.mb_albumid ? <MbidLink entity="release" id={release.mb_albumid} status="suggested" label="Release" /> : null}
                </div>
              );
            })}
          </div>
        </div>
      ) : null}

      {candidates.length ? (
        <div id={`recording-candidates-${item.id}`} className="mt-3 space-y-2">
          <div className="font-semibold text-graphite-50">Backend recording candidates</div>
          {candidates.map((candidateRow, index) => {
            const isBackendSelected = Boolean(backendSelectedCandidate && sameMbid(candidateRow.mb_trackid, backendSelectedCandidate.mb_trackid));
            const matchesEnteredId = Boolean(candidateMatchingEnteredId && sameMbid(candidateRow.mb_trackid, candidateMatchingEnteredId.mb_trackid));
            return (
              <RecordingCandidateRow
                key={recordingCandidateKey(candidateRow, index)}
                candidate={candidateRow}
                isBackendSelected={isBackendSelected}
                matchesEnteredId={matchesEnteredId}
                isFirstBackendCandidate={index === 0}
                onUseCandidate={onUseCandidate}
              />
            );
          })}
        </div>
      ) : null}
    </div>
  );
}
function initialMbid(item: ReviewItem): string {
  if (item.target_kind === 'item') return item.mb_trackid || '';
  return item.mb_releasegroupid || item.mb_albumid || '';
}

// The ACTUAL MB entity of the id being applied, so the confirm dialog links and
// labels it truthfully instead of guessing from target_kind. A per-item target
// carries a recording id; an album target carries the canonical release-GROUP id
// (ADR-0002) — it is only a release (edition) id when it specifically matches the
// known release id and differs from the release-group id (e.g. the mb_albumid
// fallback when no release-group id exists). Never relabel a release-group id as a
// release.
export function applyMbidEntity(item: ReviewItem, mbid: string, sm?: SelectedMatch): MbEntity {
  if (item.target_kind === 'item') return 'recording';
  const id = (mbid || '').trim().toLowerCase();
  const rgid = (sm?.release_group_id || item.mb_releasegroupid || '').trim().toLowerCase();
  // NF-4: a known release (edition) id can come from the selected match OR the
  // item's own mb_albumid — consult BOTH, not just the first truthy one. With a
  // selected match present, `sm.representative_release_id || item.mb_albumid`
  // short-circuits on the former, so an applied id equal to item.mb_albumid
  // (but differing from the match's representative release) was wrongly left at
  // the release-group default. Default stays release-group (ADR-0002-safe):
  // only an id that matches a known release id and differs from the rgid is a
  // release.
  const releaseIds = [sm?.representative_release_id, item.mb_albumid]
    .map((value) => (value || '').trim().toLowerCase())
    .filter(Boolean);
  if (id && id !== rgid && releaseIds.includes(id)) return 'release';
  return 'release-group';
}

/** The ID is one the page already knows the entity of, from the same sources
 * applyMbidEntity labels it by: the selected or validated match and the
 * stored album. Anything else (a Find Match alternative included) is
 * validated first. */
function knownAlbumMbid(item: ReviewItem, mbid: string, sm?: SelectedMatch): boolean {
  return [sm?.release_group_id, sm?.representative_release_id, item.mb_releasegroupid, item.mb_albumid]
    .some((id) => sameMbid(id, mbid));
}

function selectedReleaseGroupId(item: ReviewItem, mbid: string, response?: AiSuggestResponse): string {
  return pairedReleaseGroupId(item, mbid, response) || item.evidence?.preflight?.release_group || '';
}

/** The Release Group a release id is paired with in the item or a Find Match answer. */
function pairedReleaseGroupId(item: ReviewItem, mbid: string, response?: AiSuggestResponse): string {
  const suggestion = response?.suggestion;
  if (sameMbid(item.mb_albumid, mbid) && item.mb_releasegroupid) return item.mb_releasegroupid;
  if (sameMbid(suggestion?.mb_albumid, mbid) && suggestion?.mb_releasegroupid) {
    return suggestion.mb_releasegroupid;
  }
  const candidates = [
    ...(response?.mb_candidates ?? []),
    ...(response?.evidence?.top_candidates ?? []),
    ...(suggestion?.review_evidence?.top_candidates ?? []),
    ...(item.evidence?.top_candidates ?? []),
  ];
  const match = candidates.find((candidate) => sameMbid(candidate.mb_albumid, mbid));
  return match?.mb_releasegroupid || '';
}


/** The exact request a confirmation sends. */
export type SubmissionRequest =
  | { kind: 'attach_recording'; itemId: number; recordingId: string }
  | { kind: 'match_album'; albumId: number; mbId: string }
  | { kind: 'reimport'; payload: ReimportDiskPayload }
  | { kind: 'import'; payload: ImportWithIdPayload };

export type SubmissionId = { entity: MbEntity; id: string; label: string };

/** A confirmation's request plus what its dialog shows. Everything shown is
 * read from `request` (or the snapshot it was built from), so the dialog and
 * the request cannot disagree. */
export type Submission = {
  request: SubmissionRequest;
  keepReviewAfterSuccess: boolean;
  title: string;
  edition: string;
  /** Every MusicBrainz id the request sends, labelled by what it is. */
  ids: SubmissionId[];
  /** Set when only a Release Group is sent and Beets picks the edition. */
  editionNote: string;
  /** The exact file subset sent; empty means the whole folder. */
  files: string[];
  filesNote: string;
  destination: string;
};

const SUBMISSION_LABELS: Record<MbEntity, string> = {
  'release-group': 'Release Group ID (canonical album identity)',
  release: 'Release ID (edition imported)',
  recording: 'Recording ID',
  artist: 'Artist ID',
};
const BEETS_PICKS_EDITION = 'Edition: Beets picks the release from this Release Group.';
// POST /api/albums/<id>/match resolves a Release Group to its first Official release.
const SERVER_PICKS_EDITION = 'Edition: the server picks the first Official release from this Release Group.';
const DESTINATION_BY_TEMPLATE = 'the music library, in the folder your Beets path template gives this album';

function labelled(entity: MbEntity, id: string): SubmissionId {
  return { entity, id, label: SUBMISSION_LABELS[entity] };
}

function matchTitle(sm?: SelectedMatch): { title: string; edition: string } {
  return { title: sm ? [sm.artist, sm.album].filter(Boolean).join(' – ') : '', edition: sm?.year || '' };
}

/** The folder to name in the confirmation: only one Beets itself computed
 * (destination_source "beets") for exactly this Release Group and edition.
 * Anything else, including Web Manager's guess, gets the generic wording. */
function beetsDestination(payload: ImportWithIdPayload, preview?: ImportTargetPreviewResponse): string {
  if (preview?.destination_source !== 'beets' || !preview.album_path) return DESTINATION_BY_TEMPLATE;
  const sameEdition = sameMbid(payload.mb_releasegroupid, preview.release_group_id)
    && sameMbid(payload.mb_albumid, preview.representative_release_id);
  return sameEdition ? preview.album_path : DESTINATION_BY_TEMPLATE;
}

function importSubmission(
  payload: ImportWithIdPayload,
  sm: SelectedMatch | undefined,
  entityOf: (id: string) => MbEntity,
  preview?: ImportTargetPreviewResponse,
): Submission {
  const allFiles = selectedImportSourceFiles(sm);
  const files = payload.selected_source_files ?? [];
  const rg = payload.mb_releasegroupid || '';
  const albumIdIsGroup = sameMbid(payload.mb_albumid, rg) || (!rg && entityOf(payload.mb_albumid) === 'release-group');
  const ids: SubmissionId[] = [];
  if (rg) ids.push(labelled('release-group', rg));
  if (!sameMbid(payload.mb_albumid, rg)) {
    ids.push(labelled(albumIdIsGroup ? 'release-group' : entityOf(payload.mb_albumid), payload.mb_albumid));
  }
  return {
    request: { kind: 'import', payload },
    keepReviewAfterSuccess: Boolean((sm?.is_partial_import && unmatchedExtraTrackCount(sm) > 0) || files.length < allFiles.length),
    ...matchTitle(sm),
    ids,
    editionNote: albumIdIsGroup ? BEETS_PICKS_EDITION : '',
    files,
    filesNote: files.length ? '' : `The whole folder will be imported: ${payload.path}`,
    destination: beetsDestination(payload, preview),
  };
}

/** Builds the Import / Match album / Recording ID request from the dialog's
 * snapshot. runApply sends exactly `request`; the dialog shows only this. */
export function applySubmission(item: ReviewItem, snapshot: ApplySnapshot): Submission {
  // ARCH-030 C8: a carrier-backed recovery item submits the pinned carrier
  // identity (canonical Release Group + edition + destination album), never
  // the editable page-level mbid/selectedMatch.
  const recovery = getRecoveryIdentity(item);
  const carrier = item.evidence?.recovery_carrier && recovery?.mbReleaseGroupId ? recovery : null;
  const { mbid } = snapshot;
  const sm = carrier ? undefined : snapshot.selectedMatch;
  const preview = snapshot.targetPreviewState?.preview;
  const representativeId = carrier
    ? (carrier.releaseId || carrier.mbReleaseGroupId)
    : sm?.representative_release_id && sm.representative_release_id !== sm.release_group_id
      ? sm.representative_release_id
      : mbid;
  const releaseGroupId = carrier
    ? carrier.mbReleaseGroupId
    : sm?.release_group_id || selectedReleaseGroupId(item, mbid, snapshot.suggestion);
  const entityOf = (id: string): MbEntity => (
    sameMbid(id, releaseGroupId) ? 'release-group'
      : carrier && sameMbid(id, carrier.releaseId) ? 'release'
        : applyMbidEntity(item, id, sm)
  );
  // The Release Group a release really belongs to, from a source that pairs
  // the two (carrier, validated match, stored album, suggestion, candidates);
  // never a group that merely sits next to it on the page.
  const pairedGroup = (id: string): string => {
    if (carrier) return sameMbid(id, carrier.releaseId) ? carrier.mbReleaseGroupId : '';
    if (sm && sameMbid(id, sm.representative_release_id)) return sm.release_group_id || '';
    if (sameMbid(id, item.mb_albumid)) return item.mb_releasegroupid || '';
    return pairedReleaseGroupId(item, id, snapshot.suggestion);
  };
  // A release sent on its own: also show the Release Group it belongs to
  // (the canonical identity, ADR-0002), when that pairing is known.
  const withGroup = (entity: MbEntity, id: string): SubmissionId[] => {
    const group = entity === 'release' ? pairedGroup(id) : '';
    return group && !sameMbid(id, group)
      ? [labelled('release-group', group), labelled(entity, id)]
      : [labelled(entity, id)];
  };

  if (item.type === 'library_no_mb' && item.target_kind === 'item' && item.item_id) {
    return {
      request: { kind: 'attach_recording', itemId: item.item_id, recordingId: representativeId },
      keepReviewAfterSuccess: false,
      ...matchTitle(sm),
      ids: [labelled('recording', representativeId)],
      editionNote: '',
      files: [],
      filesNote: `Only this track's Recording ID is written: ${item.path || 'the library track'}`,
      destination: '',
    };
  }
  if (item.type === 'library_no_mb' && item.album_id) {
    // matchAlbumInput sends the stored edition, a release-group URL (Beets
    // picks the edition) or the id as given.
    const mbId = matchAlbumInput(item, representativeId, sm);
    const ids: SubmissionId[] = [];
    let editionNote = '';
    if (!sameMbid(mbId, representativeId)) {
      ids.push(labelled('release-group', representativeId));
      if (isValidMbid(mbId)) ids.push(labelled('release', mbId));
      else editionNote = SERVER_PICKS_EDITION;
    } else {
      ids.push(...withGroup(entityOf(mbId), mbId));
    }
    return {
      request: { kind: 'match_album', albumId: item.album_id, mbId },
      keepReviewAfterSuccess: false,
      ...matchTitle(sm),
      ids,
      editionNote,
      files: [],
      filesNote: `Every track of this library album is matched again: ${item.path || 'the library album'}`,
      destination: DESTINATION_BY_TEMPLATE,
    };
  }
  const existingId = carrier ? (carrier.existingAlbumId || existingAlbumId(item)) : existingAlbumId(item);
  if (existingId) {
    const entity = entityOf(representativeId);
    return {
      request: {
        kind: 'reimport',
        payload: { aldir: item.path || '', mb_albumid: representativeId, existing_album_id: existingId, albumartist: item.artist || '' },
      },
      keepReviewAfterSuccess: false,
      ...matchTitle(sm),
      ids: withGroup(entity, representativeId),
      editionNote: entity === 'release-group' ? BEETS_PICKS_EDITION : '',
      files: [],
      filesNote: `The whole folder is imported again into the existing library album: ${item.path || ''}`,
      // The carrier's path is the existing album's folder as Beets stores it.
      destination: carrier?.destinationPath || DESTINATION_BY_TEMPLATE,
    };
  }
  return importSubmission({
    path: item.path || '',
    mb_albumid: representativeId,
    mb_releasegroupid: releaseGroupId || undefined,
    selected_source_files: selectedImportSourceFiles(sm, preview),
    track_mapping: sm?.track_mapping,
    ai_suggestion: suggestionWithOrigin(item, snapshot.suggestion?.suggestion as AiSuggestion | undefined),
  }, sm, entityOf, sm ? preview : undefined);
}

/** #813 Confirm match & import: the controlled import-with-id body. */
export function confirmImportSubmission(
  item: ReviewItem,
  releaseGroupId: string,
  representativeReleaseId: string,
  sm: SelectedMatch,
  previewState?: TargetPreviewState,
): Submission {
  const preview = previewState?.preview;
  // The backend treats an empty selected_source_files as a whole-folder
  // import, so the matched subset is always sent, as runApply does.
  return importSubmission({
    path: item.path || '',
    mb_albumid: representativeReleaseId,
    mb_releasegroupid: releaseGroupId,
    selected_source_files: selectedImportSourceFiles(sm, preview),
    track_mapping: sm?.track_mapping,
    queue_review: true,
  }, sm, (id) => applyMbidEntity(item, id, sm), preview);
}

/** Sends a confirmation's request exactly as built. */
function sendSubmission(request: SubmissionRequest): Promise<JobStartResponse | AttachRecordingResponse> {
  switch (request.kind) {
    case 'attach_recording': return attachRecording(request.itemId, request.recordingId);
    case 'match_album': return matchAlbum(request.albumId, request.mbId);
    case 'reimport': return reimportDisk(request.payload);
    case 'import': return importWithId(request.payload);
  }
}

// POST /api/albums/<id>/match reads a bare UUID as a Release (#580). A known
// Release Group id goes as its cached paired Release, else as a release-group
// URL the backend resolves; any other id (typed Release, URL) is sent as is.
export function matchAlbumInput(item: ReviewItem, id: string, sm?: SelectedMatch): string {
  if (sameMbid(id, item.mb_releasegroupid) && item.mb_albumid) return item.mb_albumid;
  if (sameMbid(id, item.mb_releasegroupid) || sameMbid(id, sm?.release_group_id)) {
    return musicBrainzReleaseGroupUrl(id) || id;
  }
  return id;
}

function targetPreviewKey(item: ReviewItem, selectedMatch?: SelectedMatch): string {
  if (!selectedMatch) return '';
  const mapped = selectedMatch.track_mapping
    .map((row) => `${row.num}:${row.status}:${row.source_path || ''}:${row.mb_trackid || row.mb_title || row.local_title}`)
    .join('|');
  return [
    item.id,
    item.path || '',
    existingAlbumId(item) || '',
    selectedMatch.release_group_id,
    selectedMatch.representative_release_id,
    selectedMatch.identity_validated === false ? 'identity-invalid' : selectedMatch.identity_validated === true ? 'identity-ok' : 'identity-unresolved',
    selectedMatch.candidate_identity_error || '',
    selectedMatch.preflight_status,
    selectedMatch.track_match_count ?? '',
    selectedMatch.total_tracks ?? '',
    mapped,
  ].join('::');
}


function currentTargetPreviewState(
  item: ReviewItem,
  selectedMatch: SelectedMatch | undefined,
  previews: Record<string, TargetPreviewState>,
): TargetPreviewState | undefined {
  const key = targetPreviewKey(item, selectedMatch);
  const state = previews[item.id];
  return key && state?.key === key ? state : undefined;
}


/** The album already has a Release ID; the server refuses folder delete/quarantine (#401). */
function needsOnlyReleaseGroup(item: ReviewItem): boolean {
  return item.missing_reason === 'missing_release_group';
}

/** Why Delete Folder is withheld on a qBittorrent row. The backend refuses it too. */
export const TORRENT_DELETE_REASON = 'This folder belongs to a qBittorrent torrent; deleting it would break seeding.';
/** Why rejected-file cleanup is withheld on a qBittorrent row. The backend refuses it too (409). */
export const TORRENT_CLEANUP_REASON = 'These files belong to a qBittorrent torrent; removing them would break seeding.';

function isTorrentSource(item: ReviewItem): boolean {
  return item.evidence?.source_mode === 'qbittorrent' || isQualityUpgrade(item.evidence);
}

function canDeleteFolder(item: ReviewItem): boolean {
  if (needsOnlyReleaseGroup(item) || isTorrentSource(item)) return false;
  return Boolean(item.path) && (item.type === 'pending_ai' || item.type === 'library_no_mb');
}

function actionTone(state?: ActionState): 'info' | 'success' | 'warning' | 'error' {
  if (state?.status === 'success') return 'success';
  if (state?.status === 'warning') return 'warning';
  if (state?.status === 'error') return 'error';
  return 'info';
}

const BATCH_PATHS_SHOWN = 5;

const BATCH_STOP_TEXT: Record<string, string> = {
  symlinked_audio: 'Import refused: the folder contains a linked file or folder (symlink or junction), or its path runs through one.',
  unverifiable_folder: 'Import refused: Web Manager could not check this folder (outside the import folders, unreadable in part, or no readable audio).',
  beets_partial: 'Beets imported part of this folder and skipped the paths below.',
  beets_skip: 'Beets skipped this folder; the evidence below is from Web Manager.',
};

/** Why a batch import stopped on this folder (#394), with the paths the server
 * named. Paths are plain text; the list is capped so a huge folder stays readable. */
export function BatchStopEvidence({ evidence, hideSkipNote }: { evidence?: ReviewEvidence; hideSkipNote?: boolean }) {
  if (!evidence?.origin_step || isQualityUpgrade(evidence)) return null;
  const code = evidence.origin_step === 'pre_import' ? evidence.conflict || '' : evidence.origin_step;
  // #813 follow-up: when the refused-folder decision banner already states the
  // skip, the plain "Beets skipped this folder" sentence is redundant noise.
  // Drop just that sentence; any named skipped paths below still render.
  const text = hideSkipNote && code === 'beets_skip' ? '' : BATCH_STOP_TEXT[code] || `Batch import stopped: ${code.replace(/_/g, ' ')}.`;
  const [title, paths] = evidence.symlinked_paths?.length
    ? ['Links found', evidence.symlinked_paths]
    : evidence.unreadable_paths?.length
      ? ['Could not be read', evidence.unreadable_paths]
      : evidence.skipped_paths?.length
        ? ['Skipped by Beets', evidence.skipped_paths]
        : ['', []];
  const more = paths.length - BATCH_PATHS_SHOWN;
  // Nothing left to say (suppressed note, no named paths) → render nothing
  // rather than an empty amber box.
  if (!text && !paths.length) return null;
  return (
    <div className="rounded border border-amber-500/30 bg-amber-950/40 px-2 py-1 text-amber-200">
      {text ? <div>{text}</div> : null}
      {paths.length ? (
        <>
          <div className="mt-1 font-semibold">{title}</div>
          <ul className="space-y-0.5 break-all font-mono text-xs">
            {paths.slice(0, BATCH_PATHS_SHOWN).map((path) => <li key={path}>{path}</li>)}
          </ul>
          {more > 0 ? <div>and {more} more</div> : null}
        </>
      ) : null}
    </div>
  );
}

export function isQualityUpgrade(evidence?: ReviewEvidence): boolean {
  return Boolean(
    evidence?.quality_upgrade
    || evidence?.duplicate_rule === 'quality_upgrade'
    || evidence?.origin_step === 'quality_upgrade',
  );
}

/** Why Import is off on a quality-upgrade row. The backend refuses it too
 * (error_code quality_upgrade_informational); this only keeps the button honest. */
export const QUALITY_UPGRADE_IMPORT_REASON = 'Replacing a library album with an upgrade is not available yet.';

/** Same release as a library album but a better-quality download. Informational only:
 * nothing replaces the library copy from here. */
export function QualityUpgradeNotice({ evidence }: { evidence?: ReviewEvidence }) {
  if (!isQualityUpgrade(evidence)) return null;
  const upgrade = evidence?.quality_upgrade;
  return (
    <div className="mt-2 space-y-1 text-sm text-graphite-200">
      <Chip size="small" color="info" label="Upgrade available" />
      {upgrade?.library_format && upgrade.source_format ? (
        <div>Library: {upgrade.library_format} → This download: {upgrade.source_format}</div>
      ) : null}
      <div className="text-xs text-muted">
        The library copy is unchanged. Replacing it with this download is not available here yet.
      </div>
    </div>
  );
}

function EvidenceSummary({ item, evidence: evidenceOverride, hideSkipNote }: { item?: ReviewItem; evidence?: ReviewEvidence; hideSkipNote?: boolean }) {
  const evidence = evidenceOverride ?? item?.evidence;
  const top = evidence?.top_candidates ?? [];
  const preflight = evidence?.preflight;
  const best = top[0];
  const examples = preflight?.examples ?? [];
  const batchStop = <BatchStopEvidence evidence={evidence} hideSkipNote={hideSkipNote} />;

  if (!best && !preflight) {
    const skipHidden = hideSkipNote && evidence?.origin_step === 'beets_skip' && !evidence?.skipped_paths?.length;
    return evidence?.origin_step && !skipHidden ? <div className="mt-3 text-xs text-muted">{batchStop}</div> : null;
  }

  return (
    <div className="mt-3 space-y-2 text-xs text-muted">
      {batchStop}
      <div className="flex flex-wrap items-center gap-2">
        {best ? (
          <span>
            Best match <strong className={scoreClass(scoreValue(best))}>{formatScore(scoreValue(best))}</strong>
          </span>
        ) : null}
        {best?.acoustid_hits ? <span>{best.acoustid_hits} AcoustID hit(s)</span> : null}
        {preflight ? (
          <>
            <span>
              Preflight{' '}
              <strong className={preflight.ok ? 'text-emerald-300' : 'text-rose-300'}>
                {preflight.ok ? 'OK' : 'Fail'}
              </strong>{' '}
              {preflight.matches ?? 0}/{preflight.expected ?? 0}
            </span>
            {preflight.audio_count ? <span>{preflight.audio_count} folder audio file(s)</span> : null}
            {preflight.min_required ? <span>Needs {preflight.min_required} match(es)</span> : null}
            {preflight.source_match_ratio !== undefined ? (
              <span>Folder match {formatPercent(preflight.source_match_ratio)}</span>
            ) : null}
            {preflight.acoustid_top_release ? (
              <span className={preflight.acoustid_mismatch ? 'font-semibold text-rose-300' : 'text-muted'}>
                AcoustID {preflight.acoustid_mismatch ? 'mismatch' : 'checked'}: selected{' '}
                {preflight.acoustid_target_hits ?? 0}, top {preflight.acoustid_top_hits ?? 0}
              </span>
            ) : null}
          </>
        ) : null}
      </div>
      {preflight?.acoustid_mismatch ? (
        <div className="rounded border border-rose-500/30 bg-rose-950/40 px-2 py-1 text-rose-200">
          {audioMismatchPreflightDetail(preflight)} Keep this in review until a matching release is selected or the wrong source folder is deleted.
        </div>
      ) : null}
      {preflight?.error ? (
        <div className="rounded border border-rose-500/30 bg-rose-950/40 px-2 py-1 text-rose-200">
          {preflight.error}
        </div>
      ) : null}
      {examples.length ? (
        <Disclosure>
          <DisclosureButton className="text-xs font-medium text-graphite-200 underline decoration-zinc-400 underline-offset-2 hover:text-graphite-50">
            Track match examples
          </DisclosureButton>
          <DisclosurePanel>
            <ul className="mt-1 space-y-1 rounded border border-graphite-700 bg-graphite-850 p-2 font-mono text-xs text-graphite-200">
              {examples.map((example) => (
                <li key={example}>{example.trim()}</li>
              ))}
            </ul>
          </DisclosurePanel>
        </Disclosure>
      ) : null}
    </div>
  );
}


const CLEANUP_TRACK_STATUSES = new Set<TrackRow['status']>([
  'extra',
  'unmatched_extra',
  'ignored_for_this_import',
  'different',
  'conflicting',
]);

function cleanupTrackRows(
  match?: Pick<SelectedMatch, 'track_mapping' | 'identity_validated'>,
  preview?: ImportTargetPreviewResponse,
): Array<Pick<TrackRow, 'status' | 'source_path'>> {
  if (match?.identity_validated === false) return [];
  return [
    ...(match?.track_mapping ?? [])
      .filter((row) => CLEANUP_TRACK_STATUSES.has(row.status) && Boolean(row.source_path))
      .map((row) => ({ status: row.status, source_path: row.source_path || '' })),
    ...(preview?.tracks ?? [])
      .filter((track) => CLEANUP_TRACK_STATUSES.has(track.status as TrackRow['status']) && Boolean(track.source_path))
      .map((track) => ({ status: track.status as TrackRow['status'], source_path: track.source_path || '' })),
  ].filter((row) => Boolean(row.source_path));
}

function selectedCleanupSourceFiles(
  match?: Pick<SelectedMatch, 'track_mapping' | 'identity_validated'>,
  preview?: ImportTargetPreviewResponse,
): string[] {
  const files = cleanupTrackRows(match, preview).map((row) => row.source_path || '').filter(Boolean);
  return [...new Set(files)];
}

/** Some selected files are different/conflicting audio, not just extras. */
function hasWrongAudioCleanupMismatch(
  match?: Pick<SelectedMatch, 'track_mapping' | 'identity_validated'>,
  preview?: ImportTargetPreviewResponse,
): boolean {
  return cleanupTrackRows(match, preview).some((row) => row.status === 'conflicting' || row.status === 'different');
}

function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? '' : 's'}`;
}

/** Reports what the server did, not what was asked: a delete request is
 * downgraded to quarantine (#392), and the counts come from the response. */
export function cleanupResultMessage(result: ImportReviewFileCleanupResponse): string {
  const quarantined = result.quarantined_count ?? 0;
  const deleted = result.deleted_count ?? 0;
  const skipped = result.skipped_count ?? 0;
  const remaining = result.remaining_audio_count ?? 0;
  const parts = [`Quarantined ${plural(quarantined, 'file')}`];
  if (deleted) parts.push(`deleted ${plural(deleted, 'file')}`);
  if (skipped) parts.push(`skipped ${plural(skipped, 'file')}`);
  let message = `${parts.join('; ')}. ${plural(remaining, 'audio file')} remain in the folder.`;
  if (quarantined) message += ' Quarantined files can be restored.';
  if (result.downgraded_to_quarantine) message += ' The server quarantined them instead of deleting them.';
  return message;
}

function unmatchedExtraTrackCount(match?: Pick<SelectedMatch, 'track_mapping'>): number {
  return (match?.track_mapping ?? []).filter((row) => row.status === 'extra').length;
}

interface TrackDataPreflight {
  ok: boolean;
  matches: number;
  expected: number;
  audio_count: number;
  match_ratio: number;
  source_match_ratio: number;
  is_partial_import: boolean;
  extra_count: number;
  error?: string;
}

interface TrackData {
  comparison: TrackRow[];
  matched_count: number;
  fuzzy_count: number;
  extra_count: number;
  mb_track_count: number;
  local_track_count: number;
  mb_releasegroupid?: string;
  selected_release_group_id?: string;
  representative_release_id?: string;
  representative_release_group_id?: string;
  rejected_representative_release_id?: string;
  release_title?: string;
  release_artist?: string;
  date?: string;
  identity_validated?: boolean | null;
  candidate_identity_error?: string;
  release_group_diagnostics?: Record<string, unknown>;
  preflight?: TrackDataPreflight | null;
  /** The server's time budget ran out: not every edition/fingerprint was checked. */
  partial?: boolean;
}

/** The backend revalidation answer for a candidate, when the page holds one. */
export interface RevalidationVerdict {
  is_importable?: boolean;
  manual_import_allowed?: boolean;
  preflight_reason?: string;
}

/** D04: the target preview says Blocked, or could not be built. No "ready" wording then. */
function isTargetPreviewBlocked(state?: TargetPreviewState): boolean {
  return state?.status === 'error' || (state?.status === 'ready' && state.preview?.safe !== true);
}

const TARGET_PREVIEW_BLOCKED_TEXT = 'The match itself passed, but the target path preview refused this import.';
const TARGET_PREVIEW_PENDING_TEXT = 'Waiting for the target path preview before this match can import.';

/** Why "ready" wording is withheld: the preview refused (`blocked`), or an import still waits
 * for it (`pending`: idle, not requested yet, or loading). null when nothing holds it back. */
export type TargetPreviewHold = 'blocked' | 'pending' | null;

export function targetPreviewHold(state: TargetPreviewState | undefined, awaitsPreview: boolean): TargetPreviewHold {
  if (isTargetPreviewBlocked(state)) return 'blocked';
  if (awaitsPreview && (!state || state.status === 'idle' || state.status === 'loading')) return 'pending';
  return null;
}

function targetPreviewHoldText(hold: TargetPreviewHold): string {
  return hold === 'pending' ? TARGET_PREVIEW_PENDING_TEXT : TARGET_PREVIEW_BLOCKED_TEXT;
}

const PREFLIGHT_NOT_RUN_REASON = 'Import blocked: the backend has not checked this candidate\'s album identity yet. Enter its Release Group ID and click Validate ID, or run Find Match.';

/** D04 / ARCH-005: whether a match may import, mirrored from the backend album preflight (`ap`),
 * its matching decision and the folder's deterministic verdict. The candidate track probe's own
 * `preflight.ok` and the importable-row count are not authority; they only feed counts. */
export function albumPreflightEligibility(input: {
  hasTrackData: boolean;
  status: SelectedMatch['preflight_status'];
  ap: ReviewPreflight | null;
  identityValidated: boolean | null;
  isReleaseGroupUsable: boolean;
  hasRepresentativeRelease: boolean;
  importableTrackCount: number;
  confidenceScore: number | null;
  autoVerdict?: boolean;
  revalidation?: RevalidationVerdict | null;
}): Pick<SelectedMatch, 'preflight_status' | 'preflight_ok' | 'is_importable' | 'auto_fix_eligible' | 'manual_import_allowed'> {
  const { ap, identityValidated, revalidation } = input;
  const decision = ap?.matching_decision ?? null;
  const preflightStatus: SelectedMatch['preflight_status'] = !input.hasTrackData ? input.status
    : identityValidated === false ? 'failed'
      : ap == null ? 'not_run'
        : ap.ok === true && !ap.acoustid_mismatch && decision?.action_allowed !== false ? 'passed' : 'failed';
  const isImportable = preflightStatus === 'passed' && identityValidated !== false
    && input.isReleaseGroupUsable && input.hasRepresentativeRelease && input.importableTrackCount > 0
    && (revalidation ? revalidation.is_importable === true : true);
  return {
    preflight_status: preflightStatus,
    preflight_ok: ap == null ? null : preflightStatus === 'passed',
    is_importable: isImportable,
    auto_fix_eligible: isImportable && identityValidated === true && decision?.action_allowed === true
      && input.autoVerdict !== false
      && input.confidenceScore !== null && input.confidenceScore >= AUTO_IMPORT_CONFIDENCE_THRESHOLD,
    manual_import_allowed: !isImportable && identityValidated !== false && ap?.ok === false && !ap.acoustid_mismatch
      && decision?.manual_import_allowed === true && input.importableTrackCount > 0
      && (revalidation ? revalidation.manual_import_allowed === true : true),
  };
}

/** The backend's own words for a refused album preflight; never a count the page derived. */
function backendPreflightReason(ap: ReviewPreflight, note?: string): string {
  return (ap.matching_decision?.explanation || '').trim() || (note || '').trim() || preflightBlockedVerdict(ap);
}

/** The server answers within ~20 s; past this the card stops waiting and offers Retry. */
export const TRACK_COMPARISON_TIMEOUT_MS = 45_000;
export const TRACK_COMPARISON_TIMEOUT_MESSAGE =
  'The track comparison is taking too long (MusicBrainz or AcoustID may be slow). Retry in a moment.';

export function buildCandidateSelectedMatch(
  candidate: ReviewCandidate,
  trackData: TrackData | null,
  status: SelectedMatch['preflight_status'] = trackData ? 'passed' : 'not_run',
  reason = '',
  identityRejection?: IdentityRejectionSource,
  revalidation?: RevalidationVerdict | null,
): SelectedMatch {
  const releaseGroupId = (trackData?.selected_release_group_id || trackData?.mb_releasegroupid || candidate.mb_releasegroupid || '').trim();
  const representativeReleaseId = (trackData?.representative_release_id || candidate.mb_albumid || '').trim();
  // The track comparison does not run the artist gate; keep the suggestion's rejection.
  const rejectedReason = identityRejectionFor(releaseGroupId, representativeReleaseId, identityRejection);
  // #596: the comparison proves Release Group membership, not the artist. Only
  // the suggestion's own proven verdict for this same candidate makes it true;
  // otherwise it stays unresolved (null): importable by hand, never auto.
  const sameAsSuggestion = sameMbid(releaseGroupId, identityRejection?.mb_releasegroupid)
    || sameMbid(representativeReleaseId, identityRejection?.representative_mb_albumid || identityRejection?.mb_albumid);
  const identityValidated: boolean | null = trackData?.identity_validated === false || rejectedReason !== null
    ? false
    : trackData?.identity_validated === true && identityRejection?.identity_validated === true && sameAsSuggestion
      ? true
      : null;
  const identityOk = identityValidated !== false;
  const candidateIdentityError = (trackData?.candidate_identity_error || '').trim() || rejectedReason || '';
  const totalTracks = trackData?.mb_track_count ?? (typeof candidate.tracks === 'number' ? candidate.tracks : null);
  const localCount = trackData?.local_track_count ?? null;
  const matched = trackData?.matched_count ?? null;
  const mapping = trackData?.comparison ?? [];
  const importableRows = selectedImportRows(mapping);
  const importableTrackCount = importableRows.length;
  const isPartialImport = Boolean(
    trackData && importableTrackCount > 0
    && totalTracks !== null && importableTrackCount < totalTracks,
  );
  // D04: the suggestion's album preflight governs this same candidate; else the backend
  // revalidation answer; else nothing has checked it. trackData.preflight is a tracklist probe only.
  const suggestionPreflight = sameAsSuggestion ? identityRejection?.preflight ?? null : null;
  const ap: ReviewPreflight | null = suggestionPreflight
    ?? (revalidation ? { ok: revalidation.is_importable === true, matching_decision: { manual_import_allowed: revalidation.manual_import_allowed } } : null);
  const isReleaseGroupUsable = isMusicBrainzUuid(releaseGroupId);
  const hasRepresentativeRelease = isMusicBrainzUuid(representativeReleaseId);
  const confidenceScore = normalizedScoreValue(scoreValue(candidate));
  const eligibility = albumPreflightEligibility({
    hasTrackData: Boolean(trackData),
    status,
    ap,
    identityValidated,
    isReleaseGroupUsable,
    hasRepresentativeRelease,
    importableTrackCount,
    confidenceScore,
    autoVerdict: sameAsSuggestion ? identityRejection?.review_evidence?.deterministic_decision?.auto_import?.eligible : undefined,
    revalidation,
  });
  const preflightStatus = eligibility.preflight_status;
  const isImportable = eligibility.is_importable;
  const missingFromRelease = totalTracks !== null ? Math.max(0, totalTracks - importableTrackCount) : 0;
  const extraCount = trackData?.extra_count ?? mapping.filter((row) => row.status === 'extra').length;
  const defaultReason = trackData
    ? !identityOk
      ? candidateIdentityError || 'Representative Release ID rejected: it does not belong to selected Release Group.'
      : preflightStatus === 'not_run'
        ? PREFLIGHT_NOT_RUN_REASON
        : preflightStatus === 'failed'
          ? suggestionPreflight
            ? backendPreflightReason(suggestionPreflight, identityRejection?.preflight_note)
            : (revalidation?.preflight_reason || '').trim() || 'Import blocked by the backend album preflight.'
          : isPartialImport && isImportable
            ? `Partial import ready: ${importableTrackCount} verified track${importableTrackCount === 1 ? '' : 's'} will import.${extraCount > 0 ? ` ${extraCount} unmatched file${extraCount === 1 ? '' : 's'} will stay in review.` : ''}${missingFromRelease > 0 ? ` ${missingFromRelease} album track${missingFromRelease === 1 ? '' : 's'} can be acquired later.` : ''}`
            : `${importableTrackCount}/${totalTracks ?? 0} tracks matched.`
    : 'Track comparison has not finished for this candidate.';
  const fingerprintConfirmed = Number(candidate.acoustid_hits || candidate.acoustid_release_hits || 0) > 0
    || Number(trackData?.release_group_diagnostics?.fingerprint_matches || 0) > 0
    || hasFingerprintRow(mapping);
  let confidenceLevel = capUnverifiedConfidence(confidenceLevelForScore(confidenceScore), fingerprintConfirmed);
  if (!identityOk || !isReleaseGroupUsable) {
    confidenceLevel = 'blocked';
  } else if (preflightStatus === 'failed' || (trackData && preflightStatus === 'not_run')) {
    confidenceLevel = 'not_importable';
  }
  const autoFixEligible = eligibility.auto_fix_eligible;
  const autoFixRequiresReview = false;
  const autoFixReason = selectedMatchAutomationReason(
    confidenceLevel,
    confidenceScore,
    isImportable,
    preflightStatus,
    isReleaseGroupUsable,
    hasRepresentativeRelease,
    importableTrackCount,
    missingFromRelease,
    extraCount,
    reason || defaultReason,
    isPartialImport,
    importableTrackCount || matched,
    totalTracks,
    identityValidated === true,
    autoFixEligible,
  );

  return {
    release_group_id: releaseGroupId,
    representative_release_id: representativeReleaseId,
    artist: trackData?.release_artist || candidate.artist || '',
    album: trackData?.release_title || candidate.album || '',
    year: String((trackData?.date || '').slice(0, 4) || candidate.date || candidate.year || ''),
    track_match_count: matched,
    total_tracks: totalTracks,
    local_track_count: localCount,
    track_mapping: mapping,
    preflight_status: preflightStatus,
    preflight_reason: reason || defaultReason,
    is_release_group_usable: isReleaseGroupUsable,
    is_importable: isImportable,
    is_partial_import: isPartialImport,
    confidence_score: confidenceScore,
    confidence_level: confidenceLevel,
    auto_fix_eligible: autoFixEligible,
    auto_fix_requires_review: autoFixRequiresReview,
    auto_fix_reason: autoFixReason,
    missing_track_count: missingFromRelease,
    match_count: importableTrackCount || matched,
    preflight_ok: eligibility.preflight_ok,
    manual_import_allowed: eligibility.manual_import_allowed,
    identity_validated: identityValidated,
    candidate_identity_error: candidateIdentityError,
    representative_release_group_id: trackData?.representative_release_group_id || '',
    rejected_representative_release_id: trackData?.rejected_representative_release_id || '',
    release_group_diagnostics: trackData?.release_group_diagnostics || {},
    source: 'candidate',
  };
}
export function buildAiSelectedMatch(suggestion: AiSuggestion): SelectedMatch {
  const releaseGroupId = (suggestion.mb_releasegroupid || '').trim();
  const representativeReleaseId = (suggestion.representative_mb_albumid || suggestion.mb_albumid || '').trim();
  const preflight = suggestion.preflight ?? null;
  const mapping = ((suggestion.track_mapping ?? []) as TrackRow[]).filter(Boolean);
  const importableTrackCount = selectedImportRows(mapping).length;
  const extraCount = mapping.filter((row) => row.status === 'extra').length;
  const matched = suggestion.track_match_count ?? preflight?.matches ?? (importableTrackCount || null);
  const total = suggestion.mb_track_count ?? preflight?.expected ?? null;
  const localCount = suggestion.local_track_count ?? preflight?.audio_count ?? null;
  const missingTrackCount = total !== null ? Math.max(0, total - importableTrackCount) : 0;
  const isPartialImport = Boolean(importableTrackCount > 0 && total !== null && importableTrackCount < total);
  // null = the artist could not be compared (#584): not blocked, but not proven.
  const identityValidated = suggestion.identity_validated !== false;
  const candidateIdentityError = (suggestion.candidate_identity_error || '').trim();
  const isReleaseGroupUsable = isMusicBrainzUuid(releaseGroupId);
  const hasRepresentativeRelease = isMusicBrainzUuid(representativeReleaseId);
  const confidenceScore = normalizedScoreValue(suggestion.confidence_score ?? undefined);
  // D04 / ARCH-005: the backend album preflight and its matching decision decide; the mapping
  // row count never turns a refused preflight into "passed".
  const eligibility = albumPreflightEligibility({
    hasTrackData: true,
    status: 'not_run',
    ap: preflight,
    identityValidated: suggestion.identity_validated ?? null,
    isReleaseGroupUsable,
    hasRepresentativeRelease,
    importableTrackCount,
    confidenceScore,
    autoVerdict: suggestion.review_evidence?.deterministic_decision?.auto_import?.eligible,
  });
  const status = eligibility.preflight_status;
  const isImportable = eligibility.is_importable;
  const fingerprintConfirmed = (Number(preflight?.acoustid_target_hits || 0) > 0 && preflight?.acoustid_mismatch !== true)
    || hasFingerprintRow(mapping);
  let confidenceLevel = capUnverifiedConfidence(
    confidenceScore !== null ? confidenceLevelForScore(confidenceScore) : confidenceLevelFromAi(suggestion.confidence),
    fingerprintConfirmed,
  );
  if (!identityValidated || !isReleaseGroupUsable) {
    confidenceLevel = 'blocked';
  } else if (status !== 'passed') {
    confidenceLevel = 'not_importable';
  }
  const reason = candidateIdentityError
    || (status === 'failed' && preflight ? backendPreflightReason(preflight, suggestion.preflight_note) : '')
    || (status === 'not_run' ? 'Import blocked: the backend album preflight has not run for this match. Run Find Match again.' : '')
    || suggestion.preflight_note
    || (isPartialImport && isImportable
      ? `Partial import ready: ${importableTrackCount} verified track${importableTrackCount === 1 ? '' : 's'} will import.${extraCount > 0 ? ` ${extraCount} unmatched file${extraCount === 1 ? '' : 's'} will stay in review.` : ''}${missingTrackCount > 0 ? ` ${missingTrackCount} album track${missingTrackCount === 1 ? '' : 's'} can be acquired later.` : ''}`
      : preflight
        ? `${matched ?? 0}/${total ?? 0} tracks matched.`
        : 'Track comparison has not finished for this candidate.');
  // #596: an unresolved identity (null) is never auto-import eligible.
  const autoFixEligible = eligibility.auto_fix_eligible;
  return {
    release_group_id: releaseGroupId,
    representative_release_id: representativeReleaseId,
    artist: suggestion.albumartist || '',
    album: suggestion.album || '',
    year: String(suggestion.year || ''),
    track_match_count: matched,
    total_tracks: total,
    local_track_count: localCount,
    track_mapping: mapping,
    preflight_status: status,
    preflight_reason: reason,
    is_release_group_usable: isReleaseGroupUsable,
    is_importable: isImportable,
    is_partial_import: isPartialImport,
    confidence_score: confidenceScore,
    confidence_level: confidenceLevel,
    auto_fix_eligible: autoFixEligible,
    auto_fix_requires_review: false,
    auto_fix_reason: selectedMatchAutomationReason(
      confidenceLevel,
      confidenceScore,
      isImportable,
      status,
      isReleaseGroupUsable,
      hasRepresentativeRelease,
      importableTrackCount,
      missingTrackCount,
      extraCount,
      reason,
      isPartialImport,
      importableTrackCount || matched,
      total,
      suggestion.identity_validated === true,
      autoFixEligible,
    ),
    missing_track_count: missingTrackCount,
    match_count: importableTrackCount || matched,
    preflight_ok: eligibility.preflight_ok,
    manual_import_allowed: eligibility.manual_import_allowed,
    identity_validated: identityValidated ? (suggestion.identity_validated ?? null) : false,
    candidate_identity_error: candidateIdentityError,
    representative_release_group_id: suggestion.representative_release_group_id || '',
    rejected_representative_release_id: suggestion.rejected_representative_release_id || '',
    ai_available: suggestion.ai_available,
    ai_unavailable_reason: suggestion.ai_unavailable_reason,
    matching_method: suggestion.matching_method || suggestion.match_method,
    warnings: suggestion.warnings,
    action_eligibility: suggestion.action_eligibility,
    eligibility_reason: suggestion.eligibility_reason,
    matching_contract: suggestion.matching_contract,
    acoustid_corroboration: suggestion.acoustid_corroboration,
    fingerprint_conflicts: suggestion.fingerprint_conflicts,
    recording_id_conflicts: suggestion.recording_id_conflicts,
    title_mismatch_warnings: suggestion.title_mismatch_warnings,
    required_review: suggestion.required_review,
    source: 'ai',
  };
}

function savedSelectedMatch(item: ReviewItem): SelectedMatch | null {
  const suggestion = item.suggestion;
  if (!suggestion?.track_mapping?.length) return null;
  const match = buildAiSelectedMatch(suggestionWithOrigin(item, suggestion));
  return match.track_mapping.length ? match : null;
}

type MatchingSafetyRow = { label: string; value: string; tone?: 'ok' | 'warn' | 'neutral' };

function isRecordValue(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function safetyText(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'boolean') return value ? 'yes' : 'no';
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '';
  if (typeof value === 'string') return value.trim();
  if (Array.isArray(value)) return value.map(safetyText).filter(Boolean).join(', ');
  if (isRecordValue(value)) {
    const eligible = typeof value.eligible === 'boolean' ? (value.eligible ? 'eligible' : 'not eligible') : '';
    const reason = safetyText(value.reason || value.eligibility_reason || value.status || value.decision);
    return [eligible, reason].filter(Boolean).join(': ') || JSON.stringify(value).slice(0, 180);
  }
  return '';
}

function safetyList(...values: unknown[]): string[] {
  const out: string[] = [];
  for (const value of values) {
    if (!value) continue;
    if (Array.isArray(value)) {
      for (const item of value) {
        const text = safetyText(item);
        if (text) out.push(text);
      }
    } else {
      const text = safetyText(value);
      if (text) out.push(text);
    }
  }
  return [...new Set(out)];
}

function optionalAiWarning(message: string): string {
  return /OPENAI_API_KEY not configured|OPENROUTER_API_KEY|AI_API_KEY|AI provider not configured|no AI provider/i.test(message)
    ? 'AI ranking was skipped because no provider is configured.'
    : '';
}

/** Plain words for why AI ranking was not used. The provider's own text
 * (which can quote a request, a response body or a key) never reaches the page. */
export function plainAiUnavailableReason(reason?: string | null): string {
  const text = reason || '';
  const fallback = 'Matching used MusicBrainz and AcoustID only.';
  if (!text || /not configured|no AI provider|API_KEY|disabled/i.test(text)) {
    return `AI ranking is not configured. ${fallback} Setting up an AI provider in Settings is optional.`;
  }
  if (/\b402\b|payment|credit|quota|insufficient/i.test(text)) {
    return `The AI provider refused the request: the account is out of credit or over its quota. ${fallback} Add credit or change the AI provider in Settings.`;
  }
  if (/\b40[13]\b|unauthori[sz]ed|forbidden|invalid.{0,20}key/i.test(text)) {
    return `The AI provider rejected its API key. ${fallback} Check the AI key in Settings.`;
  }
  if (/\b429\b|rate.?limit/i.test(text)) {
    return `The AI provider is rate limiting requests. ${fallback} Try Find Match again in a few minutes.`;
  }
  if (/\b5\d\d\b|timed? ?out|unavailable|unreachable|connection|network/i.test(text)) {
    return `The AI provider could not be reached or had a server error. ${fallback} Try Find Match again later.`;
  }
  return `AI ranking was not available for this match. ${fallback}`;
}

/** Plain words for a Find Match request that failed. Raw error text (HTTP
 * bodies, provider messages) is not shown. */
export function findMatchFailureMessage(err: unknown): string {
  const status = (err as { httpStatus?: number } | null | undefined)?.httpStatus;
  const unchanged = 'Nothing was changed.';
  if (status === 0 || status === undefined) {
    return `Find Match could not reach the server. ${unchanged} Check your connection and run Find Match again.`;
  }
  if (status === 402) {
    return `Find Match was refused because the AI provider is out of credit. ${unchanged} Add credit or change the AI provider in Settings, or enter a MusicBrainz ID by hand.`;
  }
  if (status === 401 || status === 403) {
    return `Find Match was not allowed. ${unchanged} Sign in again and retry.`;
  }
  if (status === 404) {
    return `Find Match could not find this folder or album on the server. ${unchanged} Refresh the queue; it may already have been handled.`;
  }
  if (status === 429) {
    return `Find Match is being rate limited. ${unchanged} Wait a minute and run Find Match again.`;
  }
  if (status >= 500) {
    return `The matching service is unavailable. ${unchanged} Run Find Match again in a moment; if it keeps failing, check the server log.`;
  }
  return `Find Match failed. ${unchanged} Run Find Match again, or enter a MusicBrainz ID by hand.`;
}

/** The server refused this Find Match because others are running (503
 * suggest_busy): retryable, not a failure. */
function findMatchBusyMessage(err: unknown): string {
  return apiErrorBody(err)?.code === 'suggest_busy' ? KNOWN_ERROR_CODES.suggest_busy : '';
}

/** Fixed wording for error codes this page knows; the server's own text for
 * them is not shown. */
const KNOWN_ERROR_CODES: Record<string, string> = {
  suggest_busy: 'Find Match is already running for other items; try again in a moment.',
  attachment_in_progress: 'A Recording ID attachment is already running for this item. Wait for it to finish (see the Jobs page), then refresh.',
  matching_decision_stale: 'The matching decision has changed since it was displayed. Click Refresh and review the item again.',
};

/** Plain words for any failed request on this page: what failed and what to
 * do next. Raw server text (HTTP bodies, tracebacks, paths, provider
 * messages, keys) is never shown; the HTTP status is, for support. */
export function plainRequestError(err: unknown, action: string): string {
  const known = KNOWN_ERROR_CODES[apiErrorBody(err)?.code ?? ''];
  if (known) return known;
  if (isEngineOffline(err)) {
    return `${action} failed because Beets is not available. Check the Beets status on the System page, then try again.`;
  }
  const status = (err as { httpStatus?: number } | null | undefined)?.httpStatus;
  if (status === undefined) return `${action} failed. Try again; if it keeps failing, check the server log.`;
  if (status === 0) return `${action} failed: the server could not be reached. Check your connection, then try again.`;
  if (status === 401 || status === 403) return `${action} was not allowed (HTTP ${status}). Sign in again, then retry.`;
  if (status === 404) return `${action} failed: the item was not found on the server (HTTP 404). Click Refresh; it may already have been handled.`;
  if (status === 409) return `${action} failed: the item changed on the server (HTTP 409). Click Refresh and review it again.`;
  if (status === 429) return `${action} was rate limited (HTTP 429). Wait a minute, then try again.`;
  if (status >= 500) return `${action} failed with a server error (HTTP ${status}). Try again in a moment; if it keeps failing, check the server log.`;
  return `${action} was rejected by the server (HTTP ${status}). Check the selected match or ID, then try again.`;
}

const INVALID_MBID_MESSAGE = 'This is not a valid MusicBrainz UUID or URL. Paste a release or release-group UUID, or a MusicBrainz URL, then validate again.';

/** An action error: the optional-AI note when that is all it is, else plain words. */
function actionError(err: unknown, action: string): ActionState {
  const aiWarning = optionalAiWarning(errorMessage(err));
  if (aiWarning) return { status: 'warning', message: aiWarning };
  // A known code (already running, decision changed) is a retryable warning.
  const known = Boolean(KNOWN_ERROR_CODES[apiErrorBody(err)?.code ?? '']);
  return { status: known ? 'warning' : 'error', message: plainRequestError(err, action) };
}

/** The start request may have reached the server even though no answer came
 * back (connection lost, gateway timeout): the job may be running. */
function startOutcomeUnknown(err: unknown): boolean {
  const e = err as { httpStatus?: number; isNetworkError?: boolean; isTimeout?: boolean } | null | undefined;
  return e?.isNetworkError === true || e?.isTimeout === true || e?.httpStatus === 0 || e?.httpStatus === 502 || e?.httpStatus === 504;
}
export function matchingSafetyData(response?: AiSuggestResponse, selectedMatch?: SelectedMatch): { rows: MatchingSafetyRow[]; warnings: string[] } {
  const suggestion = response?.suggestion ?? response?.suggestions;
  const contract = isRecordValue(selectedMatch?.matching_contract)
    ? selectedMatch?.matching_contract
    : isRecordValue(suggestion?.matching_contract)
      ? suggestion?.matching_contract
      : isRecordValue(response?.matching_contract)
        ? response?.matching_contract
        : undefined;
  const rows: MatchingSafetyRow[] = [];
  const source = selectedMatch?.source || safetyText(suggestion?.matching_method || response?.matching_method || contract?.source);
  if (source) rows.push({ label: 'Matching source', value: source.replace(/_/g, ' '), tone: 'neutral' });
  const evidence = isRecordValue(contract?.evidence) ? contract?.evidence as Record<string, unknown> : undefined;
  const canonical = isRecordValue(evidence?.canonical_match) ? evidence?.canonical_match as Record<string, unknown> : undefined;
  const canonicalAlignment = isRecordValue(canonical?.track_alignment) ? canonical?.track_alignment as Record<string, unknown> : undefined;
  const canonicalIdentity = isRecordValue(canonical?.suggested_identity) ? canonical?.suggested_identity as Record<string, unknown> : undefined;
  if (canonical?.state) {
    const value = safetyText(canonical.state).replace(/_/g, ' ');
    rows.push({ label: 'Evidence state', value, tone: /conflict|insufficient/i.test(value) ? 'warn' : 'ok' });
  }
  if (canonical?.release_group_status) {
    const value = safetyText(canonical.release_group_status).replace(/_/g, ' ');
    rows.push({ label: 'Release Group evidence', value, tone: /conflict|missing/i.test(value) ? 'warn' : 'ok' });
  }
  const canonicalRgid = safetyText(canonicalIdentity?.release_group_id);
  if (canonicalRgid) rows.push({ label: 'Canonical RGID', value: canonicalRgid, tone: 'neutral' });
  const matchedCount = safetyText(canonicalAlignment?.matched_count);
  const targetCount = safetyText(canonicalAlignment?.total_target_tracks);
  if (matchedCount || targetCount) rows.push({ label: 'Canonical alignment', value: `${matchedCount || '0'}/${targetCount || '0'} tracks`, tone: matchedCount === targetCount && matchedCount !== '0' ? 'ok' : 'warn' });
  const missingCount = safetyText(canonicalAlignment?.missing_count);
  if (missingCount && missingCount !== '0') rows.push({ label: 'Missing canonical tracks', value: missingCount, tone: 'warn' });
  const extraCount = safetyText(canonicalAlignment?.unmatched_local_count);
  if (extraCount && extraCount !== '0') rows.push({ label: 'Unmatched local files', value: extraCount, tone: 'warn' });
  const aiAvailable = selectedMatch?.ai_available ?? suggestion?.ai_available ?? response?.ai_available;
  const aiReason = selectedMatch?.ai_unavailable_reason || suggestion?.ai_unavailable_reason || response?.ai_unavailable_reason || '';
  if (aiAvailable !== undefined || aiReason) {
    rows.push({
      label: 'AI availability',
      value: aiAvailable === false ? plainAiUnavailableReason(aiReason) : 'AI ranking available',
      tone: aiAvailable === false ? 'warn' : 'ok',
    });
  }
  const eligibility = selectedMatch?.action_eligibility ?? suggestion?.action_eligibility ?? response?.action_eligibility ?? contract?.action_eligibility;
  const eligibilityText = safetyText(eligibility);
  if (eligibilityText) rows.push({ label: 'Eligibility decision', value: eligibilityText, tone: /not|block|fail|ineligible/i.test(eligibilityText) ? 'warn' : 'ok' });
  const eligibilityReason = selectedMatch?.eligibility_reason || suggestion?.eligibility_reason || response?.eligibility_reason || safetyText(contract?.eligibility_reason);
  if (eligibilityReason) rows.push({ label: 'Eligibility reason', value: eligibilityReason, tone: /block|conflict|fail|review/i.test(eligibilityReason) ? 'warn' : 'neutral' });
  const requiredReview = selectedMatch?.required_review ?? suggestion?.required_review ?? response?.required_review ?? contract?.required_review;
  if (requiredReview !== undefined) rows.push({ label: 'Required review', value: safetyText(requiredReview), tone: requiredReview ? 'warn' : 'ok' });
  const corroboration = selectedMatch?.acoustid_corroboration || suggestion?.acoustid_corroboration || response?.acoustid_corroboration || safetyText(contract?.acoustid_corroboration);
  if (corroboration) rows.push({ label: 'AcoustID corroboration', value: corroboration, tone: /conflict|mismatch|no/i.test(corroboration) ? 'warn' : 'ok' });
  const warnings = safetyList(
    selectedMatch?.warnings,
    suggestion?.warnings,
    response?.warnings,
    contract?.warnings,
    contract?.conflicts,
    canonical?.conflicts,
    canonical?.review_reasons,
    selectedMatch?.fingerprint_conflicts,
    suggestion?.fingerprint_conflicts,
    response?.fingerprint_conflicts,
    contract?.fingerprint_conflicts,
    selectedMatch?.recording_id_conflicts,
    suggestion?.recording_id_conflicts,
    response?.recording_id_conflicts,
    contract?.recording_id_conflicts,
    selectedMatch?.title_mismatch_warnings,
    suggestion?.title_mismatch_warnings,
    response?.title_mismatch_warnings,
    contract?.title_mismatch_warnings,
  );
  return { rows, warnings };
}

/** ARCH-034: marks a stored AI suggestion whose folder changed since it was
 *  generated, so the operator knows to re-run Find Match instead of trusting
 *  it. Hidden once a fresh candidate is selected (its own preflight governs).
 *  Surfacing only -- Apply still requires a fresh match/preview regardless. */
export function SuggestionStaleBadge({ item, selectedMatchActive }: { item: ReviewItem; selectedMatchActive: boolean }) {
  if (!item.suggestion_stale || selectedMatchActive) return null;
  return (
    <Chip
      size="small"
      color="warning"
      variant="outlined"
      label="Suggestion stale"
      title="The folder changed since this suggestion was generated. Run Find Match again before importing."
    />
  );
}

export function MatchingSafetyPanel({ response, selectedMatch }: { response?: AiSuggestResponse; selectedMatch?: SelectedMatch }) {
  const { rows, warnings } = matchingSafetyData(response, selectedMatch);
  if (!rows.length && !warnings.length) return null;
  return (
    <div className="mt-3 rounded border border-graphite-700 bg-graphite-850 px-3 py-2 text-xs text-graphite-200" data-import-review-matching-safety>
      <div className="font-semibold text-graphite-50">Backend matching safety</div>
      {rows.length ? (
        <div className="mt-2 grid gap-1 sm:grid-cols-2">
          {rows.map((row) => (
            <div key={`${row.label}:${row.value}`}>
              <span className="font-medium text-graphite-50">{row.label}:</span>{' '}
              <span className={row.tone === 'warn' ? 'text-amber-200' : row.tone === 'ok' ? 'text-emerald-200' : 'text-graphite-200'}>{row.value}</span>
            </div>
          ))}
        </div>
      ) : null}
      {warnings.length ? (
        <div className="mt-2 rounded border border-amber-500/40 bg-amber-950/40 px-2 py-1.5 text-amber-200">
          <div className="font-semibold">Warnings</div>
          <ul className="mt-1 list-disc space-y-1 pl-4">
            {warnings.map((warning) => <li key={warning}>{warning}</li>)}
          </ul>
        </div>
      ) : null}
    </div>
  );
}
const TRACK_STATUS_COLORS: Record<TrackRow['status'], string> = {
  matched: 'text-emerald-300',
  fuzzy: 'text-amber-400',
  verified_match: 'text-emerald-300',
  acoustid_verified: 'text-emerald-300',
  different: 'text-red-400',
  conflicting: 'text-red-400',
  missing: 'text-muted',
  extra: 'text-muted',
  unmatched_extra: 'text-muted',
  ignored_for_this_import: 'text-muted',
};

const TRACK_STATUS_LABELS: Record<TrackRow['status'], string> = {
  matched: 'Matched',
  fuzzy: 'Fuzzy',
  verified_match: 'Verified',
  acoustid_verified: 'AcoustID verified',
  different: 'Different',
  conflicting: 'Conflict',
  missing: 'Missing',
  extra: 'Extra',
  unmatched_extra: 'Extra',
  ignored_for_this_import: 'Left in review',
};

function fileBasename(path: string): string {
  return path.replace(/\\/g, '/').split('/').pop() || path;
}

/** The pending-audio stream for one downloaded file of a Review row: the row's id and the
 * comparison's source_index, never a path (the server resolves and confines the file). */
export function pendingAudioUrl(reviewId: string, sourceIndex: number): string {
  return `/api/import-review/pending-audio?${new URLSearchParams({ id: reviewId, track: String(sourceIndex) })}`;
}

function listenable(reviewId: string | undefined, row: TrackRow): row is TrackRow & { source_index: number } {
  return Boolean(reviewId?.startsWith('pending:') && row.source_path && typeof row.source_index === 'number');
}

export function TrackComparisonTable({ tracks, reviewId }: { tracks: TrackRow[]; reviewId?: string }) {
  // Listening: a downloaded file can be played before import, to tell which recording it is.
  const player = useSleevePlayer();
  if (!tracks.length) return null;
  const hasSourcePaths = tracks.some((row) => row.source_path);
  const canListen = tracks.some((row) => listenable(reviewId, row));
  return (
    <div className="review-listen mt-3">
      {canListen ? <SleeveNowPlaying playback={player.playback} /> : null}
      {canListen ? player.audio : null}
      <div className="max-h-48 overflow-auto rounded border border-graphite-700">
        <table className="min-w-full text-xs">
          <thead>
            <tr className="border-b border-graphite-700 bg-graphite-850">
              {canListen ? <th className="w-0 pl-1.5 pr-1 py-1.5"><span className="sr-only">Listen</span></th> : null}
              <th className="px-2 py-1.5 text-left font-semibold text-muted">#</th>
              <th className="px-2 py-1.5 text-left font-semibold text-muted">Local Title</th>
              <th className="px-2 py-1.5 text-left font-semibold text-muted">MB Title</th>
              {hasSourcePaths ? <th className="px-2 py-1.5 text-left font-semibold text-muted">File</th> : null}
              <th className="px-2 py-1.5 text-left font-semibold text-muted">Status</th>
            </tr>
          </thead>
          <tbody>
            {tracks.map((row) => {
              const key = `${reviewId}#${row.source_index}`;
              const title = row.local_title || fileBasename(row.source_path || '') || `track ${row.num}`;
              return (
              <tr
                key={`${row.num}-${row.mb_title}`}
                className={`border-b border-graphite-800 last:border-b-0${listenable(reviewId, row) && player.playback.trackId === key ? ' is-current' : ''}`}
              >
                {canListen ? (
                  <td className="py-1 pl-1.5 pr-1">
                    {listenable(reviewId, row) ? (
                      <SleevePlayButton
                        missing={false}
                        playable
                        playback={player.playback}
                        src={pendingAudioUrl(reviewId as string, row.source_index)}
                        title={title}
                        track={{ id: key }}
                        onToggle={player.toggle}
                      />
                    ) : <span aria-hidden="true" className="sleeve-play-spacer" />}
                  </td>
                ) : null}
                <td className="px-2 py-1 text-muted">{row.num}</td>
                <td className="max-w-[12rem] truncate px-2 py-1 text-graphite-200" title={row.local_title}>
                  {row.local_title || <span className="text-muted">—</span>}
                </td>
                <td className="max-w-[12rem] truncate px-2 py-1 text-graphite-200" title={row.mb_title}>
                  {row.mb_title || <span className="text-muted">—</span>}
                </td>
                {hasSourcePaths ? (
                  <td className="max-w-[10rem] truncate px-2 py-1 font-mono text-muted" title={row.source_path}>
                    {row.source_path ? fileBasename(row.source_path) : <span className="text-graphite-300">—</span>}
                  </td>
                ) : null}
                <td className={`px-2 py-1 font-medium ${TRACK_STATUS_COLORS[row.status]}`}>
                  {TRACK_STATUS_LABELS[row.status]}
                </td>
              </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function shortPath(path: string): string {
  if (!path) return '';
  if (path.length <= 86) return path;
  return `…${path.slice(-83)}`;
}

function TargetPathPreviewPanel({ state }: { state?: TargetPreviewState }) {
  if (!state || state.status === 'idle') return null;
  if (state.status === 'loading') {
    return (
      <div className="mt-3 rounded border border-graphite-700 bg-graphite-850 px-3 py-2 text-xs text-muted">
        Target path preview loading…
      </div>
    );
  }
  if (state.status === 'error') {
    return (
      <div className="mt-3 rounded border border-rose-500/30 bg-rose-950/40 px-3 py-2 text-xs text-rose-200">
        <div className="font-semibold">Target path preview failed</div>
        <div className="mt-0.5">{state.error || 'Preview unavailable.'}</div>
      </div>
    );
  }
  const preview = state.preview;
  if (!preview) return null;
  const blocked = !preview.safe;
  const existingFolder = Boolean(preview.existing_folder_reuse);
  const cleanupRequired = blocked && preview.next_action === 'verify_or_cleanup_unmatched';
  const borderClass = blocked
    ? cleanupRequired
      ? 'border-amber-500/30 bg-amber-950/40 text-amber-200'
      : 'border-rose-500/30 bg-rose-950/40 text-rose-200'
    : existingFolder
      ? 'border-sky-500/30 bg-sky-950/40 text-sky-200'
      : 'border-emerald-500/30 bg-emerald-950/40 text-emerald-200';
  const badgeClass = blocked
    ? cleanupRequired
      ? 'bg-amber-900/50 text-amber-200'
      : 'bg-rose-900/50 text-rose-200'
    : existingFolder
      ? 'bg-sky-900/50 text-sky-200'
      : 'bg-emerald-900/50 text-emerald-200';
  const badgeLabel = cleanupRequired ? 'Needs cleanup' : blocked ? 'Blocked' : existingFolder ? 'Existing folder' : 'Safe';
  const importCount = preview.tracks_to_import_count ?? preview.track_count;
  const missingCount = preview.missing_album_track_count ?? 0;
  const unmatchedCount = preview.unmatched_extra_count ?? 0;
  const conflictCount = preview.real_conflict_count ?? preview.conflict_count;
  return (
    <div className={`mt-3 rounded border px-3 py-2 text-xs ${borderClass}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="font-semibold">Target preview</div>
        <span className={`rounded px-2 py-0.5 font-semibold ${badgeClass}`}>{badgeLabel}</span>
      </div>
      <div className="mt-2 grid grid-cols-2 gap-2 text-graphite-200 md:grid-cols-4">
        <div>
          <div className="text-xs text-muted">Import</div>
          <div className="font-semibold">{importCount}</div>
        </div>
        <div>
          <div className="text-xs text-muted">Missing</div>
          <div className="font-semibold">{missingCount}</div>
        </div>
        <div>
          <div className="text-xs text-muted">Left in review</div>
          <div className="font-semibold">{unmatchedCount}</div>
        </div>
        <div>
          <div className="text-xs text-muted">Conflicts</div>
          <div className="font-semibold">{conflictCount}</div>
        </div>
      </div>
      {blocked ? (
        <div className={cleanupRequired ? 'mt-2 text-amber-200' : 'mt-2 text-rose-200'}>
          {cleanupRequired ? (
            <div className="font-medium">No verified tracks are selected after automatic verification. Use guarded cleanup for the unmatched source file or choose another match.</div>
          ) : null}
          <ul className="mt-1 list-disc space-y-1 pl-4">
            {(preview.blocked_reasons || ['Target path preview is blocked.']).map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        </div>
      ) : existingFolder ? (
        <div className="mt-2 font-medium text-sky-200">
          Existing album folder found. Verified tracks will be imported into it.
        </div>
      ) : (
        <div className="mt-2 font-medium text-emerald-200">Target path preview passed.</div>
      )}
      {preview.warnings?.length ? (
        <ul className="mt-2 list-disc space-y-1 pl-4 text-amber-200">
          {preview.warnings.map((warning) => (
            <li key={warning}>{warning}</li>
          ))}
        </ul>
      ) : null}
      <Disclosure>
        <DisclosureButton className="mt-2 text-xs font-medium text-graphite-200 underline decoration-zinc-400 underline-offset-2 hover:text-graphite-50">
          Show target details
        </DisclosureButton>
        <DisclosurePanel>
          <div className="mt-2 grid gap-1 text-graphite-200 md:grid-cols-2">
            <div>
              <span className="font-medium">Final album folder:</span>{' '}
              {preview.destination_source === 'beets'
                ? preview.album_folder
                : 'chosen by Beets at import (it could not be computed ahead of time)'}
            </div>
            <div><span className="font-medium">Release Group ID:</span> <span className="font-mono">{preview.release_group_id || 'missing'}</span></div>
            <div><span className="font-medium">Target folder exists:</span> {preview.destination_source === 'unavailable' ? 'unknown' : preview.target_folder_exists ? 'yes' : 'no'}</div>
            <div><span className="font-medium">Tracks to import:</span> {importCount}</div>
            <div><span className="font-medium">Unmatched left behind:</span> {unmatchedCount}</div>
            {preview.rejected_cleanup_count ? (
              <div><span className="font-medium">Rejected cleanup:</span> {preview.rejected_cleanup_count}</div>
            ) : null}
            {preview.cleanup_required_count ? (
              <div><span className="font-medium">Cleanup candidates:</span> {preview.cleanup_required_count}</div>
            ) : null}
            <div><span className="font-medium">Missing album tracks:</span> {missingCount}</div>
            <div><span className="font-medium">Real conflicts:</span> {conflictCount}</div>
            {preview.already_imported_count ? (
              <div><span className="font-medium">Already imported:</span> {preview.already_imported_count}</div>
            ) : null}
            <div><span className="font-medium">Placeholder warnings:</span> {preview.placeholder_warning_count}</div>
            <div><span className="font-medium">Release-ID path warnings:</span> {preview.release_id_path_warning_count}</div>
          </div>
          {preview.destination_source === 'beets' && preview.album_path ? (
            <div className="mt-2 truncate font-mono text-xs text-muted" title={preview.album_path}>
              {preview.album_path}
            </div>
          ) : null}
          {preview.tracks?.length ? (
            <Disclosure>
              <DisclosureButton className="mt-2 text-xs font-medium text-graphite-200 underline decoration-zinc-400 underline-offset-2 hover:text-graphite-50">
                Track target paths ({preview.tracks.length})
              </DisclosureButton>
              <DisclosurePanel>
                <div className="mt-2 max-h-72 overflow-auto rounded border border-graphite-700 bg-graphite-900">
                  <table className="min-w-full text-xs">
                    <thead>
                      <tr className="border-b border-graphite-700 bg-graphite-850 text-left text-muted">
                        <th className="px-2 py-1 font-semibold">#</th>
                        <th className="px-2 py-1 font-semibold">Current source</th>
                        <th className="px-2 py-1 font-semibold">Proposed target</th>
                        <th className="px-2 py-1 font-semibold">Status</th>
                      </tr>
                    </thead>
                    <tbody>
                      {preview.tracks.map((track) => (
                        <tr key={`${track.track}-${track.target_path}`} className="border-b border-graphite-800 last:border-b-0">
                          <td className="px-2 py-1 text-muted">{track.track}</td>
                          <td className="max-w-[15rem] px-2 py-1 font-mono text-muted" title={track.source_path}>
                            {track.source_path ? shortPath(track.source_path) : <span className="text-muted">missing source</span>}
                          </td>
                          <td className="max-w-[18rem] px-2 py-1 font-mono text-graphite-200" title={track.target_path}>
                            {track.target_path ? shortPath(track.target_path) : <span className="text-muted">chosen by Beets</span>}
                          </td>
                          <td className={`px-2 py-1 font-medium ${
                            track.target_conflict || track.unresolved_placeholder || track.uses_release_id_in_path
                              ? 'text-rose-300'
                              : track.already_imported
                                ? 'text-sky-400'
                                : track.status === 'extra'
                                  ? 'text-amber-400'
                                  : 'text-emerald-300'
                          }`}>
                            {track.already_imported
                              ? 'already imported'
                              : track.target_conflict
                                ? 'target exists'
                                : track.unresolved_placeholder
                                  ? 'placeholder'
                                  : track.uses_release_id_in_path
                                    ? 'uses release ID'
                                    : track.status === 'extra'
                                      ? 'extra (left behind)'
                                      : track.status}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </DisclosurePanel>
            </Disclosure>
          ) : null}
        </DisclosurePanel>
      </Disclosure>
    </div>
  );
}

export function CandidateCarousel({
  candidates,
  selectedMbid,
  selectedLabel = 'Selected',
  folder,
  reviewId,
  onUseCandidate,
  onSelectMatch,
  identityRejection,
  targetPreviewHold: previewHold = null,
}: {
  candidates: ReviewCandidate[];
  /** The Review row's id: lets its downloaded files be played from the track comparison. */
  reviewId?: string;
  selectedMbid?: string;
  /** Chip for the candidate that matches selectedMbid: "AI pick" only when
   * AI ranking actually produced that selection. */
  selectedLabel?: string;
  folder?: string;
  onUseCandidate: (mbid: string) => void;
  onSelectMatch?: (match: SelectedMatch) => void;
  /** The suggestion whose identity rejection must survive a rebuilt match. */
  identityRejection?: IdentityRejectionSource;
  /** D04: the card's target preview refused or is still pending; no "ready" chip, text or green tone. */
  targetPreviewHold?: TargetPreviewHold;
}) {
  const targetPreviewBlocked = previewHold !== null;
  const initialIndex = useMemo(() => {
    if (!selectedMbid) return 0;
    const idx = candidates.findIndex(
      (c) => sameMbid(c.mb_albumid, selectedMbid) || sameMbid(c.mb_releasegroupid, selectedMbid),
    );
    return idx >= 0 ? idx : 0;
  }, [candidates, selectedMbid]);

  const [currentIndex, setCurrentIndex] = useState(initialIndex);
  const [trackData, setTrackData] = useState<TrackData | null>(null);
  const [trackLoading, setTrackLoading] = useState(false);
  const [trackError, setTrackError] = useState('');
  const [trackAttempt, setTrackAttempt] = useState(0);
  const containerRef = useRef<HTMLDivElement>(null);
  const onUseCandidateRef = useRef(onUseCandidate);
  const onSelectMatchRef = useRef(onSelectMatch);
  const identityRejectionRef = useRef(identityRejection);

  const total = candidates.length;
  const current = candidates[currentIndex] ?? null;

  useEffect(() => {
    onUseCandidateRef.current = onUseCandidate;
    onSelectMatchRef.current = onSelectMatch;
    identityRejectionRef.current = identityRejection;
  }, [identityRejection, onSelectMatch, onUseCandidate]);

  const goTo = useCallback((index: number) => {
    const clamped = Math.max(0, Math.min(total - 1, index));
    setCurrentIndex(clamped);
    setTrackData(null);
    setTrackError('');
  }, [total]);

  useEffect(() => {
    setCurrentIndex(initialIndex);
    setTrackData(null);
    setTrackError('');
  }, [initialIndex]);

  // REV-16: arrow keys act only while focus is inside this carousel, never window-wide.
  const handleCarouselKeyDown = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    if (isEditableTarget(e.target) || hasModifierKey(e)) return;
    if (e.key === 'ArrowLeft') { e.preventDefault(); goTo(currentIndex - 1); }
    if (e.key === 'ArrowRight') { e.preventDefault(); goTo(currentIndex + 1); }
  };

  useEffect(() => {
    const mbid = current?.mb_albumid;
    if (!mbid) { setTrackData(null); return; }
    let active = true;
    setTrackLoading(true);
    setTrackData(null);
    setTrackError('');
    const pendingMatch = buildCandidateSelectedMatch(current, null, 'not_run', '', identityRejectionRef.current);
    if (pendingMatch.release_group_id) {
      onUseCandidateRef.current(pendingMatch.release_group_id);
      onSelectMatchRef.current?.(pendingMatch);
    }
    const params = new URLSearchParams();
    if (folder) params.set('folder', folder);
    const selectedRgid = current.mb_releasegroupid || pendingMatch.release_group_id;
    if (selectedRgid) params.set('release_group_id', selectedRgid);
    const qs = params.size ? `?${params.toString()}` : '';
    apiGet<TrackData & { ok: boolean }>
      (`/api/candidates/${mbid}/tracks${qs}`, { signal: AbortSignal.timeout(TRACK_COMPARISON_TIMEOUT_MS) })
      .then((data) => {
        if (!active) return;
        if (data.ok) {
          setTrackData(data);
          const selected = buildCandidateSelectedMatch(current, data, undefined, '', identityRejectionRef.current);
          if (selected.release_group_id) {
            onUseCandidateRef.current(selected.release_group_id);
          }
          onSelectMatchRef.current?.(selected);
        } else {
          // An ok:false answer used to leave the card on "preflight not run" /
          // "Import blocked until the visible candidate track comparison
          // finishes" forever, with no visible way out. Surface it as a failed
          // comparison so the card says why and what to do next.
          const message = (data as { error?: string }).error || 'The candidate track comparison returned no result.';
          setTrackError(message);
          onSelectMatchRef.current?.(buildCandidateSelectedMatch(current, null, 'failed', `Track comparison failed: ${message}`, identityRejectionRef.current));
        }
      })
      .catch((err) => {
        if (!active) return;
        const message = (err as { category?: string } | null)?.category === 'timeout'
          ? TRACK_COMPARISON_TIMEOUT_MESSAGE
          : plainRequestError(err, 'Loading the candidate tracklist');
        setTrackError(message);
        onSelectMatchRef.current?.(buildCandidateSelectedMatch(current, null, 'failed', `Track comparison failed: ${message}`, identityRejectionRef.current));
      })
      .finally(() => {
        if (active) setTrackLoading(false);
      });
    return () => { active = false; };
  }, [current, current?.mb_albumid, folder, trackAttempt]);

  if (!candidates.length || !current) return null;

  const mbid = current.mb_albumid ?? '';
  const rgid = current.mb_releasegroupid || trackData?.mb_releasegroupid || '';
  const rgUrl = current.mb_releasegroupurl ?? musicBrainzReleaseGroupUrl(rgid);
  const mbUrl = current.mb_url || musicBrainzUrl(mbid);
  const score = scoreValue(current);
  const normalizedScore = normalizedScoreValue(score);
  const isSelected = sameMbid(mbid, selectedMbid) || sameMbid(rgid, selectedMbid);

  const matchSummary = trackData
    ? `${trackData.matched_count}${trackData.fuzzy_count ? ` + ${trackData.fuzzy_count} fuzzy` : ''} / ${trackData.mb_track_count} tracks matched`
    : current.tracks
      ? `${current.tracks} tracks`
      : '';
  const visibleMatch = buildCandidateSelectedMatch(current, trackData, undefined, '', identityRejection);
  const visibleConfidence = rgid
    ? visibleMatch.confidence_level
    : 'blocked';

  return (
    <div
      ref={containerRef}
      role="group"
      aria-label="Candidate matches (Left/Right arrow keys switch matches)"
      tabIndex={-1}
      onKeyDown={handleCarouselKeyDown}
      className="mt-3 rounded border border-graphite-700 bg-graphite-900"
    >
      <div className="flex items-center gap-2 border-b border-graphite-700 px-3 py-1.5">
        <button
          aria-label="Previous match"
          className="flex h-8 w-8 items-center justify-center rounded text-lg font-bold text-muted transition-colors hover:bg-graphite-800 disabled:cursor-not-allowed disabled:opacity-30"
          disabled={currentIndex === 0}
          onClick={() => goTo(currentIndex - 1)}
        >
          ←
        </button>
        <span className="flex-1 text-center text-xs font-semibold text-muted">
          Match {currentIndex + 1} of {total}
        </span>
        <button
          aria-label="Next match"
          className="flex h-8 w-8 items-center justify-center rounded text-lg font-bold text-muted transition-colors hover:bg-graphite-800 disabled:cursor-not-allowed disabled:opacity-30"
          disabled={currentIndex === total - 1}
          onClick={() => goTo(currentIndex + 1)}
        >
          →
        </button>
      </div>

      <div className="px-4 py-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className={`text-sm font-semibold ${scoreClass(score)}`}>{formatScore(score)}</span>
              <Chip
                size="small"
                color={confidenceChipColor(visibleConfidence)}
                label={normalizedScore !== null && visibleConfidence !== 'unverified'
                  ? `${confidenceLabel(visibleConfidence)} (${formatPercent(normalizedScore)})`
                  : confidenceLabel(visibleConfidence)}
              />
              {visibleMatch.auto_fix_eligible && visibleMatch.identity_validated === true && !targetPreviewBlocked ? (
                <Chip
                  size="small"
                  color="success"
                  label={visibleMatch.is_partial_import ? 'Partial auto-import ready' : 'Auto-import eligible'}
                />
              ) : null}
              {isSelected ? <Chip size="small" color="primary" label={selectedLabel} /> : null}
              {current.is_current ? <Chip size="small" color="success" label="current" /> : null}
              {current.is_vinyl ? <Chip size="small" color="warning" label="vinyl" /> : null}
            </div>
            <h3 className="mt-1 text-sm font-semibold text-graphite-50">{candidateName(current)}</h3>
            <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted">
              {candidateMeta(current).map((part) => (
                <span key={part}>{part}</span>
              ))}
            </div>
            {rgid ? (
              <div className="mt-1.5 flex flex-wrap items-center gap-2">
                <MbidLink entity="release-group" id={rgid} status="suggested" label="Release group" />
                {current.release_group_primary_type ? (
                  <span className="rounded bg-graphite-800 px-1 py-0.5 text-xs text-muted">{current.release_group_primary_type}</span>
                ) : null}
              </div>
            ) : mbid ? (
              <div className="mt-1.5">
                <MbidLink entity="release" id={mbid} status="suggested" label="Release" />
              </div>
            ) : null}
            {matchSummary ? (
              <div className="mt-1 text-xs font-medium text-muted">{matchSummary}</div>
            ) : null}
            {visibleMatch.auto_fix_reason ? (
              <div className={`mt-2 rounded border px-2 py-1 text-xs ${
                visibleMatch.auto_fix_eligible && !targetPreviewBlocked
                  ? 'border-emerald-500/30 bg-emerald-950/40 text-emerald-200'
                  : 'border-graphite-700 bg-graphite-850 text-muted'
              }`}>
                {targetPreviewBlocked && visibleMatch.is_importable ? targetPreviewHoldText(previewHold) : visibleMatch.auto_fix_reason}
              </div>
            ) : null}
            {current.acoustid_hits || current.acoustid_release_hits ? (
              <span className="mt-1 inline-block rounded border border-sky-500/30 bg-sky-950/40 px-2 py-0.5 text-xs text-sky-300">
                {current.acoustid_hits || current.acoustid_release_hits} AcoustID hit(s)
              </span>
            ) : null}
          </div>

          <div className="flex shrink-0 flex-col items-end gap-2">
            {rgUrl ? (
              <Button size="small" variant="text" href={rgUrl} target="_blank" rel="noreferrer">
                Release Group
              </Button>
            ) : mbUrl ? (
              <Button size="small" variant="text" href={mbUrl} target="_blank" rel="noreferrer">
                Representative Release
              </Button>
            ) : null}
            {(() => {
              const matchRatio = trackData ? trackData.matched_count / (trackData.mb_track_count || 1) : null;
              const trackPreflightOk: boolean | null = matchRatio !== null ? matchRatio >= 0.60 : null;
              const trackPreflightFails = trackPreflightOk === false;
              const matchDesc = trackData
                ? `${trackData.matched_count}/${trackData.mb_track_count} tracks matched`
                : null;

              if (rgid) {
                if (trackPreflightFails) {
                  return (
                    <div className="flex flex-col gap-1.5 items-end">
                      <Button
                        size="small"
                        variant="outlined"
                        color="primary"
                        title="Save this Release Group ID to the field without importing. Clears the preflight block so you can choose when to import."
                        onClick={() => {
                          onUseCandidate(rgid);
                          onSelectMatch?.({
                            ...buildCandidateSelectedMatch(current, trackData, 'stale', 'Release Group ID saved; preflight must pass before import.', identityRejection),
                            preflight_status: 'stale',
                            preflight_ok: null,
                            is_importable: false,
                            auto_fix_eligible: false,
                            auto_fix_requires_review: false,
                            auto_fix_reason: 'Auto-fix blocked until preflight is refreshed for this selected candidate.',
                            source: 'manual',
                          });
                        }}
                      >
                        Save ID only
                      </Button>
                      <Button
                        size="small"
                        variant="outlined"
                        color="warning"
                        disabled
                        title={matchDesc ? `Import blocked: ${matchDesc} matched (need ≥60%)` : 'Import blocked: preflight failed'}
                      >
                        Import blocked
                      </Button>
                    </div>
                  );
                }
                return (
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    onClick={() => {
                      onUseCandidate(rgid);
                      onSelectMatch?.(buildCandidateSelectedMatch(current, trackData, undefined, '', identityRejection));
                    }}
                  >
                    Use This Match
                  </Button>
                );
              }
              if (mbid) {
                return (
                  <Button size="small" variant="outlined" color="warning" disabled
                    title="No release-group ID — cannot use as canonical match">
                    Use This Match
                  </Button>
                );
              }
              return null;
            })()}
          </div>
        </div>

        {trackLoading ? (
          <div className="mt-3 text-xs text-muted">Loading track comparison…</div>
        ) : trackError ? (
          <div className="mt-3 flex items-center gap-2 text-xs text-rose-400">
            <span>Track fetch failed: {trackError}</span>
            <Button size="small" variant="outlined" onClick={() => setTrackAttempt((n) => n + 1)}>Retry</Button>
          </div>
        ) : trackData ? (
          <Disclosure>
            {trackData.partial ? (
              <div className="mt-3 text-xs text-amber-300">
                Time limit reached: not every edition or fingerprint was checked.{' '}
                <button type="button" className="underline" onClick={() => setTrackAttempt((n) => n + 1)}>Check again</button>
              </div>
            ) : null}
            <DisclosureButton className="mt-3 text-xs font-medium text-graphite-200 underline decoration-zinc-400 underline-offset-2 hover:text-graphite-50">
              Track matches ({trackData.matched_count}/{trackData.mb_track_count})
            </DisclosureButton>
            <DisclosurePanel>
              <TrackComparisonTable tracks={trackData.comparison} reviewId={reviewId} />
            </DisclosurePanel>
          </Disclosure>
        ) : null}
      </div>
    </div>
  );
}

const NO_MB_MATCH_MESSAGE = 'No MusicBrainz match was found. Enter a MusicBrainz ID by hand, or run Find Match again later.';

/** Only a discogs.com page is linked; any other URL is not shown. */
function discogsHref(url?: string): string {
  try {
    const parsed = new URL(url || '');
    return parsed.protocol === 'https:' && parsed.hostname === 'www.discogs.com' ? parsed.href : '';
  } catch {
    return '';
  }
}

/** Fixed wording for a Discogs fallback; the server's reason text is not shown. */
function DiscogsHint({ candidate }: { candidate: NonNullable<AiSuggestion['discogs_candidate']> }) {
  const name = [candidate.artist, candidate.album].filter(Boolean).join(' – ');
  const href = discogsHref(candidate.discogs_url);
  return (
    <p className="mt-1 text-sm text-graphite-200">
      {`MusicBrainz has no match, but Discogs lists a possible one${name ? `: ${name}` : ''}. Consider adding it to MusicBrainz.`}
      {href ? <> <a href={href} target="_blank" rel="noopener noreferrer" className="underline">Open on Discogs</a></> : null}
    </p>
  );
}

/** One sentence for a failed preflight: what blocked the import, the count it refers to, and the
 * next safe step. It only words the backend's own fields (`error`, `tracklist_ok`,
 * `matching_decision`); it never decides importability. */
export function preflightBlockedVerdict(preflight: ReviewPreflight): string {
  const matched = preflight.matches ?? 0;
  const expected = preflight.expected ?? 0;
  const counted = `${matched} of ${expected} release track${expected === 1 ? '' : 's'} matched`;
  const error = (preflight.error || '').trim();
  if (error) {
    return `Import blocked: the check could not finish (${error.replace(/[.\s]+$/, '')}). Run Find Match again, or enter a MusicBrainz ID by hand.`;
  }
  if (preflight.tracklist_ok === true) {
    const why = (preflight.matching_decision?.explanation || '').trim().replace(/[.\s]+$/, '');
    return `Import blocked: the tracklist passed (${counted}), but the album identity is not confirmed${why ? `: ${why}` : ''}. Check the track evidence below, then confirm the match by hand or choose another candidate.`;
  }
  if (preflight.tracklist_ok === false && preflight.min_required) {
    return `Import blocked: only ${counted}; at least ${preflight.min_required} must match. Check that the folder holds this album, or choose another candidate.`;
  }
  return `Import blocked: ${counted}. Check the track evidence below, or choose another candidate.`;
}

function AiSuggestionPanel({
  response,
  folder,
  reviewId,
  onUseCandidate,
  onSelectMatch,
  targetPreviewHold: previewHold = null,
}: {
  response?: AiSuggestResponse;
  folder?: string;
  reviewId?: string;
  onUseCandidate: (mbid: string) => void;
  onSelectMatch?: (match: SelectedMatch) => void;
  targetPreviewHold?: TargetPreviewHold;
}) {
  if (!response) return null;
  const suggestion = response.suggestion;
  const candidates = response.mb_candidates ?? [];
  const evidence = response.evidence ?? suggestion?.review_evidence;

  if (!suggestion && !candidates.length) return null;
  const hasSuggestedRelease = Boolean(suggestion?.mb_albumid || suggestion?.mb_valid);
  const suggestionPreflightOk = suggestion?.preflight?.ok;
  const suggestionPreflightFailed = suggestionPreflightOk === false;
  const hasRgid = Boolean(suggestion?.mb_releasegroupid);
  // AI produced the pick only when the backend says AI ranking was used.
  const aiUsed = (suggestion?.ai_available ?? response.ai_available) === true;

  return (
    <div className="mt-3 rounded border border-brass-700/50 bg-brass-950/40 p-3">
      {suggestion ? (
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className={`text-xs font-semibold ${confidenceClass(suggestion.confidence)}`}>
              {hasSuggestedRelease
                ? `${aiUsed ? 'AI' : 'Match'} ${suggestion.confidence || 'unknown'}`
                : 'No MB candidate'}
            </span>
            {hasRgid && suggestion.mb_valid
              ? <Chip size="small" color="success" label="Valid Release Group ID" />
              : suggestion.mb_valid
              ? <Chip size="small" color="info" label="Valid MB release" />
              : null}
            {suggestionPreflightFailed ? (
              <>
                <Chip size="small" color="error" label="Preflight failed" />
                <Chip size="small" color="error" label="Not importable" />
              </>
            ) : suggestionPreflightOk === true ? (
              <Chip size="small" color="success" label="Preflight passed" />
            ) : null}
          </div>
          {suggestionPreflightFailed && suggestion.preflight ? (
            <p className="mt-1 max-w-prose text-xs font-medium text-pretty text-rose-300">
              {preflightBlockedVerdict(suggestion.preflight)}
            </p>
          ) : null}
          {/* During a MusicBrainz outage "no match" is unproven: no Discogs hint. */}
          {!hasSuggestedRelease && suggestion.discogs_candidate && !response.musicbrainz_unavailable
            ? <DiscogsHint candidate={suggestion.discogs_candidate} />
            : null}
          <EvidenceSummary evidence={evidence} />
        </div>
      ) : null}

      {candidates.length ? (
        <CandidateCarousel
          candidates={candidates}
          folder={folder}
          reviewId={reviewId}
          selectedMbid={suggestion?.mb_releasegroupid || suggestion?.mb_albumid}
          selectedLabel={aiUsed ? 'AI pick' : 'Selected'}
          onUseCandidate={onUseCandidate}
          onSelectMatch={onSelectMatch}
          identityRejection={suggestion}
          targetPreviewHold={previewHold}
        />
      ) : null}
    </div>
  );
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** `canRestart`: the server is known not to be running this start (no answer
 * came back, or the job ended without a confirmable result), so the user may
 * start again after checking Jobs. */
export type AddMbidsState = { status: 'idle' | 'running' | 'done' | 'error' | 'waiting'; message: string; jobId: string; canRestart?: boolean };
const ADD_MBIDS_IDLE: AddMbidsState = { status: 'idle', message: '', jobId: '' };
const ADD_MBIDS_CANCELLED = 'The job was cancelled. Nothing more will change; Apply MBIDs to try again.';
const ADD_MBIDS_STILL_RUNNING = 'Still running. Open the job to follow it, or close this and open it again later to see how it ended.';
const ADD_MBIDS_UNCONFIRMED = 'The job ended without a result the server can confirm. Open the job and check the album; if nothing changed, start again.';

/** A start that is in flight or whose outcome is open: reopening the dialog
 * must show it, never a fresh Apply. */
function addMbidsPending(state?: AddMbidsState): boolean {
  return state?.status === 'running' || state?.status === 'waiting';
}

function AddMbidsDialog({
  albumId,
  albumTitle,
  state,
  onState,
  onClose,
  onSuccess,
}: {
  albumId: number;
  albumTitle: string;
  /** Kept by the page per album, so it outlives this dialog. */
  state?: AddMbidsState;
  onState: (albumId: number, patch: Partial<AddMbidsState>) => void;
  onClose: () => void;
  onSuccess: () => void;
}) {
  const [artistId, setArtistId] = useState('');
  const [rgId, setRgId] = useState('');
  const [releaseId, setReleaseId] = useState('');
  const { status, message, jobId } = state ?? ADD_MBIDS_IDLE;
  const setStatus = (value: AddMbidsState['status']) => onState(albumId, { status: value });
  const setMessage = (value: string) => onState(albumId, { message: value });
  const setJobId = (value: string) => onState(albumId, { jobId: value });

  const valid = UUID_RE.test(artistId.trim()) && UUID_RE.test(rgId.trim()) &&
    (releaseId.trim() === '' || UUID_RE.test(releaseId.trim()));

  // Polling stops when the dialog closes; on reopen, ask the job once how it
  // ended so a finished job never leaves the album locked.
  // The answer applies only while this dialog is open and the album still
  // waits on that same job: a newer start (or a closed dialog) owns it then.
  const reopenedWaitingJob = useRef(status === 'waiting' ? jobId : '');
  const latestState = useRef(state);
  latestState.current = state;
  useEffect(() => {
    const id = reopenedWaitingJob.current;
    if (!id) return;
    let alive = true;
    const owns = () => alive && latestState.current?.status === 'waiting' && latestState.current.jobId === id;
    getJob(id).then((job) => {
      if (!owns()) return;
      if (job.status === 'running') onState(albumId, { message: ADD_MBIDS_STILL_RUNNING, canRestart: false });
      else if (job.status === 'success') { onState(albumId, { status: 'done', message: 'MBIDs applied and album moved.' }); onSuccess(); }
      else if (job.status === 'failed') onState(albumId, { status: 'error', message: JOB_FAILED_MESSAGE });
      else if (job.status === 'cancelled') onState(albumId, { status: 'error', message: ADD_MBIDS_CANCELLED });
      else onState(albumId, { message: ADD_MBIDS_UNCONFIRMED, canRestart: true });
    }).catch(() => { /* Still unknown: keep waiting, Open job stays offered. */ });
    return () => { alive = false; };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps -- once per reopen

  const handleSubmit = async () => {
    if (!valid || addMbidsPending(state)) return;
    onState(albumId, { canRestart: false });
    setStatus('running');
    setMessage('');
    setJobId('');
    let started: { job_id: string } | undefined;
    try {
      started = await albumAddMbids(albumId, {
        mb_albumartistid: artistId.trim().toLowerCase(),
        mb_releasegroupid: rgId.trim().toLowerCase(),
        mb_albumid: releaseId.trim().toLowerCase() || undefined,
      });
      if (!started.job_id) {
        // Accepted but no job to follow: never poll an empty id.
        onState(albumId, {
          status: 'waiting',
          message: 'The server accepted the request but returned no job, so the job may have started. Open Jobs to check; if it is not there, start again.',
          canRestart: true,
        });
        return;
      }
      setJobId(started.job_id);
      for (let i = 0; i < 30; i++) {
        await wait(2000);
        const job = await getJob(started.job_id);
        if (job.status === 'running') continue;
        if (job.status === 'success') { setStatus('done'); setMessage('MBIDs applied and album moved.'); onSuccess(); return; }
        // The job log stays behind "Open job".
        if (job.status === 'failed') { setStatus('error'); setMessage(JOB_FAILED_MESSAGE); return; }
        if (job.status === 'cancelled') { setStatus('error'); setMessage(ADD_MBIDS_CANCELLED); return; }
        onState(albumId, { status: 'waiting', message: ADD_MBIDS_UNCONFIRMED, canRestart: true });
        return;
      }
      setStatus('waiting');
      setMessage(ADD_MBIDS_STILL_RUNNING);
    } catch (e: unknown) {
      if (started) {
        setStatus('waiting');
        setMessage(sentences('The job started.', plainRequestError(e, 'Following the job'), 'Open the job to see how it ends, or close this and open it again later.'));
      } else if (startOutcomeUnknown(e)) {
        // No answer: the job may have started. A second start needs the user
        // to say they checked Jobs first.
        onState(albumId, {
          status: 'waiting',
          message: 'No answer came back, so the job may have started. Open Jobs to check; if it is not there, start again.',
          canRestart: true,
        });
      } else {
        setStatus('error');
        setMessage(plainRequestError(e, 'Adding the MusicBrainz IDs'));
      }
    }
  };

  return (
    // Escape or a backdrop click cannot close it while the start is in flight.
    <Dialog open onClose={() => { if (status !== 'running') onClose(); }}>
      <DialogBackdrop className="fixed inset-0 bg-black/40" />
      <div className="fixed inset-0 flex items-center justify-center p-4">
        <DialogPanel className="w-full max-w-md rounded-xl bg-graphite-900 p-6 shadow-xl">
          <DialogTitle className="mb-4 text-base font-semibold text-graphite-50">
            Add MusicBrainz IDs — {albumTitle}
          </DialogTitle>
          <div className="flex flex-col gap-3">
            <TextField
              label="Album Artist MBID (required)"
              value={artistId}
              onChange={(e) => setArtistId(e.target.value)}
              size="small"
              fullWidth
              error={artistId.trim() !== '' && !UUID_RE.test(artistId.trim())}
              helperText="mb_albumartistid — the MusicBrainz artist UUID"
              disabled={status === 'running' || status === 'done' || status === 'waiting'}
            />
            <TextField
              label="Release Group MBID (required)"
              value={rgId}
              onChange={(e) => setRgId(e.target.value)}
              size="small"
              fullWidth
              error={rgId.trim() !== '' && !UUID_RE.test(rgId.trim())}
              helperText="mb_releasegroupid — the canonical album identity UUID"
              disabled={status === 'running' || status === 'done' || status === 'waiting'}
            />
            <TextField
              label="Release MBID (optional)"
              value={releaseId}
              onChange={(e) => setReleaseId(e.target.value)}
              size="small"
              fullWidth
              error={releaseId.trim() !== '' && !UUID_RE.test(releaseId.trim())}
              helperText="mb_albumid — specific release UUID (leave blank to skip)"
              disabled={status === 'running' || status === 'done' || status === 'waiting'}
            />
          </div>
          {message ? (
            <Alert severity={status === 'error' ? 'error' : status === 'waiting' ? 'info' : 'success'} sx={{ mt: 2 }}>
              {message}
              {jobId && status !== 'done' ? (
                <> <Link to={`/jobs?job=${encodeURIComponent(jobId)}`} className="underline">Open job</Link></>
              ) : status === 'waiting' ? (
                <> <Link to="/jobs" className="underline">Open Jobs</Link></>
              ) : null}
            </Alert>
          ) : null}
          {status === 'running' ? <LinearProgress sx={{ mt: 2 }} /> : null}
          <div className="mt-4 flex justify-end gap-2">
            {/* Until a final status is seen, a second Apply could start a duplicate album change. */}
            <Button size="small" variant="text" color="inherit" onClick={onClose} disabled={status === 'running'}>
              {status === 'waiting' ? 'Close' : 'Cancel'}
            </Button>
            {status === 'waiting' && state?.canRestart ? (
              <Button size="small" variant="outlined" onClick={() => onState(albumId, { ...ADD_MBIDS_IDLE, canRestart: false })}>
                I checked Jobs — start again
              </Button>
            ) : null}
            {status === 'done' ? (
              <Button size="small" variant="contained" onClick={onClose}>Done</Button>
            ) : status === 'waiting' ? null : (
              <Button
                size="small"
                variant="contained"
                onClick={handleSubmit}
                disabled={!valid || status === 'running'}
              >
                Apply MBIDs
              </Button>
            )}
          </div>
        </DialogPanel>
      </div>
    </Dialog>
  );
}

export function ReviewCard({
  item,
  mbid,
  suggestion,
  actionState,
  selectedMatch,
  targetPreviewState,
  manualValidation,
  manualFocusToken,
  onMbidChange,
  onUseCandidate,
  onSelectMatch,
  onFocusManualEntry,
  onValidateManualId,
  addMbidsState,
  onAddMbidsState,
  onAddMbidsClosed,
  onClearManualId,
  onSuggest,
  onApply,
  onConfirmImport,
  onDismiss,
  onDeleteFolder,
  onCleanupFiles,
  importJobActive,
  suggesting,
  suggestOutcome,
}: {
  item: ReviewItem;
  mbid: string;
  suggestion?: AiSuggestResponse;
  actionState?: ActionState;
  selectedMatch?: SelectedMatch;
  targetPreviewState?: TargetPreviewState;
  manualValidation?: ManualValidationState;
  manualFocusToken: number;
  onMbidChange: (value: string) => void;
  onUseCandidate: (mbid: string) => void;
  onSelectMatch?: (match: SelectedMatch) => void;
  onFocusManualEntry: () => void;
  onValidateManualId: (overrideValue?: string) => void;
  addMbidsState?: AddMbidsState;
  onAddMbidsState: (albumId: number, patch: Partial<AddMbidsState>) => void;
  onAddMbidsClosed: (albumId: number) => void;
  onClearManualId: () => void;
  onSuggest: () => void;
  onApply: () => void;
  onConfirmImport?: () => void;
  onDismiss: () => void;
  onDeleteFolder: () => void;
  onCleanupFiles: () => void;
  importJobActive?: boolean;
  /** A Find Match request for this item is in flight. */
  suggesting?: boolean;
  /** The last Find Match outcome. Kept apart from actionState, which belongs to
   * mutations (import, remove, delete), so a Find Match result never changes a
   * mutation's status. */
  suggestOutcome?: ActionState;
}) {
  const selectedConfidence = selectedMatch ? selectedMatch.confidence_level : null;
  const selectedConfidenceScore = selectedMatch?.confidence_score ?? null;
  const selectedConfidenceText = selectedConfidence
    ? `${confidenceLabel(selectedConfidence)}${selectedConfidenceScore !== null && selectedConfidence !== 'unverified' ? ` (${formatPercent(selectedConfidenceScore)})` : ''}`
    : '';
  // Year is NOT folded into this meta line: it is shown as a distinct,
  // explicitly labelled source/edition field below so the folder's original
  // year is never conflated with the selected edition's release year.
  const meta = [
    item.artist,
    item.tracks ? `${item.tracks} track${item.tracks === 1 ? '' : 's'}` : '',
    selectedConfidenceText || (item.confidence ? `${item.confidence} confidence` : ''),
  ].filter(Boolean);
  const isRecordingReview = item.type === 'library_no_mb' && item.target_kind === 'item';
  const mbUrl = isRecordingReview
    ? item.mb_url || musicBrainzRecordingUrl(mbid || item.mb_trackid)
    : item.mb_url || musicBrainzUrl(item.mb_albumid);
  const itemReleaseGroupId = item.mb_releasegroupid || item.evidence?.preflight?.release_group || '';
  const busy = actionState?.status === 'running';
  const [addMbidsOpen, setAddMbidsOpen] = useState(false);
  const navigate = useNavigate();
  // "Use this release" from the ranked candidates panel has no onSelectMatch
  // companion (unlike the carousel and the "Use This Match" buttons), so for an
  // album target it used to only populate the manual-entry field and leave
  // Import blocked ("Select the visible MusicBrainz match first"). Compose the
  // existing handlers: adopt + clear stale (onUseCandidate) then validate the
  // chosen id on the normal manual-MBID pipeline so Import unblocks. Apply stays
  // an explicit user action — never auto-imported.
  const onUseAltCandidate = useCallback((rgid: string) => {
    onUseCandidate(rgid);
    if (typeof rgid === 'string' && rgid.trim()) {
      onValidateManualId(rgid);
      // The manual-entry + Validate/Import controls can sit far below the
      // candidate the user just clicked. Focus them so the click has a visible,
      // in-view result: the user sees "Checking MusicBrainz ID…" resolve to
      // validated and the Import action enable, instead of a greyed-out button
      // a viewport away.
      onFocusManualEntry();
    }
  }, [onUseCandidate, onValidateManualId, onFocusManualEntry]);
  const isLibraryNoMb = item.type === 'library_no_mb' && Boolean(item.album_id);
  const matchBucket = itemMatchBucket(item);
  const selectedMatchActive = Boolean(selectedMatch);
  // D04: no "ready" wording while the target preview says Blocked (or could not be built).
  // F2: an import also waits for its preview (idle or loading), so no "ready" wording then either.
  const previewHold = targetPreviewHold(
    targetPreviewState,
    item.type === 'pending_ai' && !existingAlbumId(item) && selectedMatch?.is_importable === true,
  );
  const targetPreviewBlocked = previewHold !== null;
  // #584: an unresolved artist identity is never shown as auto-import ready.
  const autoFixShown = Boolean(selectedMatch?.auto_fix_eligible && selectedMatch.identity_validated === true && !targetPreviewBlocked);
  const partialImportReady = Boolean(selectedMatch?.is_partial_import && selectedMatch.is_importable && !targetPreviewBlocked);
  const audioMismatchActive = hasAudioMismatchEvidence(item);
  const applyBlockedReason = applyBlockReason(item, mbid, selectedMatch, targetPreviewState);
  const upgradeRow = isQualityUpgrade(item.evidence);
  const upgradeReasonId = `quality-upgrade-reason-${item.id}`;
  const blockedActive = shouldShowBlockedBucket(item, mbid, selectedMatch, targetPreviewState);
  // #813: an import-like folder whose selected match the backend says a human
  // MAY confirm-and-import (manual_import_allowed) although it is not
  // AUTOMATICALLY importable (is_importable=false — e.g. a correct album whose
  // recordings are simply not in AcoustID). This is the dead-end case that used
  // to show only a disabled "Import with ID" + "Not importable" banner. Shown
  // only when the target preview is safe with zero conflicts, the Release Group
  // is a valid UUID, and there is a representative release for the import body.
  // When is_importable is true the existing auto path owns the button; when
  // both are false the item stays blocked as before.
  const importLikeItem = item.type === 'pending_ai' && !existingAlbumId(item);
  const manualConfirmPreview = targetPreviewState?.status === 'ready' ? targetPreviewState.preview : undefined;
  // A singleton-import row is one file: Import with ID takes folders only, so
  // its import actions live in SingletonReviewActions above this card.
  const singletonRow = Boolean(item.evidence?.singleton?.source_file);
  const manualConfirmEligible = Boolean(
    importLikeItem
    && selectedMatch?.manual_import_allowed === true
    && selectedMatch?.is_importable !== true
    && selectedMatch?.identity_validated !== false
    && !audioMismatchActive
    && isMusicBrainzUuid(selectedMatch?.release_group_id)
    && isMusicBrainzUuid(selectedMatch?.representative_release_id)
    && manualConfirmPreview?.safe === true
    && (manualConfirmPreview?.real_conflict_count ?? 0) === 0
    // #813 mutation-safety: the confirm path imports the whole folder
    // (selected_source_files is the matched subset). If the preview says
    // unmatched local extras would stay in review, "Every local track
    // matched this release" is a lie and the import would sweep them in.
    // Hide the control until there are no unmatched extras.
    && (manualConfirmPreview?.unmatched_extra_count ?? 0) === 0,
  );
  // ARCH-005: a refused deterministic verdict is never presented as "Ready",
  // even when the selected candidate passed its own preflight (the folder
  // verdict can refuse an importable candidate, e.g. release_lookup_failed).
  const readyVerdictRefused = pendingAiAutoImportVerdict(item) === false;
  // Label refinement (owner-confirmed, deferred from slice 1): a verdict-refused
  // folder that still HAS a candidate the matcher could not evaluate (e.g.
  // release_lookup_failed -> a provided id, or ranked alt-candidates that none
  // validated) is "Needs decision", NOT the reused "No MB candidate" wording
  // (which is only for a folder with no candidate at all). Driven from the
  // deterministic verdict, never from mb_valid. Bucket/state plumbing is
  // unchanged (still 'no_candidate'); only the human-facing label differs.
  const refusedUnevaluableCandidate = readyVerdictRefused
    && (Boolean(item.mb_albumid) || Boolean(item.mb_releasegroupid) || (item.alt_candidates?.candidates?.length ?? 0) > 0);
  // Source (folder/original) identity vs the selected edition's release year:
  // two distinct fields, never conflated. The folder-evidence guessed_year is the
  // unambiguous source year; item.year can be a suggestion-derived EDITION year
  // (AI/MB fallback stores the matched candidate's year), so it must never be the
  // first choice for the "Source year" field. The edition release year comes only
  // from the selected release candidate (selectedMatch.year).
  const sourceYear = item.evidence?.folder?.guessed_year || (item.year ? String(item.year) : '');
  const editionYear = selectedMatch?.year ? String(selectedMatch.year) : '';
  const visibleMatchBucket: MatchBucket = audioMismatchActive
    ? 'audio_mismatch'
    : blockedActive
      ? 'blocked'
      : selectedMatchActive
        ? selectedMatch?.preflight_status === 'passed' && selectedMatch.is_importable && !readyVerdictRefused && !targetPreviewBlocked
          ? 'ready'
          : selectedMatch?.preflight_status === 'failed'
            ? 'failed'
            : matchBucket
        : matchBucket;
  const matchNote = matchReviewNote(item);
  // #813 follow-up: a refused no-candidate folder stacked ~4 redundant top-of-card
  // notices — the amber decision note (below), the raw backend reason, the match
  // note, and the "Beets skipped this folder" evidence line — all restating
  // "needs decision / skipped / no valid ID". Collapse to the single decision
  // banner: fold the match-note guidance into it, drop the duplicate raw reason
  // and the beets-skip sentence here. The skip-reason codes still live in the
  // AltCandidatesPanel "Why auto-import was refused" disclosure.
  const decisionBannerShown = visibleMatchBucket === 'no_candidate' && refusedUnevaluableCandidate;
  // The raw backend reason (item.reason) is the one place the Beets skip-reason
  // code (e.g. "no_strong_match") is carried on the card — it is NOT folded into
  // auto_import.reasons, so the AltCandidatesPanel "Why auto-import was refused"
  // disclosure does not hold it. So when the decision banner takes over the top
  // of the card, the reason is not dropped: it is relocated verbatim into a
  // collapsed disclosure INSIDE that banner (decisionBannerReason below), keeping
  // every skip code reachable (hard constraint) without a fourth top-level notice.
  const wrongSourceNote = wrongSourceEvidenceNote(item);
  const staleStoredReason = selectedMatchActive && /preflight failed|failed tracklist preflight|rejected selected musicbrainz release/i.test(item.reason || '');
  const visibleReason = blockedActive || staleStoredReason || decisionBannerShown ? '' : item.reason;
  const decisionBannerReason = decisionBannerShown ? (item.reason || '') : '';
  // Folder completeness from the top candidate's stored per-track alignment
  // (backend _alt_completeness). Drives the prominent "Incomplete — N of M
  // tracks present" banner so the owner instantly sees a partial download
  // instead of only the generic no-match reason.
  const completeness = item.alt_candidates?.completeness;
  const visibleMatchNote = (selectedMatchActive && !audioMismatchActive) || decisionBannerShown ? '' : matchNote;
  const visibleBlockReason = applyBlockedReason || storedBlockedReason(item);
  // N7: a preview that has not finished is no conflict; the mirror's hint is for a refused path.
  const visibleBlockHint = previewHold === 'pending' && applyBlockedReason
    ? 'Wait for the target path preview to finish. If it does not, select the match again.'
    : applyBlockedReason
    ? blockedActionHint(applyBlockedReason)
    : storedBlockedNextAction(item) || (visibleBlockReason ? blockedActionHint(visibleBlockReason) : '');
  const queueingImport = actionState?.status === 'running' && /queueing/i.test(actionState.message || '');
  // Missing-track recovery (ARCH-030): a carrier-backed item is a recovery INTO
  // an existing album, not a new-album import. It reaches Review unverified
  // (mb_valid=false), so its lifecycle must read as "needs verification", never
  // as a green success/ready state.
  const recoveryIdentity = getRecoveryIdentity(item);
  const lifecycleLabel = recoveryIdentity
    ? 'Recovery needs verification'
    : queueingImport
    ? 'Import enqueueing'
    : item.status === 'format_policy_rejected'
      ? 'Format policy rejected'
      : item.missing_reason === 'missing_release_group'
        ? 'Needs release group'
        : item.status && item.status !== 'Pending AI'
          ? item.status.replace(/_/g, ' ')
          : typeLabels[item.type];
  const lifecycleTone = recoveryIdentity
    ? 'border-graphite-700 bg-graphite-900 text-graphite-100'
    : queueingImport
    ? 'border-sky-500/30 bg-sky-950/40 text-sky-200'
    : item.status === 'format_policy_rejected'
      ? 'border-amber-500/40 bg-amber-950/40 text-amber-200'
      : item.status === 'auto_enqueue_failed'
        ? 'border-rose-500/30 bg-rose-950/40 text-rose-200'
        : typeTones[item.type];
  const originDisplay = itemOriginLabel(item);
  const representativeRelease =
    selectedMatch?.representative_release_id &&
    selectedMatch.representative_release_id !== selectedMatch.release_group_id
      ? selectedMatch.representative_release_id
      : null;
  const selectedTrackReason = selectedMatch?.track_match_count !== null &&
    selectedMatch?.track_match_count !== undefined &&
    selectedMatch?.total_tracks !== null &&
    selectedMatch?.total_tracks !== undefined
      ? `${selectedMatch.track_match_count}/${selectedMatch.total_tracks} tracks matched.`
      : '';
  // A Blocked preview supersedes the match's own "ready" sentence (D04).
  const selectedPreflightReason = selectedMatch?.preflight_reason === selectedTrackReason
    || (targetPreviewBlocked && selectedMatch?.is_importable)
    ? ''
    : selectedMatch?.preflight_reason || '';
  const cleanupFiles = selectedCleanupSourceFiles(selectedMatch, targetPreviewState?.preview);
  const cleanupReady = cleanupFiles.length > 0 && !needsOnlyReleaseGroup(item) && !isTorrentSource(item);
  const cleanupWithheld = cleanupFiles.length > 0 && isTorrentSource(item);
  const openSubmissionPage = () => {
    const params = new URLSearchParams();
    params.set('review_item_id', item.id);
    if (item.album_id) params.set('album_id', String(item.album_id));
    if (item.first_item_id) params.set('item_id', String(item.first_item_id));
    if (item.path) params.set('path', item.path);
    navigate(`/submissions?${params.toString()}`);
  };
  const manualInputRef = useRef<HTMLInputElement>(null);
  const manualChecking = manualValidation?.status === 'checking';
  const manualValid = manualValidation?.status === 'valid';
  const manualError = manualValidation?.status === 'error';
  const manualEntityLabel = manualValidation?.entityType === 'release-group'
    ? 'Release Group'
    : manualValidation?.entityType === 'recording'
      ? 'Recording'
      : manualValidation?.entityType === 'release'
        ? 'Release'
        : 'MusicBrainz ID';
  useEffect(() => {
    if (manualFocusToken > 0) {
      manualInputRef.current?.focus();
      manualInputRef.current?.select();
    }
  }, [manualFocusToken]);

  return (
    <Card
      variant="outlined"
      sx={{
        // Bolder shelf (#611 graphite-only): the review entry reads as a single
        // walnut plank lifted off the page — a warm defined edge, a top light-catch
        // hairline and a soft floor shadow, instead of the old near-invisible cold border.
        borderRadius: 2.5,
        borderColor: 'var(--color-graphite-700)',
        boxShadow: 'inset 0 1px 0 rgba(246,240,231,0.05), 0 18px 32px -26px rgba(0,0,0,0.78)',
      }}
    >
      <CardContent>
        <div className="flex flex-col gap-5 xl:flex-row xl:items-start xl:justify-between">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1.5">
              <span className={`rounded-md border px-2.5 py-1 text-xs font-semibold ${lifecycleTone}`}>
                {lifecycleLabel}
              </span>
              {item.missing_reason === 'missing_release_group' && item.current_mb_albumid ? (
                <MbidLink entity="release" id={item.current_mb_albumid} status="suggested" label="Release ID" />
              ) : null}
              <span className={`rounded-md border px-2.5 py-1 text-xs font-semibold ${matchTones[visibleMatchBucket]}`}>
                {visibleMatchBucket === 'no_candidate' && refusedUnevaluableCandidate
                  ? 'Needs decision'
                  : matchLabels[visibleMatchBucket]}
              </span>
              <span className="rounded-md border border-sky-500/30 bg-sky-950/40 px-2.5 py-1 text-xs font-semibold text-sky-200">
                {originDisplay}
              </span>
              {selectedConfidence ? (
                <span className={`text-xs font-semibold ${confidenceClassForLevel(selectedConfidence)}`}>
                  {selectedConfidenceText}
                </span>
              ) : item.confidence ? (
                <span className={`text-xs font-semibold ${confidenceClass(item.confidence)}`}>{item.confidence}</span>
              ) : null}
              {autoFixShown ? (
                // ARCH-005: when the folder verdict refused (readyVerdictRefused),
                // the FOLDER is not auto-import ready even though this selected
                // candidate passed its own preflight. Scope the chip to the
                // candidate and drop the green "ready" tone so it does not
                // contradict the amber "Needs decision" folder badge above.
                <Chip
                  size="small"
                  color={readyVerdictRefused ? 'default' : 'success'}
                  variant={readyVerdictRefused ? 'outlined' : 'filled'}
                  label={
                    readyVerdictRefused
                      ? selectedMatch?.is_partial_import
                        ? 'Selected candidate: partial import-eligible'
                        : 'Selected candidate import-eligible'
                      : selectedMatch?.is_partial_import
                        ? 'Partial auto-import ready'
                        : 'Auto-import eligible'
                  }
                />
              ) : null}
              {selectedMatchActive && selectedMatch?.identity_validated === null ? (
                <Chip
                  size="small"
                  color="warning"
                  variant="outlined"
                  label="Artist identity unresolved"
                  title="The folder artist could not be compared with this release. Check it before importing."
                />
              ) : null}
              {selectedMatchActive && selectedMatch?.is_release_group_usable && selectedMatch.identity_validated !== false ? (
                <Chip size="small" color="success" label="Release Group ID valid" />
              ) : item.mb_valid ? (
                <Chip size="small" color="success" label="MB valid" />
              ) : null}
              {item.in_import_review ? (
                <Chip
                  size="small"
                  color="info"
                  variant="outlined"
                  label="In import review"
                  title="A folder in the Import Review queue already targets this album. Resolve it there first, or match here if you are sure."
                />
              ) : null}
              <SuggestionStaleBadge item={item} selectedMatchActive={selectedMatchActive} />
            </div>

            <h2 className="mt-3.5 truncate text-xl font-semibold tracking-tight text-graphite-50">{itemTitle(item)}</h2>
            {meta.length ? <div className="mt-1.5 text-sm text-muted">{meta.join(' · ')}</div> : null}
            {/* Source identity vs edition release year: two distinct, labelled
               fields so the folder's original year is never read as the selected
               edition's year. */}
            {(sourceYear || editionYear) ? (
              <dl className="mt-1.5 flex flex-wrap gap-x-5 gap-y-1 text-xs text-muted">
                {sourceYear ? (
                  <div className="flex gap-1.5">
                    <dt className="font-medium">Source year</dt>
                    <dd className="text-graphite-100">{sourceYear}</dd>
                  </div>
                ) : null}
                {editionYear ? (
                  <div className="flex gap-1.5">
                    <dt className="font-medium">Edition release year</dt>
                    <dd className="text-graphite-100">{editionYear}</dd>
                  </div>
                ) : null}
              </dl>
            ) : null}
            {completeness?.incomplete ? (
              // Incomplete-download banner: the single most common reason a
              // folder sits stuck in Review is that only a fraction of the
              // album's tracks were downloaded, which beets correctly refuses
              // to tag. State that plainly and up front (text, not colour
              // alone) so the generic "no confident match" reason below is not
              // the only explanation the user sees.
              <div
                data-testid="review-incomplete-banner"
                className="mt-2 rounded border border-amber-500/40 bg-amber-950/40 px-3 py-2 text-sm font-semibold text-amber-200"
              >
                {completeness.summary
                  || `Incomplete download — ${completeness.tracks_present} of ${completeness.tracks_total} tracks present`}
              </div>
            ) : completeness?.summary ? (
              // No missing tracks but a tracklist mismatch (extra local files).
              <div
                data-testid="review-mismatch-banner"
                className="mt-2 rounded border border-amber-500/30 bg-amber-950/30 px-3 py-2 text-sm text-amber-200"
              >
                {completeness.summary}
              </div>
            ) : null}
            {decisionBannerShown ? (
              <div className="mt-2 rounded border border-amber-500/30 bg-amber-950/40 px-3 py-2 text-sm text-amber-200">
                {/* The single consolidated decision line. The first sentence copy
                    is locked by ImportReviewQaDefects "defect C"; the folded
                    guidance sits beneath it so the actionable next steps survive
                    without their own separate banner. */}
                <p>
                  {item.alt_candidates?.best_verified_release_group_id
                    ? 'Needs decision: auto-import was refused. A verified candidate is below — review it before importing.'
                    : 'Needs decision: the best candidate could not be evaluated, so auto-import was refused. Pick a release below or enter a MusicBrainz ID.'}
                </p>
                {matchNote ? (
                  <p className="mt-1 text-amber-200/80">
                    {/* The non-verified decision sentence already says "enter a
                        MusicBrainz ID", so the guidance drops that clause there to
                        avoid repeating it; everything else is preserved. */}
                    {matchNote === UNRESOLVED_ID_NOTE
                      ? (item.alt_candidates?.best_verified_release_group_id ? UNRESOLVED_ID_GUIDANCE : UNRESOLVED_ID_GUIDANCE_SHORT)
                      : matchNote}
                  </p>
                ) : null}
                {/* The raw backend reason carries the Beets skip code (e.g.
                    no_strong_match), which lives nowhere else on the card.
                    Relocated here, collapsed, so it is one click away rather than
                    a fourth top-level banner — the skip code is never lost. */}
                {decisionBannerReason ? (
                  <details className="mt-1.5 text-xs text-amber-200/80">
                    <summary className="cursor-pointer rounded font-medium focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-300">
                      Why Beets skipped this folder
                    </summary>
                    <p className="mt-1">{decisionBannerReason}</p>
                  </details>
                ) : null}
              </div>
            ) : null}
            <QualityUpgradeNotice evidence={item.evidence} />

            <RecoveryReviewCard
              item={item}
              suggestion={suggestion}
              onPrimaryAction={onApply}
              busy={busy}
              // ARCH-030 C8: the carrier identity is pinned & valid, so the
              // page-level "enter/select an MBID" block never gates a recovery
              // apply; the backend re-validates in runApply.
              primaryActionDisabled={busy || upgradeRow || (!recoveryIdentity && Boolean(applyBlockedReason))}
            />

            {visibleReason ? <p className="mt-3 text-sm text-graphite-200">{visibleReason}</p> : null}
            {item.path ? <div className="mt-3 truncate font-mono text-xs text-muted">{item.path}</div> : null}
            {itemReleaseGroupId ? (
              <div className="mt-2">
                <MbidLink
                  entity="release-group"
                  id={itemReleaseGroupId}
                  // `item.mb_valid` is UUID-syntax validity only (backend
                  // ai_service), NOT a confirmed match — so it must never
                  // promote the chip to "Verified". A valid UUID still links
                  // + is copyable (MbidLink decides that from the id itself);
                  // validity governs linking, not verification. No genuine
                  // "verified" signal exists on this item today, so this stays
                  // neutral "Suggested". (Follow-up for music-identity: if
                  // mb_valid should ever carry a real verified signal, surface
                  // that as a separate field and map it here.)
                  status="suggested"
                  label="MusicBrainz Release Group ID"
                />
              </div>
            ) : null}
            {visibleMatchNote ? (
              <div className="mt-3 rounded border border-amber-500/30 bg-amber-950/40 px-3 py-2 text-sm text-amber-200">
                {visibleMatchNote}
              </div>
            ) : null}
            <MatchingSafetyPanel response={suggestion} selectedMatch={selectedMatch} />

            {/* Once a visible candidate is selected, show that candidate's state instead of stale stored evidence. */}
            {isRecordingReview ? (
              <RecordingIdEvidencePanel
                item={item}
                response={suggestion}
                mbid={mbid}
                onUseCandidate={onUseCandidate}
              />
            ) : selectedMatch ? (
              <div className="mt-3 space-y-2 text-xs text-muted">
                <div>
                  <span>Selected candidate: </span>
                  {selectedMatch.track_match_count !== null && selectedMatch.total_tracks !== null ? (
                    <strong className={
                      // A count is not a verdict: green only when this match can import (N5).
                      selectedMatch.preflight_status === 'passed' && selectedMatch.is_importable && !targetPreviewBlocked
                        ? 'text-emerald-300'
                        : 'text-graphite-100'
                    }>
                      {selectedMatch.track_match_count}/{selectedMatch.total_tracks} tracks matched
                    </strong>
                  ) : (
                    <strong className="text-amber-400">preflight {selectedMatch.preflight_status.replace('_', ' ')}</strong>
                  )}
                  {selectedPreflightReason ? (
                    <span className="ml-1 text-muted">{selectedPreflightReason}</span>
                  ) : null}
                </div>
                <div className={`rounded border px-2 py-1.5 ${
                  partialImportReady
                    ? 'border-sky-500/30 bg-sky-950/40 text-sky-200'
                    : autoFixShown && !readyVerdictRefused
                      ? 'border-emerald-500/30 bg-emerald-950/40 text-emerald-200'
                      : 'border-graphite-700 bg-graphite-850 text-muted'
                }`}>
                  {/* ARCH-005: a folder-refused verdict is never a green
                     "Auto-import eligible" summary, even when this candidate
                     passed preflight; it reads as candidate-scoped eligibility
                     so it does not contradict the "Needs decision" badge. */}
                  <div className="font-semibold">
                    {partialImportReady
                      ? 'Partial import ready'
                      : autoFixShown
                        ? readyVerdictRefused
                          ? 'Selected candidate import-eligible'
                          : 'Auto-import eligible'
                        : targetPreviewBlocked && selectedMatch.is_importable
                          ? previewHold === 'pending' ? 'Waiting for the target preview' : 'Blocked by the target preview'
                          : confidenceLabel(selectedMatch.confidence_level)}
                  </div>
                  <div className="mt-0.5">
                    {targetPreviewBlocked && selectedMatch.is_importable
                      ? targetPreviewHoldText(previewHold)
                      : selectedMatch.auto_fix_reason}
                  </div>
                  {/* No "Incomplete: N still need import" line here: outside a partial import that count is
                     release tracks minus importable rows, i.e. every track when nothing is importable, so it
                     contradicted the preflight's own "8 of 9 matched". A partial import states its count above. */}
                </div>
              </div>
            ) : (
              <EvidenceSummary item={item} hideSkipNote={decisionBannerShown} />
            )}
            {!isRecordingReview ? (
              <AltCandidatesPanel item={item} selectedRgid={mbid} onUseCandidate={onUseAltCandidate} />
            ) : null}
            {!isRecordingReview && !suggestion && (item.evidence?.top_candidates ?? []).length > 0 ? (
              <CandidateCarousel
                candidates={item.evidence?.top_candidates ?? []}
                folder={item.path}
                reviewId={item.id}
                selectedMbid={mbid}
                onUseCandidate={onUseCandidate}
                onSelectMatch={onSelectMatch}
                identityRejection={item.suggestion}
                targetPreviewHold={previewHold}
              />
            ) : null}
            {!isRecordingReview ? (
              <AiSuggestionPanel
                response={suggestion}
                folder={item.path}
                reviewId={item.id}
                onUseCandidate={onUseCandidate}
                onSelectMatch={onSelectMatch}
                targetPreviewHold={previewHold}
              />
            ) : null}
            <TargetPathPreviewPanel state={targetPreviewState} />
            {/* The Find Match outcome below already reports a provider outage
                with its next step; don't repeat it in a second notice. */}
            {suggestOutcome?.message ? null : (
              <MusicBrainzUnavailableNotice show={suggestion?.musicbrainz_unavailable} acoustidStatus={suggestion?.acoustid_status} />
            )}

            {suggestOutcome?.message ? (
              <Alert severity={actionTone(suggestOutcome)} sx={{ mt: 2 }}>
                {suggestOutcome.message}
              </Alert>
            ) : null}
            {actionState?.message ? (
              <Alert severity={actionTone(actionState)} sx={{ mt: 2 }}>
                {actionState.message}
              </Alert>
            ) : null}
          </div>

          <div className="flex w-full shrink-0 flex-col gap-2 xl:w-80">
            {mbUrl ? (
              <Button size="small" variant="outlined" href={mbUrl} target="_blank" rel="noreferrer">
                MusicBrainz
              </Button>
            ) : null}
            {item.album_id ? <Chip size="small" variant="outlined" label={`Album ${item.album_id}`} /> : null}

            <Button size="small" variant="outlined" onClick={onFocusManualEntry} disabled={busy}>
              Enter MusicBrainz ID
            </Button>
            <TextField
              inputRef={manualInputRef}
              label={item.target_kind === 'item' ? 'MusicBrainz Recording ID or URL' : 'MusicBrainz Release or Release Group ID/URL'}
              value={mbid}
              onChange={(event) => onMbidChange(event.target.value)}
              size="small"
              fullWidth
              disabled={busy}
              helperText={item.target_kind === 'item' ? 'Paste a recording UUID or recording URL.' : 'Paste a release UUID, release-group UUID, or MusicBrainz URL.'}
              slotProps={{ htmlInput: { 'data-import-review-manual-id': item.id } }}
              sx={{ '& .MuiFormHelperText-root': { color: 'text.secondary' } }}
            />
            <div className="grid grid-cols-2 gap-2">
              <Button size="small" variant="contained" onClick={() => onValidateManualId()} disabled={busy || manualChecking || !mbid.trim()}>
                {manualChecking ? 'Checking ID…' : 'Validate ID'}
              </Button>
              <Button size="small" variant="outlined" onClick={onClearManualId} disabled={busy || manualChecking || !mbid.trim()}>
                Clear Manual ID
              </Button>
            </div>
            {manualValidation?.message ? (
              <div className={`rounded border px-2 py-1.5 text-xs ${manualError ? 'border-rose-500/30 bg-rose-950/40 text-rose-200' : manualValid ? 'border-emerald-500/30 bg-emerald-950/40 text-emerald-200' : 'border-sky-500/30 bg-sky-950/40 text-sky-200'}`}>
                <div className="font-semibold">{manualValid ? `Valid ${manualEntityLabel}` : manualError ? 'MusicBrainz ID rejected' : 'Checking MusicBrainz ID'}</div>
                <div className="mt-0.5">{manualValidation.message}</div>
                {manualValidation.statusLines?.length ? (
                  <ul className="mt-1 list-disc space-y-0.5 pl-4">
                    {manualValidation.statusLines.map((line) => <li key={line}>{line}</li>)}
                  </ul>
                ) : null}
                {manualValidation.releaseGroupCandidates?.length ? (
                  <div className="mt-2">
                    <div className="font-medium">Available releases</div>
                    <ul className="mt-1 space-y-1">
                      {manualValidation.releaseGroupCandidates.slice(0, 4).map((release) => (
                        <li key={release.mb_albumid} className="flex items-center gap-2">
                          <EditionArtThumb mbid={release.mb_albumid} album={release.title} artist={item.albumartist || item.artist} />
                          <span className="min-w-0 truncate">
                            {release.title || 'Untitled'} {release.date ? `(${release.date})` : ''} · {release.country || 'unknown'} · {release.track_count} tracks
                          </span>
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}
                <div className="mt-2 flex flex-wrap gap-2">
                  {manualValidation.musicbrainzUrl ? (
                    <Button size="small" variant="outlined" href={manualValidation.musicbrainzUrl} target="_blank" rel="noreferrer">
                      Open in MusicBrainz
                    </Button>
                  ) : null}
                  {manualValid && item.target_kind !== 'item' ? (
                    <Button size="small" variant="outlined" onClick={() => onValidateManualId()} disabled={busy || manualChecking}>
                      Use This Release
                    </Button>
                  ) : null}
                  {manualValid && item.target_kind !== 'item' ? (
                    <Button size="small" variant="text" onClick={onClearManualId} disabled={busy || manualChecking}>
                      Choose Another Release
                    </Button>
                  ) : null}
                </div>
              </div>
            ) : null}

            {item.target_kind !== 'item' && representativeRelease ? (
              <div className="rounded border border-graphite-700 bg-graphite-850 px-2 py-1.5 text-xs text-muted">
                {/* A representative release id is, by construction, a release
                    (edition) id distinct from the release-group id, so it links
                    to /release/ via MbidLink — full UUID, validated, copyable,
                    status — never a bare mono string. */}
                <MbidLink entity="release" id={representativeRelease} status="suggested" label="Representative Release ID" />
                <div className="mt-0.5 text-muted">Used only for tracklist comparison or beets compatibility.</div>
              </div>
            ) : null}

            {/* #813: when the match is human-confirmable, the amber "Import
               blocked / Not importable" banner is NOT a dead end — the
               confirm panel below offers the way forward instead. */}
            {blockedActive && visibleBlockReason && !manualConfirmEligible ? (
              <div className="rounded border border-amber-500/40 bg-amber-950/40 px-2 py-1.5 text-xs text-amber-200">
                <div className="font-semibold">{isRecordingReview ? 'Attach blocked' : 'Import blocked'}</div>
                <div className="mt-0.5">{visibleBlockReason}</div>
                {visibleBlockHint ? <div className="mt-1 font-medium">Next: {visibleBlockHint}</div> : null}
                {cleanupReady ? (
                  <div className="mt-2 flex flex-wrap gap-2">
                    <Button
                      size="small"
                      variant="outlined"
                      color="warning"
                      onClick={onCleanupFiles}
                      disabled={busy}
                    >
                      Remove {cleanupFiles.length} rejected file{cleanupFiles.length === 1 ? '' : 's'}…
                    </Button>
                  </div>
                ) : cleanupWithheld ? (
                  <div className="mt-2">{TORRENT_CLEANUP_REASON}</div>
                ) : null}
              </div>
            ) : null}

            {/* #813: the explicit human-confirmed import path for a correct
               album the matcher could not AUTOMATICALLY verify (e.g. its
               recordings are not in AcoustID). Every track matched, 0 conflicts,
               target preview Safe — so the only thing missing is machine proof,
               which a person can supply by confirming. The button opens a
               confirm dialog (it writes to the library); it never auto-imports. */}
            {singletonRow ? (
              <p className="m-0 text-xs text-muted" data-testid="review-singleton-note">
                This is a loose track from a singleton import. Import it with the Singleton track actions above.
              </p>
            ) : null}
            {manualConfirmEligible && !singletonRow ? (
              <div
                className="rounded border border-sky-500/40 bg-sky-950/40 px-2 py-2 text-xs text-sky-100"
                data-testid="review-manual-confirm-panel"
              >
                <div className="font-semibold text-sky-50">Confirm the match by hand</div>
                <div className="mt-0.5 text-sky-200">
                  {selectedMatch?.preflight_reason
                    || 'Every local track matched this release with no conflicts, but it could not be automatically verified (its recordings may not be in AcoustID). Confirm the match to import it.'}
                </div>
                <div className="mt-2">
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    onClick={() => onConfirmImport?.()}
                    disabled={busy || Boolean(importJobActive)}
                    data-testid="review-confirm-import-button"
                  >
                    Confirm match &amp; import
                  </Button>
                </div>
              </div>
            ) : null}

            {/* Recovery items get their single primary action inside
               RecoveryReviewCard (NEXT section), so the footer here shows only
               the secondary "Find Match" — never a competing primary Import. */}
            <div className={recoveryIdentity || manualConfirmEligible || singletonRow ? 'grid grid-cols-1 gap-2' : 'grid grid-cols-2 gap-2'}>
              <Button size="small" variant="outlined" onClick={onSuggest} disabled={busy || suggesting}>
                {suggesting ? 'Finding match…' : 'Find Match'}
              </Button>
              {/* #813: when the match is human-confirmable, the enabled
                 "Confirm match & import" control in the panel above is the
                 primary action; the disabled auto "Import with ID" button is
                 suppressed so there is exactly one import control. */}
              {recoveryIdentity || manualConfirmEligible || singletonRow ? null : (
                <Button
                  size="small"
                  variant="contained"
                  onClick={onApply}
                  disabled={busy || upgradeRow || manualChecking || Boolean(applyBlockedReason)}
                  aria-describedby={upgradeRow ? upgradeReasonId : undefined}
                >
                  {/* A disabled primary never promises "Import 8 matched tracks"; the reason is shown above. */}
                  {applyBlockedReason && item.type !== 'library_no_mb'
                    ? existingAlbumId(item) ? 'Repair blocked' : 'Import blocked'
                    : actionLabel(item, selectedMatch, targetPreviewState?.preview)}
                </Button>
              )}
            </div>
            {upgradeRow ? <p id={upgradeReasonId} className="text-xs text-muted">{QUALITY_UPGRADE_IMPORT_REASON}</p> : null}

            <Button size="small" variant="text" color="inherit" onClick={onDismiss} disabled={busy} data-testid="review-dismiss-button">
              {item.type === 'pending_ai' || item.type === 'skipped' ? 'Remove from Review' : 'Hide'}
            </Button>
            <Button
              size="small"
              variant="outlined"
              onClick={openSubmissionPage}
              disabled={busy}
              title="Open the MusicBrainz and AcoustID submission page with this review item selected"
            >
              Submit Metadata
            </Button>
            {canDeleteFolder(item) ? (
              <div className="mt-2 rounded border border-rose-500/30 bg-rose-950/30 p-2" aria-label="Destructive actions">
                <div className="mb-1 text-xs font-semibold text-rose-300">Destructive</div>
                <Button
                  size="small"
                  variant="outlined"
                  color="error"
                  fullWidth
                  onClick={onDeleteFolder}
                  disabled={busy || Boolean(importJobActive)}
                  title={importJobActive ? 'Import job is active for this folder — wait for it to finish before deleting' : wrongSourceNote || undefined}
                >
                  {deleteFolderActionLabel(item)}
                </Button>
                <div className="mt-1 text-xs text-rose-300">Permanent. Asks for confirmation first.</div>
              </div>
            ) : needsOnlyReleaseGroup(item) ? (
              <span className="self-center text-xs text-muted">Use Fix proven matches to add the release group.</span>
            ) : isTorrentSource(item) ? (
              <span className="self-center text-xs text-muted">{TORRENT_DELETE_REASON}</span>
            ) : null}

            {isLibraryNoMb ? (
              <div className="mt-2 flex flex-col gap-2 border-t border-graphite-800 pt-3">
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => setAddMbidsOpen(true)}
                  disabled={busy}
                  title="Attach MusicBrainz IDs once you have them and move to stamped path"
                >
                  Add MBIDs
                </Button>
              </div>
            ) : null}
          </div>
        </div>
      </CardContent>

      {addMbidsOpen && item.album_id ? (
        <AddMbidsDialog
          albumId={item.album_id}
          albumTitle={itemTitle(item)}
          state={addMbidsState}
          onState={onAddMbidsState}
          onClose={() => { setAddMbidsOpen(false); onAddMbidsClosed(item.album_id || 0); }}
          onSuccess={() => { setAddMbidsOpen(false); onDismiss(); }}
        />
      ) : null}
    </Card>
  );
}


/** What a confirmation will send, read only from its Submission. */
function SubmissionDetails({ submission }: { submission: Submission }) {
  const { title, edition, ids, editionNote, files, filesNote, destination } = submission;
  return (
    <div className="mt-2 space-y-2" data-testid="apply-submission">
      {title ? <div className="text-xs text-graphite-200">{title}{edition ? ` (${edition})` : ''}</div> : null}
      {ids.map(({ entity, id, label }) => (
        <MbidLink key={`${entity}:${id}`} entity={entity} id={id} status="suggested" label={label} />
      ))}
      {editionNote ? <div className="text-xs text-muted">{editionNote}</div> : null}
      {destination ? (
        <div className="text-xs text-muted">
          Destination: <span className="font-mono text-graphite-200" title={destination}>{destination}</span>
        </div>
      ) : null}
      {files.length ? (
        <div className="text-xs text-muted">
          <div>{files.length} file{files.length === 1 ? '' : 's'} to import:</div>
          {/* Every file the request sends; the list scrolls (also by keyboard). */}
          <ul
            className="mt-1 max-h-40 space-y-0.5 overflow-y-auto font-mono text-graphite-200"
            tabIndex={0}
            aria-label={`Files to import (${files.length})`}
            data-testid="submission-files"
          >
            {files.map((file) => (
              <li key={file} className="truncate" title={file}>{shortPath(file)}</li>
            ))}
          </ul>
        </div>
      ) : filesNote ? (
        <div className="text-xs text-muted">{filesNote}</div>
      ) : null}
    </div>
  );
}

export function ConfirmDialog({
  intent,
  onClose,
  onConfirm,
}: {
  intent: ConfirmIntent | null;
  onClose: () => void;
  onConfirm: (reason?: string) => void;
}) {
  const item = intent && 'item' in intent ? intent.item : undefined;
  const deletingLibraryFolder = intent?.kind === 'delete_folder' && isMusicLibraryPath(item?.path);
  const wrongSourceNote = intent?.kind === 'delete_folder' ? wrongSourceEvidenceNote(item) : '';
  const isAttachConfirm = intent?.kind === 'attach_recording_confirm';
  const cleanupWrongAudio = intent?.kind === 'cleanup_files' && intent.wrongAudio;
  const [reason, setReason] = useState('');
  useEffect(() => { setReason(''); }, [intent]);
  const reasonTrimmed = reason.trim();

  const title = intent?.kind === 'dismiss'
    ? 'Remove Review Item'
    : intent?.kind === 'delete_folder'
      ? deletingLibraryFolder ? 'Delete Library Folder' : 'Delete Source Folder'
      : intent?.kind === 'cleanup_files'
        ? 'Quarantine Rejected Files'
      : isAttachConfirm
        ? 'Confirm Recording ID (Review Required)'
      : intent?.kind === 'revalidate'
        ? 'Revalidate and Import Eligible Items'
      : intent?.kind === 'clean_stale'
        ? 'Clean Stale Review Entries'
      : intent?.kind === 'confirm_import'
        ? 'Confirm Match & Import'
      : intent?.kind === 'return_unknown'
        ? 'Return to Review Anyway'
        : 'Start Tagging Job';
  const detail = intent?.kind === 'dismiss'
    ? 'This removes the folder from Pending Review only. Audio files are not deleted.'
    : intent?.kind === 'delete_folder'
      ? deletingLibraryFolder
        ? 'This permanently deletes this folder from the music library, removes matching Beets DB rows, and removes it from Pending Review. Use this only when the tracks are confirmed wrong.'
        : 'This permanently deletes the source folder from disk and removes it from Pending Review. Use this only when the tracks are confirmed wrong.'
      : intent?.kind === 'cleanup_files'
        ? `${cleanupWrongAudio ? 'Some of these files do not match the selected release (different or conflicting audio). ' : ''}These files will be moved to the import-review quarantine folder, not deleted, and can be restored. Other files in the folder stay in review.`
      : isAttachConfirm
        ? 'The backend flagged this candidate as needing human review before it can be attached. Confirming only attaches this Recording ID -- it does not authorize any other action.'
      : intent?.kind === 'revalidate'
        ? `This re-checks ${intent.ids.length} visible pending review item${intent.ids.length === 1 ? '' : 's'} and may start import jobs for items that now pass the safety checks. Those jobs can write tags and move files according to the configured path template. Items that still need review stay in the queue.`
      : intent?.kind === 'clean_stale'
        ? 'This removes Pending Review entries whose folder no longer exists or whose album is already in the library. Only review metadata changes; no audio files are deleted.'
      : intent?.kind === 'confirm_import'
        ? 'You are confirming this MusicBrainz Release Group is the correct match. This starts a backend Beets job that writes tags and moves files into the library according to the configured path template. If the release is already in your library, nothing is imported.'
      : intent?.kind === 'return_unknown'
        ? 'The server could not confirm what happened to this job: it may still be running or may already have completed. Check the Library for this album before you import it again. Returning it to review starts nothing; it only shows the item in the queue again, marked as possibly already imported.'
        : 'This starts a backend Beets job that can write tags and move files according to the configured path template.';

  return (
    <Dialog open={Boolean(intent)} onClose={onClose} className="relative z-50">
      <DialogBackdrop className="fixed inset-0 bg-graphite-950/50" />
      <div className="fixed inset-0 flex items-center justify-center p-4">
        <DialogPanel className="w-full max-w-lg rounded bg-graphite-900 p-5 shadow-xl">
          <DialogTitle className="text-lg font-semibold text-graphite-50">{title}</DialogTitle>
          <p className="mt-2 text-sm leading-6 text-muted">{detail}</p>
          {item ? (
            <div className="mt-4 rounded border border-graphite-700 bg-graphite-850 p-3">
              <div className="truncate text-sm font-semibold text-graphite-50">{itemTitle(item)}</div>
              {intent?.kind === 'apply' ? (
                // Built by the same function runApply sends, from the snapshot
                // taken when this dialog opened (ADR-0002 labels per id).
                <SubmissionDetails submission={applySubmission(item, intent.snapshot)} />
              ) : null}
              {intent?.kind === 'confirm_import' ? (
                <SubmissionDetails
                  submission={confirmImportSubmission(item, intent.releaseGroupId, intent.representativeReleaseId, intent.selectedMatch, intent.targetPreviewState)}
                />
              ) : null}
              {intent?.kind === 'delete_folder' && item.path ? (
                <div className="mt-2 space-y-2">
                  <div className="truncate font-mono text-xs text-muted" title={item.path}>{item.path}</div>
                  {wrongSourceNote ? (
                    <div className="rounded border border-rose-500/30 bg-rose-950/40 px-2 py-1 text-xs text-rose-200">
                      <div className="font-semibold">Wrong audio evidence</div>
                      <div>{wrongSourceNote}</div>
                    </div>
                  ) : null}
                  {intent.folderStats?.exists ? (
                    <div className="flex flex-wrap gap-3 text-xs text-muted">
                      <span>{intent.folderStats.audio_count} audio file{intent.folderStats.audio_count !== 1 ? 's' : ''}</span>
                      {intent.folderStats.art_count > 0 ? (
                        <span>{intent.folderStats.art_count} artwork file{intent.folderStats.art_count !== 1 ? 's' : ''}</span>
                      ) : null}
                      {intent.folderStats.other_count > 0 ? (
                        <span>{intent.folderStats.other_count} other file{intent.folderStats.other_count !== 1 ? 's' : ''}</span>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              ) : null}
              {intent?.kind === 'cleanup_files' ? (
                <ul aria-label="Files to remove" className="mt-2 max-h-48 space-y-1 overflow-y-auto font-mono text-xs text-muted">
                  {intent.files.map((file) => (
                    <li key={file} className="truncate" title={file}>{file}</li>
                  ))}
                </ul>
              ) : null}
              {intent?.kind === 'attach_recording_confirm' ? (
                <div className="mt-2 space-y-2 text-xs text-muted">
                  <MbidLink
                    entity="recording"
                    id={intent.mbid}
                    status={(intent.candidate.conflicts || []).length ? 'conflicting' : 'suggested'}
                    label="Recording ID"
                  />
                  {(intent.candidate.conflicts || []).length ? (
                    <div className="rounded border border-rose-500/30 bg-rose-950/40 px-2 py-1 text-rose-200">
                      <div className="font-semibold">Conflicts</div>
                      <div>{(intent.candidate.conflicts || []).join(', ')}</div>
                    </div>
                  ) : null}
                  {(intent.candidate.warnings || []).length ? (
                    <div className="rounded border border-amber-500/30 bg-amber-950/40 px-2 py-1 text-amber-200">
                      <div className="font-semibold">Warnings</div>
                      <div>{(intent.candidate.warnings || []).join(', ')}</div>
                    </div>
                  ) : null}
                  <TextField
                    fullWidth
                    multiline
                    minRows={2}
                    size="small"
                    label="Confirmation reason (required)"
                    placeholder="Why is this the correct Recording ID despite the conflicts/warnings above?"
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                  />
                </div>
              ) : null}
            </div>
          ) : null}
          <div className="mt-5 flex justify-end gap-2">
            <Button variant="text" onClick={onClose}>Cancel</Button>
            <Button
              color={intent?.kind === 'delete_folder' ? 'error' : 'primary'}
              variant="contained"
              disabled={isAttachConfirm && !reasonTrimmed}
              onClick={() => onConfirm(reasonTrimmed)}
            >
              {intent?.kind === 'delete_folder'
                ? deleteFolderActionLabel(item)
                : intent?.kind === 'cleanup_files'
                  ? `Quarantine ${intent.files.length} file${intent.files.length === 1 ? '' : 's'}`
                  : intent?.kind === 'revalidate'
                    ? `Revalidate ${intent.ids.length} and import eligible`
                    : intent?.kind === 'clean_stale'
                      ? 'Clean stale entries'
                    : intent?.kind === 'confirm_import'
                      ? 'Confirm match & import'
                    : intent?.kind === 'return_unknown'
                      ? 'Return to review'
                      : 'Confirm'}
            </Button>
          </div>
        </DialogPanel>
      </div>
    </Dialog>
  );
}

function BackgroundJobsStrip({
  jobs,
  onClearQueue,
  onReconcileAll,
  onDismissJob,
  onRetryJob,
  onReturnUnknown,
}: {
  jobs: Record<string, BgJob>;
  onClearQueue: () => void;
  onReconcileAll: () => void;
  onDismissJob: (itemId: string) => void;
  onRetryJob: (itemId: string) => void;
  onReturnUnknown: (itemId: string) => void;
}) {
  const list = Object.values(jobs).filter((job) => job.status !== 'dismissed');
  const running = list.filter(isActiveBgJob).length;
  const statusUnknown = list.filter((j) => j.status === 'status_unknown' || j.status === 'still_running').length;
  const missing = list.filter(isMissingBgJob).length;
  const failed = list.filter((j) => j.status === 'failed').length;
  const done = list.filter((j) => j.status === 'success').length;
  const clearable = list.filter((j) => !isActiveBgJob(j) && !isUnresolvedBgJob(j)).length;
  const reconcilable = list.filter((j) => j.status === 'status_unknown' || j.status === 'still_running').length;

  const statusTone = (job: BgJob) => {
    if (isActiveBgJob(job)) return 'text-amber-400';
    if (job.status === 'failed') return 'text-rose-400';
    if (isMissingBgJob(job) || job.status === 'status_unknown' || job.status === 'still_running') return 'text-sky-400';
    if (job.status === 'cancelled') return 'text-muted';
    return 'text-emerald-400';
  };
  const statusIcon = (job: BgJob) => {
    if (isActiveBgJob(job)) return '⟳';
    if (job.status === 'failed') return '✗';
    if (isMissingBgJob(job) || job.status === 'status_unknown' || job.status === 'still_running') return '•';
    if (job.status === 'cancelled') return '×';
    return '✓';
  };

  return (
    <div className="rounded border border-graphite-700 bg-graphite-800/40 px-4 py-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-3 text-xs font-medium">
          {running > 0 ? (
            <span className="flex items-center gap-1.5 text-amber-400">
              <span className="inline-block h-1.5 w-1.5 motion-safe:animate-pulse rounded-full bg-amber-400" />
              {running} importing…
            </span>
          ) : null}
          {statusUnknown > 0 ? (
            <span className="text-sky-400">
              {statusUnknown} status unknown: checking whether the import finished. The item stays out of the queue until Retry status confirms the outcome.
            </span>
          ) : null}
          {missing > 0 ? <span className="text-sky-400">{missing} returned to review</span> : null}
          {failed > 0 ? <span className="text-rose-400">{failed} failed</span> : null}
          {done > 0 ? <span className="text-emerald-400">{done} complete</span> : null}
        </div>
        <div className="flex items-center gap-2">
          <Button
            size="small"
            variant="text"
            color="inherit"
            onClick={onReconcileAll}
            disabled={reconcilable === 0}
            title="Run one backend status reconciliation for unknown rows"
          >
            Reconcile all
          </Button>
          <Button
            size="small"
            variant="text"
            color="inherit"
            onClick={onClearQueue}
            disabled={clearable === 0}
            title="Clear completed and inactive queue entries"
          >
            Clear queue
          </Button>
        </div>
      </div>
      <div className="mt-2 space-y-1.5">
        {list.map((job) => {
          const canRetryStatus = isUnresolvedBgJob(job);
          const canReturnToReview = job.status === 'failed' || isMissingBgJob(job) || job.status === 'cancelled';
          return (
            <div key={job.item.id} className="flex items-start gap-2 text-xs">
              <span className={`mt-px shrink-0 ${statusTone(job)}`}>
                {statusIcon(job)}
              </span>
              <div className="min-w-0 flex-1">
                <div className="truncate font-medium text-graphite-300">
                  {canRetryStatus ? <span className="text-sky-400">Outcome unknown: </span> : null}
                  {itemTitle(job.item)}
                </div>
                <div className="mt-0.5 text-muted">{job.message}</div>
              </div>
              {job.jobId ? (
                // The job log lives on the Jobs page, never inline here.
                <Link className="shrink-0 text-xs text-sky-400 hover:text-sky-300" to={`/jobs?job=${encodeURIComponent(job.jobId)}`}>
                  Open job
                </Link>
              ) : null}
              {!isActiveBgJob(job) ? (
                <div className="flex shrink-0 items-center gap-2">
                  {canRetryStatus || canReturnToReview ? (
                    <button
                      className="text-sky-400 hover:text-sky-300 text-xs"
                      title={canRetryStatus ? 'Run one backend status reconciliation' : 'Return this item to the review queue'}
                      onClick={() => onRetryJob(job.item.id)}
                    >
                      {canRetryStatus ? 'Retry status' : 'Return to review'}
                    </button>
                  ) : null}
                  {canRetryStatus ? (
                    <button
                      className="text-sky-400 hover:text-sky-300 text-xs"
                      title="Show the item in the queue again after checking the Library"
                      onClick={() => onReturnUnknown(job.item.id)}
                    >
                      Return to review anyway
                    </button>
                  ) : null}
                  {/* An unknown outcome cannot be dismissed: the job may still be
                      running, and dismissing would let the item be imported again.
                      Return to review anyway asks first. */}
                  {!canRetryStatus ? (
                    <button
                      className="text-muted hover:text-graphite-100"
                      title="Dismiss"
                      onClick={() => onDismissJob(job.item.id)}
                    >
                      ×
                    </button>
                  ) : null}
                </div>
              ) : null}
            </div>
          );
        })}
      </div>
    </div>
  );
}

export function ImportReviewPage({
  initialFilter = 'all',
  initialQuery = '',
  onFilterChange,
  active = true,
  mode = 'queue',
}: {
  initialFilter?: QueueFilter;
  /** Prefills the search box (e.g. a batch folder linking to its review item). */
  initialQuery?: string;
  onFilterChange?: (filter: QueueFilter) => void;
  active?: boolean;
  /** 'queue': Import Review (pending and skipped folders). 'missing_ids': library
   * albums/tracks missing MusicBrainz IDs, with the same per-row actions. */
  mode?: ReviewPageMode;
}) {
  const missingIdsMode = mode === 'missing_ids';
  const bgJobsStorageKey = missingIdsMode ? 'libraryMissingIds_backgroundJobs' : 'importReview_backgroundJobs';
  const [items, setItems] = useState<ReviewItem[]>([]);
  const [counts, setCounts] = useState<ReviewCounts>({});
  const [originCounts, setOriginCounts] = useState<ReviewOriginCounts>({});
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [kind, setKind] = useState<LibraryMissingMbKind>('all');
  const [kindCounts, setKindCounts] = useState<LibraryMissingMbResponse['counts']>({ all: 0, album: 0, item: 0 });
  const [filter, setFilter] = useState<QueueFilter>(initialFilter);
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>('all');
  const [query, setQuery] = useState(initialQuery);
  const [debouncedQuery, setDebouncedQuery] = useState(initialQuery.trim());
  const [evidenceOnly, setEvidenceOnly] = useState(false);
  const [mbids, setMbids] = useState<Record<string, string>>({});
  const [suggestions, setSuggestions] = useState<Record<string, AiSuggestResponse>>({});
  const [actions, setActions] = useState<Record<string, ActionState>>({});
  const [selectedMatches, setSelectedMatches] = useState<Record<string, SelectedMatch>>({});
  const [targetPreviews, setTargetPreviews] = useState<Record<string, TargetPreviewState>>({});
  const [manualValidations, setManualValidations] = useState<Record<string, ManualValidationState>>({});
  // Add MBIDs starts per album: a start in flight or with an open outcome
  // survives closing and reopening its dialog.
  const [addMbidsStates, setAddMbidsStates] = useState<Record<number, AddMbidsState>>({});
  const updateAddMbidsState = useCallback((albumId: number, patch: Partial<AddMbidsState>) => {
    setAddMbidsStates((current) => ({ ...current, [albumId]: { ...(current[albumId] ?? ADD_MBIDS_IDLE), ...patch } }));
  }, []);
  const clearAddMbidsState = useCallback((albumId: number) => {
    setAddMbidsStates((current) => {
      if (!current[albumId] || addMbidsPending(current[albumId])) return current;
      const next = { ...current };
      delete next[albumId];
      return next;
    });
  }, []);
  // The shown item and its typed IDs, for answers that arrive later.
  const latestInputRef = useRef<{ activeId: string; mbids: Record<string, string> }>({ activeId: '', mbids: {} });
  useEffect(() => { latestInputRef.current.mbids = mbids; }, [mbids]);
  const validationTokensRef = useRef<Record<string, number>>({});
  /** A validation answer for `value` is stale once the user left the item or
   * the field no longer holds that value. */
  const staleInput = useCallback((itemId: string, value: string) => () => (
    latestInputRef.current.activeId !== itemId
    || (latestInputRef.current.mbids[itemId] || '').trim() !== value
  ), []);
  const [manualFocusToken, setManualFocusToken] = useState(0);
  const [activeItemId, setActiveItemId] = useState('');
  const [queueUpdatesAvailable, setQueueUpdatesAvailable] = useState(false);
  const targetPreviewKeysRef = useRef<Record<string, string>>({});
  const queueSnapshotRef = useRef('');
  const reviewItemStateKeysRef = useRef<Record<string, string>>({});
  // Items with a Find Match request in flight. Only that item's Find Match
  // button waits; every other control stays usable.
  const [suggesting, setSuggesting] = useState<Record<string, boolean>>({});
  const suggestingRef = useRef<Set<string>>(new Set());
  // Find Match outcomes, separate from `actions` (mutation status).
  const [suggestOutcomes, setSuggestOutcomes] = useState<Record<string, ActionState>>({});
  const actionsRef = useRef(actions);
  useEffect(() => { actionsRef.current = actions; }, [actions]);
  // Candidate selections (the carousel's tracklist refinement, or a click)
  // that arrived while the item was in flight, replayed in order once it is
  // not. A confirmed submission already holds its own snapshot.
  type DeferredSelection = { kind: 'use'; value: string } | { kind: 'select'; match: SelectedMatch };
  const deferredSelectionsRef = useRef<Record<string, DeferredSelection[]>>({});
  const [confirmIntent, setConfirmIntent] = useState<ConfirmIntent | null>(null);
  const confirmIntentRef = useRef<ConfirmIntent | null>(null);
  useEffect(() => { confirmIntentRef.current = confirmIntent; }, [confirmIntent]);
  const [loading, setLoading] = useState(true);
  // False until the first list response arrives: before that every count is
  // unknown, and showing 0 would be a false "empty" (WB-01 PD-07).
  const [countsLoaded, setCountsLoaded] = useState(false);
  // Any list reload in flight, including silent ones after an action.
  const [reloading, setReloading] = useState(false);
  const [error, setError] = useState('');
  const [cleanupBusy, setCleanupBusy] = useState(false);
  const [cleanupMsg, setCleanupMsg] = useState('');
  const [revalidateBusy, setRevalidateBusy] = useState(false);
  const [revalidateMsg, setRevalidateMsg] = useState('');
  const [cursor, setCursor] = useState(0);
  // Jobs that were 'running' at last page close; populated by the lazy initializer below
  // and drained by the reconnect effect once pollJobBackground is available.
  const reconnectJobsRef = useRef<BgJob[]>([]);
  const [backgroundJobs, setBackgroundJobs] = useState<Record<string, BgJob>>(() => {
    try {
      const saved = localStorage.getItem(bgJobsStorageKey);
      if (!saved) return {};
      const parsed = JSON.parse(saved) as Record<string, BgJob>;
      const result: Record<string, BgJob> = {};
      for (const [id, job] of Object.entries(parsed)) {
        if (job.status === 'running' && job.jobId) {
          reconnectJobsRef.current.push(job);
          result[id] = { ...job, message: 'Reconnecting…' };
        } else if (job.status === 'running' || job.status === 'still_running') {
          result[id] = {
            ...job,
            status: 'status_unknown',
            retryCount: job.retryCount ?? 3,
            message: job.message || 'Status unknown — reconciliation needed.',
          };
        } else {
          result[id] = job;
        }
      }
      return result;
    } catch {
      return {};
    }
  });
  const submittedItemIdsRef = useRef<Set<string>>(
    new Set(JSON.parse(localStorage.getItem('importReview_submittedIds') ?? '[]') as string[])
  );
  const runningJobItemIdsRef = useRef<Set<string>>(new Set());
  // Each poller or reconciliation holds the item's job guard under its own
  // token. A newer holder takes the guard over; an older one settling later
  // cannot release it.
  const jobGuardTokensRef = useRef<Record<string, number>>({});
  const jobGuardSeqRef = useRef(0);
  // The in-flight markers above are refs. Clearing one bumps this, so effects
  // that wait for an item to be free (held refinements) run again.
  const [inFlightVersion, setInFlightVersion] = useState(0);
  const claimJobGuard = useCallback((itemId: string) => {
    const token = ++jobGuardSeqRef.current;
    jobGuardTokensRef.current[itemId] = token;
    runningJobItemIdsRef.current.add(itemId);
    return token;
  }, []);
  const releaseJobGuard = useCallback((itemId: string, token: number) => {
    if (jobGuardTokensRef.current[itemId] !== token) return;
    delete jobGuardTokensRef.current[itemId];
    runningJobItemIdsRef.current.delete(itemId);
    setInFlightVersion((v) => v + 1);
  }, []);
  const forgetSubmitted = useCallback((itemId: string) => {
    if (!submittedItemIdsRef.current.delete(itemId)) return;
    persistSubmittedItemIds(submittedItemIdsRef.current);
    setInFlightVersion((v) => v + 1);
  }, []);
  const backgroundJobsRef = useRef<Record<string, BgJob>>(backgroundJobs);
  const [activeJobHiddenCount, setActiveJobHiddenCount] = useState(0);
  // Items returned to review while their import's outcome was unknown: they
  // may already be in the Library. Kept until dismissed or imported again.
  const [possiblyImported, setPossiblyImported] = useState<string[]>(() => {
    try { return JSON.parse(localStorage.getItem(POSSIBLY_IMPORTED_KEY) ?? '[]') as string[]; } catch { return []; }
  });
  useEffect(() => {
    try {
      if (possiblyImported.length) localStorage.setItem(POSSIBLY_IMPORTED_KEY, JSON.stringify(possiblyImported));
      else localStorage.removeItem(POSSIBLY_IMPORTED_KEY);
    } catch {}
  }, [possiblyImported]);
  const clearPossiblyImported = useCallback((itemId: string) => {
    setPossiblyImported((ids) => (ids.includes(itemId) ? ids.filter((id) => id !== itemId) : ids));
  }, []);

  const setAction = useCallback((itemId: string, state: ActionState) => {
    actionsRef.current = { ...actionsRef.current, [itemId]: state };
    setActions((current) => ({ ...current, [itemId]: state }));
  }, []);

  const setSuggestOutcome = useCallback((itemId: string, state: ActionState) => {
    setSuggestOutcomes((current) => ({ ...current, [itemId]: state }));
  }, []);

  const removeLocalItem = useCallback((item: ReviewItem) => {
    // The mutation that removed the item is done; don't leave it 'running'.
    if (actionsRef.current[item.id]?.status === 'running') {
      const remaining = { ...actionsRef.current };
      delete remaining[item.id];
      actionsRef.current = remaining;
      setActions((current) => {
        if (current[item.id]?.status !== 'running') return current;
        const next = { ...current };
        delete next[item.id];
        return next;
      });
    }
    delete deferredSelectionsRef.current[item.id];
    submittedItemIdsRef.current.add(item.id);
    persistSubmittedItemIds(submittedItemIdsRef.current);
    setItems((current) => current.filter((row) => row.id !== item.id));
    setTotal((current) => Math.max(0, current - 1));
    setCounts((current) => ({
      ...current,
      all: Math.max(0, (current.all ?? 0) - 1),
      [item.type]: Math.max(0, (current[item.type] ?? 0) - 1),
    }));
    setOriginCounts((current) => {
      const origin = itemOriginType(item);
      return {
        ...current,
        all: Math.max(0, (current.all ?? 0) - 1),
        [origin]: Math.max(0, (current[origin] ?? 0) - 1),
      };
    });
  }, []);

  // Type filters and search go to the server, so paging, totals and counts
  // cover the whole list. The state buckets (ready, blocked, ...) depend on
  // per-item evidence and are applied to the loaded page only.
  const serverStatus = filter === 'pending_ai' || filter === 'skipped' ? filter : 'all';
  const fetchPage = useCallback(async (): Promise<PageResponse> => {
    if (missingIdsMode) {
      const response = await getLibraryMissingMbIds({
        kind,
        search: debouncedQuery,
        offset,
        limit: REVIEW_PAGE_SIZE,
      });
      return {
        items: response.items ?? [],
        total: response.total ?? 0,
        counts: { all: response.total ?? 0 },
        originCounts: {},
        kindCounts: response.counts,
      };
    }
    const params = { origin_type: sourceFilter, search: debouncedQuery, evidence_only: evidenceOnly };
    const [response, allStatuses] = await Promise.all([
      getReviewQueue({ ...params, limit: REVIEW_PAGE_SIZE, offset, status: serverStatus }),
      // Counts per status for the filter buttons; the page request's counts
      // only cover the status it asked for.
      serverStatus === 'all' ? null : getReviewQueue({ ...params, limit: 0 }),
    ]);
    const counts: ReviewCounts = allStatuses
      ? { ...(allStatuses.counts ?? {}), [serverStatus]: response.total ?? 0 }
      : response.counts ?? {};
    return {
      items: response.items ?? [],
      total: response.total ?? 0,
      counts,
      originCounts: (allStatuses ?? response).origin_counts ?? {},
    };
  }, [debouncedQuery, evidenceOnly, kind, missingIdsMode, offset, serverStatus, sourceFilter]);

  const loadSeqRef = useRef(0);
  const loadQueue = useCallback(async (silent = false) => {
    // Only the newest request may apply its page: filter and page changes can
    // overlap, and an older response must not overwrite a newer one.
    const seq = ++loadSeqRef.current;
    if (!silent) setLoading(true);
    setReloading(true);
    try {
      const response = await fetchPage();
      if (seq !== loadSeqRef.current) return;
      // Cleared only on success, so "Counts may be out of date" stays up
      // through a retry until fresh counts arrive.
      setError('');
      const allItems = response.items;
      let hiddenByActiveJob = 0;
      let restoredStaleSubmittedIds = false;
      const nextItems = allItems.filter((it) => {
        const backgroundJob = backgroundJobsRef.current[it.id];
        // A job whose outcome is unknown may still be running on the server:
        // keep the item out of the queue until reconciliation proves the job
        // ended, so it cannot be imported a second time. This holds even
        // without a submitted marker (one an older build cleared too early).
        if (isUnresolvedBgJob(backgroundJob)) {
          hiddenByActiveJob += 1;
          return false;
        }
        if (!submittedItemIdsRef.current.has(it.id)) return true;
        if (isActiveBgJob(backgroundJob)) {
          hiddenByActiveJob += 1;
          return false;
        }
        // If the backend still returns the review item and no live job owns it,
        // the local submitted marker is stale. Show it again.
        submittedItemIdsRef.current.delete(it.id);
        restoredStaleSubmittedIds = true;
        return true;
      });
      if (restoredStaleSubmittedIds) {
        persistSubmittedItemIds(submittedItemIdsRef.current);
        setInFlightVersion((v) => v + 1);
      }
      setActiveJobHiddenCount(hiddenByActiveJob);
      const liveIds = new Set(nextItems.map((item) => item.id));
      // A refinement held for an item that is no longer listed is stale; the
      // same id coming back later starts from its own fresh evidence.
      for (const id of Object.keys(deferredSelectionsRef.current)) {
        if (!liveIds.has(id)) delete deferredSelectionsRef.current[id];
      }
      setBackgroundJobs((current) => {
        let changed = false;
        const next = { ...current };
        for (const [id, job] of Object.entries(current)) {
          if (job.status === 'returned_to_review' && liveIds.has(id)) {
            delete next[id];
            changed = true;
          }
        }
        return changed ? next : current;
      });
      const changedIds = new Set<string>();
      const nextStateKeys: Record<string, string> = {};
      for (const item of nextItems) {
        const key = reviewItemStateKey(item);
        nextStateKeys[item.id] = key;
        if (reviewItemStateKeysRef.current[item.id] && reviewItemStateKeysRef.current[item.id] !== key) {
          changedIds.add(item.id);
        }
      }
      for (const id of Object.keys(reviewItemStateKeysRef.current)) {
        if (!liveIds.has(id)) changedIds.add(id);
      }
      reviewItemStateKeysRef.current = nextStateKeys;
      for (const id of changedIds) delete targetPreviewKeysRef.current[id];
      setSelectedMatches((current) => {
        const next = { ...current };
        for (const id of Object.keys(next)) if (!liveIds.has(id)) delete next[id];
        for (const item of nextItems) {
          if (!next[item.id]) {
            const saved = savedSelectedMatch(item);
            if (saved) next[item.id] = saved;
          }
        }
        return next;
      });
      setTargetPreviews((current) => {
        const next = { ...current };
        for (const id of changedIds) delete next[id];
        for (const id of Object.keys(next)) if (!liveIds.has(id)) delete next[id];
        return next;
      });
      setActions((current) => {
        const next = { ...current };
        // A running mutation keeps its status while its item is off this page
        // (filter, search, page change); it ends in its own handler.
        for (const id of Object.keys(next)) if (!liveIds.has(id) && next[id].status !== 'running') delete next[id];
        return next;
      });
      setSuggestOutcomes((current) => {
        const next = { ...current };
        for (const id of Object.keys(next)) if (!liveIds.has(id)) delete next[id];
        return next;
      });
      setManualValidations((current) => {
        const next = { ...current };
        for (const id of Object.keys(next)) if (!liveIds.has(id)) delete next[id];
        return next;
      });
      setItems(nextItems);
      setTotal(response.total);
      setCounts(response.counts);
      setOriginCounts(response.originCounts);
      if (response.kindCounts) setKindCounts(response.kindCounts);
      setCountsLoaded(true);
      queueSnapshotRef.current = reviewQueueSnapshot(nextItems, response.counts);
      setQueueUpdatesAvailable(false);
      setMbids((current) => {
        const next = { ...current };
        for (const id of Object.keys(next)) if (!liveIds.has(id)) delete next[id];
        for (const item of nextItems) {
          if (!next[item.id]) next[item.id] = initialMbid(item);
        }
        return next;
      });
    } catch (err) {
      if (seq === loadSeqRef.current) setError(plainRequestError(err, 'Loading the review queue'));
    } finally {
      if (seq === loadSeqRef.current) { setLoading(false); setReloading(false); }
    }
  }, [fetchPage]);

  useEffect(() => {
    if (active) void loadQueue();
  }, [active, loadQueue]);
  useEffect(() => { setFilter(initialFilter); }, [initialFilter]);
  useEffect(() => {
    if (!initialQuery) return;
    setQuery(initialQuery);
    setDebouncedQuery(initialQuery.trim());
  }, [initialQuery]);
  useEffect(() => {
    const id = window.setTimeout(() => setDebouncedQuery(query.trim()), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(id);
  }, [query]);
  // A new filter or search starts again at the first page.
  useEffect(() => { setOffset(0); }, [serverStatus, sourceFilter, debouncedQuery, evidenceOnly, kind]);
  useEffect(() => {
    // Missing IDs: every read is a full Beets library read, so the list
    // reloads only on Refresh, a filter/page change, or after a change succeeds.
    if (!active || missingIdsMode) return;
    const id = window.setInterval(() => {
      if (document.hidden || confirmIntent || isEditableTarget(document.activeElement) || hasUnsavedManualId(manualValidations) || reviewInteractionIsExpanded()) return;
      void fetchPage()
        .then((response) => {
          const snapshot = reviewQueueSnapshot(response.items, response.counts);
          if (queueSnapshotRef.current && snapshot !== queueSnapshotRef.current) {
            setQueueUpdatesAvailable(true);
          }
        })
        .catch(() => undefined);
    }, 60000);
    return () => window.clearInterval(id);
  }, [active, confirmIntent, fetchPage, manualValidations, missingIdsMode]);

  const visibleItems = useMemo(() => {
    return items.filter((item) => {
      if (!itemMatchesSourceFilter(item, sourceFilter)) return false;
      if (filter !== 'all') {
        if (filter === 'pending_ai' || filter === 'skipped') {
          if (item.type !== filter) return false;
        } else if (filter === 'ready') {
          const selectedMatch = selectedMatches[item.id];
          const previewState = currentTargetPreviewState(item, selectedMatch, targetPreviews);
          const candidateMbid = mbids[item.id] ?? initialMbid(item);
          if (!shouldShowReadyBucket(item, candidateMbid, selectedMatch, previewState)) return false;
        } else if (filter === 'blocked') {
          const selectedMatch = selectedMatches[item.id];
          const previewState = currentTargetPreviewState(item, selectedMatch, targetPreviews);
          const candidateMbid = mbids[item.id] ?? initialMbid(item);
          if (!shouldShowBlockedBucket(item, candidateMbid, selectedMatch, previewState)) return false;
        } else {
          // audio_mismatch, no_candidate, failed are evidence-derived; skipped items belong only in 'skipped'
          if (item.type === 'skipped') return false;
          if (itemMatchBucket(item) !== filter) return false;
        }
      }
      return true;
    });
  }, [filter, items, mbids, selectedMatches, sourceFilter, targetPreviews]);

  // Reset cursor when filters/search/page change; restore visible position by review item ID after queue updates.
  useEffect(() => { setCursor(0); setActiveItemId(''); }, [filter, sourceFilter, debouncedQuery, evidenceOnly, kind, offset]);
  useEffect(() => {
    if (visibleItems.length === 0) {
      if (activeItemId) setActiveItemId('');
      if (cursor !== 0) setCursor(0);
      return;
    }
    const existingIndex = activeItemId ? visibleItems.findIndex((item) => item.id === activeItemId) : -1;
    if (existingIndex >= 0) {
      if (cursor !== existingIndex) setCursor(existingIndex);
      return;
    }
    const nextIndex = Math.min(cursor, visibleItems.length - 1);
    const nextId = visibleItems[nextIndex]?.id || '';
    if (nextId && activeItemId !== nextId) setActiveItemId(nextId);
    if (cursor !== nextIndex) setCursor(nextIndex);
  }, [activeItemId, cursor, visibleItems]);

  const activeIndex = activeItemId ? visibleItems.findIndex((item) => item.id === activeItemId) : cursor;
  const activeItem = activeIndex >= 0 ? visibleItems[activeIndex] ?? null : null;
  useEffect(() => { latestInputRef.current.activeId = activeItem?.id ?? ''; }, [activeItem]);
  const revalidatePendingCount = visibleItems.filter((item) => item.type === 'pending_ai').length;

  const requestRevalidateQueue = useCallback(() => {
    const ids = visibleItems.filter((item) => item.type === 'pending_ai').map((item) => item.id);
    if (ids.length < 1) {
      setRevalidateMsg('No pending review items are visible to revalidate.');
      return;
    }
    setConfirmIntent({ kind: 'revalidate', ids });
  }, [visibleItems]);

  // Applies a finished revalidation (synchronous answer or job result).
  const applyRevalidateResult = useCallback(async (result: ImportReviewRevalidateResult, prefix = '') => {
      await loadQueue(true);
      const hydrated = (result.items ?? []).filter((row) => row.ok && !row.queued && row.selected_match);
      if (hydrated.length) {
        setSelectedMatches((current) => {
          const next = { ...current };
          for (const row of hydrated) {
            if (row.review_item_id && row.selected_match) next[row.review_item_id] = row.selected_match as unknown as SelectedMatch;
          }
          return next;
        });
        setMbids((current) => {
          const next = { ...current };
          for (const row of hydrated) {
            if (row.review_item_id && row.selected_match?.release_group_id) {
              next[row.review_item_id] = row.selected_match.release_group_id;
            }
          }
          return next;
        });
        setTargetPreviews((current) => {
          const next = { ...current };
          for (const row of hydrated) {
            if (row.review_item_id) {
              delete next[row.review_item_id];
              delete targetPreviewKeysRef.current[row.review_item_id];
            }
          }
          return next;
        });
      }
      setRevalidateMsg(prefix + revalidateSummaryText(result));
  }, [loadQueue]);

  // A large revalidation runs as a job (#396). Follow it until it ends, then
  // report the job's own counts. The job id is kept in localStorage so a
  // reload keeps following it. revalidateJobRef is cleared on unmount, which
  // stops the loop without forgetting the job.
  const revalidateJobRef = useRef<object | null>(null);
  const followRevalidateJob = useCallback(async (jobId: string, how: 'started' | 'already_running' | 'resumed') => {
    // A fresh token per follow: a second follow (or unmount) stops this loop.
    const token = {};
    revalidateJobRef.current = token;
    try { localStorage.setItem(REVALIDATE_JOB_STORAGE_KEY, jobId); } catch { /* storage unavailable */ }
    setRevalidateBusy(true);
    setRevalidateMsg(
      how === 'started'
        ? `Revalidation is running as a background job (${jobId}). Results appear here when it finishes; you can keep working.`
        : how === 'already_running'
          ? `A revalidation is already running as a background job (${jobId}); nothing new was started. Following it; results appear here when it finishes.`
          : `Following the background revalidation job (${jobId}); results appear here when it finishes.`,
    );
    let ended = false;
    let errors = 0;
    try {
      for (;;) {
        await wait(REVALIDATE_JOB_POLL_MS);
        if (revalidateJobRef.current !== token) return;
        let job: Awaited<ReturnType<typeof getJob>>;
        try {
          job = await getJob(jobId);
          errors = 0;
        } catch (err) {
          errors += 1;
          if (errors < 3) continue;
          ended = true;
          setRevalidateMsg(
            sentences(`Could not check the background revalidation job (${jobId}): ${plainRequestError(err, 'Checking the job')}`, 'It may still be running; check the Jobs page, then click Refresh.'),
          );
          return;
        }
        if (revalidateJobRef.current !== token) return;
        if (job.status === 'running') continue;
        ended = true;
        const counts = job.status === 'success' ? revalidateJobCounts(job.result) : null;
        if (counts) {
          await applyRevalidateResult(counts, 'Background revalidation finished. ');
        } else {
          await loadQueue(true);
          // The job log stays on the Jobs page; it is not shown inline.
          setRevalidateMsg(
            job.status === 'success'
              ? 'Background revalidation finished, but the job reported no counts. The queue was reloaded; see the Jobs page for its log.'
              : `Background revalidation ${job.status === 'cancelled' ? 'was cancelled' : 'failed'}. Items it reached before stopping may already be updated or queued; the queue was reloaded. See the Jobs page for the log.`,
          );
        }
        return;
      }
    } finally {
      if (ended) {
        try { localStorage.removeItem(REVALIDATE_JOB_STORAGE_KEY); } catch { /* storage unavailable */ }
      }
      if (revalidateJobRef.current === token) {
        revalidateJobRef.current = null;
        setRevalidateBusy(false);
      }
    }
  }, [applyRevalidateResult, loadQueue]);

  useEffect(() => {
    if (missingIdsMode) return undefined;
    let stored: string | null = null;
    try { stored = localStorage.getItem(REVALIDATE_JOB_STORAGE_KEY); } catch { /* storage unavailable */ }
    if (stored) void followRevalidateJob(stored, 'resumed');
    return () => { revalidateJobRef.current = null; };
  }, [followRevalidateJob, missingIdsMode]);

  // Runs only from the confirm dialog: auto_enqueue may start imports for eligible items.
  const handleRevalidateQueue = useCallback(async (ids: string[]) => {
    setRevalidateBusy(true);
    setRevalidateMsg(`Revalidating ${ids.length} review item${ids.length === 1 ? '' : 's'}...`);
    try {
      const result = await revalidateImportReview({ review_item_ids: ids, auto_enqueue: true, limit: ids.length });
      if (isRevalidateJobStart(result)) {
        // No counts yet: never report "Revalidated 0" for a job that only started.
        void followRevalidateJob(result.job_id, result.already_running ? 'already_running' : 'started');
        return;
      }
      await applyRevalidateResult(result);
    } catch (err) {
      setRevalidateMsg(sentences(plainRequestError(err, 'Revalidation'), 'Click Refresh to see the current queue.'));
    }
    setRevalidateBusy(false);
  }, [applyRevalidateResult, followRevalidateJob]);

  // Target path preview — only for the active item
  useEffect(() => {
    if (!active) return;
    if (!activeItem) return;
    const item = activeItem;
    const selectedMatch = selectedMatches[item.id];
    if (!selectedMatch) return;
    const key = targetPreviewKey(item, selectedMatch);
    if (!key || targetPreviewKeysRef.current[item.id] === key) return;
    targetPreviewKeysRef.current[item.id] = key;
    setTargetPreviews((prev) => ({ ...prev, [item.id]: { status: 'loading', key } }));
    void previewImportTarget({
      path: item.path || '',
      release_group_id: selectedMatch.release_group_id,
      representative_release_id: selectedMatch.representative_release_id,
      artist: selectedMatch.artist || item.artist || '',
      album: selectedMatch.album || item.album || itemTitle(item),
      year: selectedMatch.year || item.year || '',
      existing_album_id: existingAlbumId(item) || undefined,
      track_mapping: selectedMatch.track_mapping,
      selected_source_files: selectedImportSourceFiles(selectedMatch),
      identity_validated: selectedMatch.identity_validated ?? null,
      candidate_identity_error: selectedMatch.candidate_identity_error || '',
    })
      .then((preview) => {
        if (targetPreviewKeysRef.current[item.id] !== key) return;
        setTargetPreviews((prev) => ({ ...prev, [item.id]: { status: 'ready', key, preview } }));
      })
      .catch((err) => {
        if (targetPreviewKeysRef.current[item.id] !== key) return;
        setTargetPreviews((prev) => ({
          ...prev,
          [item.id]: { status: 'error', key, error: plainRequestError(err, 'The target path preview') },
        }));
      });
  }, [activeItem, selectedMatches]);

  // Find Match is never started by viewing an item (WB-01 PD-01): each run
  // costs MusicBrainz/AcoustID/AI provider calls, so it runs only on a click.

  const handleCleanupStale = useCallback(async () => {
    setCleanupBusy(true);
    setCleanupMsg('');
    try {
      const res = await cleanupStaleReview();
      if (res.removed_total > 0) {
        setCleanupMsg(
          `Removed ${res.removed_total} stale entr${res.removed_total === 1 ? 'y' : 'ies'} ` +
          `(${res.removed_folder_gone} folder gone, ${res.removed_resolved} already resolved in Beets). ` +
          `${res.remaining} remaining.`
        );
        void loadQueue(true);
      } else {
        setCleanupMsg('No stale entries found.');
      }
    } catch (err) {
      setCleanupMsg(plainRequestError(err, 'Cleaning stale entries'));
    } finally {
      setCleanupBusy(false);
    }
  }, [loadQueue]);

  // Background job polling: only real running jobs keep polling.
  // Missing jobs and unknown status resolve into terminal/recoverable rows.
  // Every write after an await first checks that this poller still holds the
  // item's guard: a superseded poller writes nothing.
  const pollJobBackground = useCallback(async (
    jobId: string, item: ReviewItem, label: string, keepReviewAfterSuccess = false, requestKind?: JobKind,
  ) => {
    const token = claimJobGuard(item.id);
    // A newer poller (or Return to review) took the guard over: stop, so two
    // pollers never run for one item.
    const superseded = () => jobGuardTokensRef.current[item.id] !== token;
    const updateBg = (patch: Partial<BgJob>) =>
      setBackgroundJobs((prev) => ({ ...prev, [item.id]: { ...prev[item.id], ...patch } as BgJob }));
    // Persisted with the job, so a resumed poller keeps the same rules.
    updateBg({ keepReviewAfterSuccess, requestKind });

    const handleSuccess = async () => {
      // Never touch the pending entry for a holder that was superseded.
      if (superseded()) return;
      if (!keepReviewAfterSuccess && item.type === 'pending_ai' && item.path) {
        await deletePendingReview(item.path).catch(() => undefined);
        if (superseded()) return;
      }
      forgetSubmitted(item.id);
      updateBg({ status: 'success', message: `${label} complete.`, retryCount: 0 });
      void loadQueue(true);
    };

    const markMissing = (message: string, returnedToReview = false) => {
      forgetSubmitted(item.id);
      updateBg({
        status: returnedToReview ? 'returned_to_review' : 'import_job_missing',
        message,
        retryCount: 0,
      });
      void loadQueue(true);
    };

    const markPolicyHandled = (message: string, pendingReviewExists?: boolean) => {
      forgetSubmitted(item.id);
      updateBg({
        status: pendingReviewExists ? 'returned_to_review' : 'success',
        message: message || 'Audio policy handled.',
        retryCount: 0,
      });
      void loadQueue(true);
    };

    try {
      if (!jobId) {
        markMissing('Job missing — returned to review.', true);
        return;
      }
      let currentJobId = jobId;
      let consecutiveErrors = 0;
      for (;;) {
        await wait(2500);
        if (superseded()) return;
        let job: Awaited<ReturnType<typeof getJob>>;
        try {
          job = await getJob(currentJobId);
          if (superseded()) return;
          consecutiveErrors = 0;
        } catch {
          if (superseded()) return;
          consecutiveErrors += 1;
          if (consecutiveErrors < 3) {
            updateBg({
              status: 'running',
              retryCount: consecutiveErrors,
              message: `Connection lost — retrying ${consecutiveErrors}/3…`,
            });
            continue;
          }

          updateBg({ status: 'status_unknown', retryCount: consecutiveErrors, message: 'Status unknown — reconciliation needed.' });
          let rec: Awaited<ReturnType<typeof reconcileImportJob>>;
          try {
            rec = await reconcileImportJob(currentJobId, item.path || '', item.id);
          } catch (recErr) {
            if (superseded()) return;
            updateBg({ status: 'status_unknown', retryCount: consecutiveErrors, message: outcomeUnknownMessage(recErr) });
            return;
          }
          if (superseded()) return;
          if (reconcileUnproven(rec, requestKind, currentJobId)) {
            updateBg({ status: 'status_unknown', retryCount: consecutiveErrors, message: CANNOT_CONFIRM });
            return;
          }
          if (rec.handled) {
            markPolicyHandled(rec.note || 'Audio policy handled.', rec.pending_review_exists);
            return;
          }
          if (rec.status === 'success' || rec.status === 'likely_completed') {
            await handleSuccess();
            return;
          }
          if (rec.status === 'running' && rec.job_id) {
            currentJobId = rec.job_id;
            updateBg({ jobId: currentJobId, status: 'running', retryCount: 0, message: rec.note || 'Import job is running.' });
            consecutiveErrors = 0;
            continue;
          }
          if (rec.status === 'failed') {
            updateBg({ status: 'failed', message: rec.note || JOB_FAILED_MESSAGE, retryCount: 0 });
            return;
          }
          if (reconcileReturnsToReview(rec)) {
            markMissing(rec.note || 'No active import job was found; returned to review.', rec.status === 'returned_to_review' || rec.pending_review_exists === true);
            return;
          }
          updateBg({ status: 'status_unknown', retryCount: consecutiveErrors, message: OUTCOME_STILL_UNKNOWN });
          return;
        }
        if (job.status === 'running') {
          // The job log stays behind "Open job"; it is never shown inline.
          updateBg({ jobId: currentJobId, status: 'running', retryCount: 0, message: 'Running. Open the job to follow its log.' });
          continue;
        }
        if (job.status === 'success') {
          await handleSuccess();
          return;
        }
        if (job.status === 'cancelled') {
          updateBg({ status: 'cancelled', message: 'Import cancelled.', retryCount: 0 });
          return;
        }
        if (job.status !== 'failed') {
          // recovery_required, killed, missing or anything new: the job ended
          // without a result the server can vouch for, so it is not "failed".
          updateBg({ status: 'status_unknown', retryCount: 0, message: OUTCOME_STILL_UNKNOWN });
          return;
        }
        const rec = await reconcileImportJob(currentJobId, item.path || '', item.id).catch(() => undefined);
        if (superseded()) return;
        if (rec?.handled && !reconcileUnproven(rec, requestKind, currentJobId)) {
          markPolicyHandled(rec.note || 'Audio policy handled.', rec.pending_review_exists);
          return;
        }
        updateBg({ status: 'failed', message: JOB_FAILED_MESSAGE, retryCount: 0 });
        return;
      }
    } catch (err) {
      if (!superseded()) updateBg({ status: 'failed', message: plainRequestError(err, 'Following the job'), retryCount: 0 });
    } finally {
      releaseJobGuard(item.id, token);
    }
  }, [claimJobGuard, forgetSubmitted, loadQueue, releaseJobGuard]);

  // A job the server accepted: show it in the strip and follow it.
  const startBackgroundJob = useCallback((
    item: ReviewItem, jobId: string, label: string, keepReviewAfterSuccess: boolean, requestKind: JobKind,
  ) => {
    setBackgroundJobs((prev) => ({
      ...prev,
      [item.id]: { jobId, status: 'running', label, message: `Job ${jobId} queued.`, item, keepReviewAfterSuccess, requestKind },
    }));
    clearPossiblyImported(item.id);                 // a new import supersedes the warning
    removeLocalItem(item);                          // advance cursor immediately
    void pollJobBackground(jobId, item, label, keepReviewAfterSuccess, requestKind);
  }, [clearPossiblyImported, pollJobBackground, removeLocalItem]);

  // REV-02: no import is ever started by viewing or selecting an item. Imports run only
  // from the explicit Import button (startApply -> confirm dialog -> runApply).
  // Keep ref in sync so callbacks can read current backgroundJobs without stale closures.
  useEffect(() => { backgroundJobsRef.current = backgroundJobs; }, [backgroundJobs]);

  // Persist backgroundJobs to localStorage so in-flight jobs survive a page refresh.
  useEffect(() => {
    try {
      if (Object.keys(backgroundJobs).length === 0) {
        localStorage.removeItem(bgJobsStorageKey);
      } else {
        localStorage.setItem(bgJobsStorageKey, JSON.stringify(backgroundJobs));
      }
    } catch {}
  }, [backgroundJobs, bgJobsStorageKey]);

  // Resume polling for jobs that were in-flight when the page was last closed.
  // Fires once when pollJobBackground first becomes available (after loadQueue is stable).
  useEffect(() => {
    const toReconnect = reconnectJobsRef.current;
    if (toReconnect.length === 0) return;
    reconnectJobsRef.current = [];
    for (const job of toReconnect) {
      void pollJobBackground(job.jobId, job.item, job.label, job.keepReviewAfterSuccess ?? false, jobKindOf(job));
    }
  }, [pollJobBackground]);

  const handleRetryJob = useCallback((itemId: string) => {
    const existing = backgroundJobsRef.current[itemId];
    if (!existing) return;
    if (isUnresolvedBgJob(existing)) {
      if (runningJobItemIdsRef.current.has(itemId)) return;
      const token = claimJobGuard(itemId);
      // A later holder (a new poller, or Return to review) owns the item now.
      const superseded = () => jobGuardTokensRef.current[itemId] !== token;
      const setJob = (patch: Partial<BgJob>) => {
        const next = { ...existing, ...backgroundJobsRef.current[itemId], ...patch };
        // Synchronously, so a reload started below already sees the outcome.
        backgroundJobsRef.current = { ...backgroundJobsRef.current, [itemId]: next };
        setBackgroundJobs((prev) => ({ ...prev, [itemId]: { ...prev[itemId], ...patch } }));
      };
      setJob({ status: 'status_unknown', message: 'Reconciling status…' });
      void reconcileImportJob(existing.jobId, existing.item.path || '', existing.item.id)
        .then((rec) => {
          if (superseded()) return;
          if (reconcileUnproven(rec, jobKindOf(existing), existing.jobId)) {
            setJob({ status: 'status_unknown', message: CANNOT_CONFIRM });
            return;
          }
          if (rec.handled) {
            forgetSubmitted(itemId);
            setJob({ status: rec.pending_review_exists ? 'returned_to_review' : 'success', message: rec.note || 'Audio policy handled.' });
            void loadQueue(true);
            return;
          }
          if (rec.status === 'success' || rec.status === 'likely_completed') {
            forgetSubmitted(itemId);
            setJob({ status: 'success', message: rec.note || 'Completed — target verified.' });
            void loadQueue(true);
            return;
          }
          if (rec.status === 'running' && rec.job_id) {
            setJob({ jobId: rec.job_id, status: 'running', message: rec.note || 'Import job is running.' });
            // The new poller claims the guard under its own token, so this
            // reconciliation settling below does not release it.
            void pollJobBackground(rec.job_id, existing.item, existing.label, existing.keepReviewAfterSuccess ?? false, jobKindOf(existing));
            return;
          }
          if (rec.status === 'failed') {
            // The outcome is now known: the item may return to the queue.
            forgetSubmitted(itemId);
            setJob({ status: 'failed', message: rec.note || JOB_FAILED_MESSAGE });
            void loadQueue(true);
            return;
          }
          if (reconcileReturnsToReview(rec)) {
            forgetSubmitted(itemId);
            setJob({
              status: rec.status === 'returned_to_review' || rec.pending_review_exists ? 'returned_to_review' : 'import_job_missing',
              message: rec.note || 'Job missing — returned to review.',
            });
            void loadQueue(true);
            return;
          }
          // Any other answer does not prove the job ended.
          setJob({ status: 'status_unknown', message: OUTCOME_STILL_UNKNOWN });
        })
        .catch((err) => {
          if (superseded()) return;
          setJob({ status: 'status_unknown', message: outcomeUnknownMessage(err) });
        })
        .finally(() => {
          releaseJobGuard(itemId, token);
        });
      return;
    }

    // Missing/failed/cancelled job: restore item to review queue for explicit re-submission.
    forgetSubmitted(itemId);
    setBackgroundJobs((prev) => { const next = { ...prev }; delete next[itemId]; return next; });
    void loadQueue(true);
  }, [claimJobGuard, forgetSubmitted, loadQueue, pollJobBackground, releaseJobGuard]);

  // The start request may have been accepted although no usable answer came
  // back: treat it like a job whose outcome is unknown, never as "nothing
  // started". One status check runs at once; nothing is ever resubmitted.
  const markOutcomeUnknown = useCallback((item: ReviewItem, label: string, keepReviewAfterSuccess: boolean, requestKind: JobKind) => {
    setAction(item.id, { status: 'idle', message: '' });
    const job: BgJob = {
      jobId: '', status: 'status_unknown', label, item, keepReviewAfterSuccess, requestKind, retryCount: 0,
      message: 'No answer came back after the job was requested, so it may have started. Use Retry status, or check the Jobs page and the Library.',
    };
    // Synchronously, so the status check below sees this job.
    backgroundJobsRef.current = { ...backgroundJobsRef.current, [item.id]: job };
    setBackgroundJobs((prev) => ({ ...prev, [item.id]: job }));
    clearPossiblyImported(item.id);
    removeLocalItem(item);
    handleRetryJob(item.id);
  }, [clearPossiblyImported, handleRetryJob, removeLocalItem, setAction]);

  // "Return to review anyway" for an outcome that stays unknown, after its
  // confirmation. Nothing is resubmitted; any status check still running for
  // the item is superseded and writes nothing.
  const returnUnknownToReview = useCallback((itemId: string) => {
    delete jobGuardTokensRef.current[itemId];
    runningJobItemIdsRef.current.delete(itemId);
    forgetSubmitted(itemId);
    const next = { ...backgroundJobsRef.current };
    delete next[itemId];
    backgroundJobsRef.current = next;
    setBackgroundJobs((prev) => { const rest = { ...prev }; delete rest[itemId]; return rest; });
    setPossiblyImported((ids) => (ids.includes(itemId) ? ids : [...ids, itemId]));
    void loadQueue(true);
  }, [forgetSubmitted, loadQueue]);

  // An import, remove or delete started (or its confirmation opened) on this
  // item while Find Match or validation ran: the late result must not replace
  // the identity that mutation is using or that its dialog shows.
  const mutationInFlight = useCallback((itemId: string) => {
    const intent = confirmIntentRef.current;
    return (intent !== null && 'item' in intent && intent.item.id === itemId)
    || actionsRef.current[itemId]?.status === 'running'
    || runningJobItemIdsRef.current.has(itemId)
    || submittedItemIdsRef.current.has(itemId);
  }, []);

  const runSuggest = useCallback(async (item: ReviewItem) => {
    if (item.type === 'library_no_mb' && item.target_kind === 'item' && item.item_id) {
      // Singleton items are identified by recording, not release -- a
      // separate response shape (suggestions.mb_trackid, not
      // suggestion.mb_albumid) from the album/folder AI-suggest endpoints,
      // so this is handled as its own branch rather than forced into the
      // shared album-shaped path below.
      try {
        const response = await suggestItem(item.item_id);
        if (mutationInFlight(item.id)) { setSuggestOutcome(item.id, FIND_MATCH_NOT_APPLIED); return; }
        const s = response.suggestions ?? response.suggestion;
        const backendCandidate = backendSelectedRecordingCandidate(response, item);
        const mbTrackId = s?.mb_trackid || backendCandidate?.mb_trackid || '';
        setSuggestions((current) => ({ ...current, [item.id]: response }));
        if (mbTrackId) {
          setMbids((current) => ({ ...current, [item.id]: mbTrackId }));
        }
        const aiAvailable = s?.ai_available ?? response.ai_available;
        const notChecked = notCheckedReason(response);
        // Truthful status: a 200 with no recording candidate is NOT a success.
        setSuggestOutcome(item.id, {
          status: notChecked ? 'warning' : !mbTrackId ? 'warning' : aiAvailable === false ? 'warning' : 'success',
          // As for albums, the AI provider reason is shown once, in the AI
          // availability row, so this message only says AI was not used.
          message: notChecked
            ? notCheckedMessage(notChecked)
            : aiAvailable === false
              ? mbTrackId
                ? 'Recording evidence ready; AI ranking was not used (see AI availability). Review the recording evidence before attaching.'
                : 'No confident recording match found; AI ranking was not used (see AI availability).'
              // The server's free-text reason can quote provider output, so
              // only fixed sentences are shown.
              : mbTrackId
                ? 'Recording match evidence ready. Review the backend recording evidence before attaching.'
                : 'No confident recording match found.',
        });
      } catch (err) {
        const warning = findMatchBusyMessage(err) || optionalAiWarning(errorMessage(err));
        setSuggestOutcome(item.id, { status: warning ? 'warning' : 'error', message: warning || findMatchFailureMessage(err) });
      }
      return;
    }
    try {
      const response = item.album_id
        ? await suggestAlbum(item.album_id)
        : await suggestFolder(item.path || '');
      if (mutationInFlight(item.id)) { setSuggestOutcome(item.id, FIND_MATCH_NOT_APPLIED); return; }
      const suggestion = response.suggestion;
      const backendSelectedMatch = response.selected_match as unknown as SelectedMatch | undefined;
      setSuggestions((current) => ({ ...current, [item.id]: response }));
      if (backendSelectedMatch?.release_group_id) {
        setMbids((current) => ({ ...current, [item.id]: backendSelectedMatch.release_group_id }));
        setSelectedMatches((current) => ({ ...current, [item.id]: backendSelectedMatch }));
        delete targetPreviewKeysRef.current[item.id];
        setTargetPreviews((current) => { const next = { ...current }; delete next[item.id]; return next; });
      } else if (suggestion?.mb_valid && suggestion.mb_albumid) {
        // Generic MusicBrainz ID input (release group preferred, else a release).
        // Apply sends it as the representative release and derives the Release
        // Group separately -- it is never copied into a Release Group field.
        const mbidInput = suggestion.mb_releasegroupid || suggestion.mb_albumid || '';
        setMbids((current) => ({ ...current, [item.id]: mbidInput }));
        setSelectedMatches((current) => ({ ...current, [item.id]: buildAiSelectedMatch(suggestion) }));
        delete targetPreviewKeysRef.current[item.id];
        setTargetPreviews((current) => { const next = { ...current }; delete next[item.id]; return next; });
      }
      const aiAvailable = suggestion?.ai_available ?? response.ai_available;
      const notChecked = notCheckedReason(response);
      // Truthful status: a 200 with no selected match / no valid MB id is NOT a
      // success (it is "no candidate" / "manual review required"), so it must
      // not render a green success banner.
      const matched = Boolean(backendSelectedMatch?.release_group_id)
        || Boolean(suggestion?.mb_valid && suggestion.mb_albumid);
      setSuggestOutcome(item.id, {
        status: notChecked ? 'warning' : !matched ? 'warning' : aiAvailable === false ? 'warning' : 'success',
        // The provider reason is shown once, in the AI availability row of the
        // matching-safety panel, so this message only says AI was not used.
        message: notChecked
          ? notCheckedMessage(notChecked)
          : aiAvailable === false
            ? matched
              ? 'Matched using MusicBrainz and AcoustID only; AI ranking was not used (see AI availability). Verify the release-group ID before applying.'
              : 'No verified MusicBrainz match was selected; AI ranking was not used (see AI availability). Enter a MusicBrainz ID or try Find Match later.'
            : !matched
              ? NO_MB_MATCH_MESSAGE
              : backendSelectedMatch
                ? 'Match ready. Verify the release-group ID before applying.'
                : 'Find Match completed. Verify the release-group ID before applying.',
      });
    } catch (err) {
      const warning = findMatchBusyMessage(err) || optionalAiWarning(errorMessage(err));
      setSuggestOutcome(item.id, { status: warning ? 'warning' : 'error', message: warning || findMatchFailureMessage(err) });
    }
  }, [mutationInFlight, setSuggestOutcome]);

  const handleSuggest = useCallback(async (item: ReviewItem) => {
    if (suggestingRef.current.has(item.id)) return;
    suggestingRef.current.add(item.id);
    setSuggesting((current) => ({ ...current, [item.id]: true }));
    setSuggestOutcome(item.id, { status: 'idle', message: '' });
    try {
      await runSuggest(item);
    } finally {
      suggestingRef.current.delete(item.id);
      setSuggesting((current) => { const next = { ...current }; delete next[item.id]; return next; });
    }
  }, [runSuggest, setSuggestOutcome]);

  // Validates a typed MusicBrainz ID and applies the result. Returns the
  // backend's answer, or null when the ID was rejected or not applied (the
  // reason is already shown in plain words).
  const validateManualId = useCallback(async (
    item: ReviewItem, value: string, isStale?: () => boolean,
  ): Promise<ImportReviewManualIdResponse | null> => {
    // Each request owns the item's validation state until a newer one starts.
    const token = (validationTokensRef.current[item.id] ?? 0) + 1;
    validationTokensRef.current[item.id] = token;
    const superseded = () => validationTokensRef.current[item.id] !== token;
    // A stale answer (the user moved on or edited the ID) is dropped whole;
    // its "checking" state is cleared only while this request still owns it.
    const dropStale = () => {
      if (!superseded()) {
        setManualValidations((current) => { const next = { ...current }; delete next[item.id]; return next; });
      }
      return null;
    };
    if (!value) {
      setManualValidations((current) => ({ ...current, [item.id]: { status: 'error', message: INVALID_MBID_MESSAGE } }));
      return null;
    }
    setManualValidations((current) => ({
      ...current,
      [item.id]: { status: 'checking', message: 'Checking MusicBrainz ID…', statusLines: ['Checking MusicBrainz ID…'] },
    }));
    try {
      const response = await validateManualMusicBrainzId({
        review_item_id: item.id,
        musicbrainz_id: value,
        target_kind: item.target_kind,
        path: item.path || '',
        album_id: item.album_id || undefined,
        existing_album_id: existingAlbumId(item) || undefined,
        item_id: item.item_id || item.first_item_id || undefined,
      });
      if (superseded()) return null;
      if (isStale?.()) return dropStale();
      // Same rule as Find Match: never swap the identity under a running
      // mutation or an open confirmation for this item.
      if (mutationInFlight(item.id)) {
        setManualValidations((current) => ({
          ...current,
          [item.id]: {
            status: 'error',
            message: 'Validation finished while another action on this item was running, so its result was not applied. Validate the ID again once that action is done.',
          },
        }));
        return null;
      }
      if (item.target_kind === 'item') {
        const candidate = response.selected_recording_candidate;
        if (response.mb_trackid) setMbids((current) => ({ ...current, [item.id]: response.mb_trackid || value }));
        if (candidate) {
          setSuggestions((current) => ({
            ...current,
            [item.id]: {
              ok: true,
              suggestions: {
                mb_trackid: response.mb_trackid,
                selected_recording_candidate: candidate,
                recording_candidates: response.recording_candidates,
                reason: response.message,
              },
              recording_candidates: response.recording_candidates,
              selected_candidate: candidate,
              evidence: { ...(item.evidence ?? {}), selected_recording_candidate: candidate, recording_candidates: response.recording_candidates },
            },
          }));
        }
      } else if (response.selected_match) {
        const match = response.selected_match as unknown as SelectedMatch;
        setSelectedMatches((current) => ({ ...current, [item.id]: match }));
        setMbids((current) => ({ ...current, [item.id]: match.release_group_id || response.release_group_id || value }));
        setTargetPreviews((current) => { const next = { ...current }; delete next[item.id]; return next; });
        delete targetPreviewKeysRef.current[item.id];
      }
      setManualValidations((current) => ({
        ...current,
        [item.id]: {
          status: 'valid',
          message: response.message || 'Manual MusicBrainz ID validated.',
          statusLines: response.status_lines,
          musicbrainzUrl: response.musicbrainz_url,
          entityType: response.entity_type,
          releaseGroupCandidates: response.release_group_candidates,
          selectedRecordingCandidate: response.selected_recording_candidate,
        },
      }));
      // The outcome lives in manualValidations only: `actions` belongs to
      // mutations, and writing it here cleared a running mutation's status.
      return response;
    } catch (err) {
      if (superseded()) return null;
      if (isStale?.()) return dropStale();
      // HTTP 400 is the backend's "not a MusicBrainz ID" answer; its own text
      // is not shown, the meaning is.
      const message = (err as { httpStatus?: number } | null)?.httpStatus === 400
        ? INVALID_MBID_MESSAGE
        : plainRequestError(err, 'Validating the MusicBrainz ID');
      setManualValidations((current) => ({ ...current, [item.id]: { status: 'error', message } }));
      return null;
    }
  }, [mutationInFlight]);

  const startApply = useCallback((item: ReviewItem) => {
    if (isQualityUpgrade(item.evidence)) { setAction(item.id, { status: 'error', message: QUALITY_UPGRADE_IMPORT_REASON }); return; }
    // ARCH-030 C8: a carrier-backed recovery item imports into the pinned
    // destination album the card displays. Confirm + submit the carrier's
    // canonical Release Group, never the editable page-level mbid/selectedMatch
    // (which can be an unrelated title-collision candidate). The page-level
    // "enter an MBID" block does not apply here — the identity is already pinned
    // and the backend re-validates it in runApply.
    const recovery = getRecoveryIdentity(item);
    if (item.evidence?.recovery_carrier && recovery?.mbReleaseGroupId) {
      const rgid = recovery.mbReleaseGroupId;
      setConfirmIntent({
        kind: 'apply', item, mbid: rgid, entity: applyMbidEntity(item, rgid),
        snapshot: { mbid: rgid, targetPreviewState: currentTargetPreviewState(item, undefined, targetPreviews), suggestion: suggestions[item.id] },
      });
      return;
    }
    const mbid = (mbids[item.id] || '').trim();
    const sm = selectedMatches[item.id];
    const open = (id: string, match: SelectedMatch | undefined, previewState: TargetPreviewState | undefined) => {
      const blockReason = applyBlockReason(item, id, match, previewState);
      if (blockReason) { setAction(item.id, { status: 'error', message: blockReason }); return; }
      setConfirmIntent({
        kind: 'apply', item, mbid: id, entity: applyMbidEntity(item, id, match),
        snapshot: { mbid: id, selectedMatch: match, targetPreviewState: previewState, suggestion: suggestions[item.id] },
      });
    };
    if (item.target_kind !== 'item' && mbid && !knownAlbumMbid(item, mbid, sm)) {
      // A typed ID nobody validated: whether it is a Release or a Release
      // Group is unknown until MusicBrainz answers (#580). Validate it first
      // and build the dialog from that answer; a rejected ID opens nothing.
      const stale = staleInput(item.id, mbid);
      void validateManualId(item, mbid, stale).then((response) => {
        const match = response?.selected_match as SelectedMatch | undefined;
        if (!match || mutationInFlight(item.id)) return;
        open(match.release_group_id || response?.release_group_id || mbid, match, undefined);
      });
      return;
    }
    open(mbid, sm, currentTargetPreviewState(item, sm, targetPreviews));
  }, [mbids, mutationInFlight, selectedMatches, setAction, staleInput, suggestions, targetPreviews, validateManualId]);

  // Non-blocking: submit job, remove from queue immediately, poll in background
  const runApply = useCallback(async (item: ReviewItem, snapshot: ApplySnapshot) => {
    const { mbid } = snapshot;
    if (runningJobItemIdsRef.current.has(item.id)) return;
    setAction(item.id, { status: 'running', message: 'Starting backend job...' });
    // ARCH-030 C8: applySubmission drops the page-selected match for a
    // carrier-backed recovery item, so the decision below sees what is sent.
    const recovery = getRecoveryIdentity(item);
    const carrierBacked = Boolean(item.evidence?.recovery_carrier && recovery?.mbReleaseGroupId);
    const sm = carrierBacked ? undefined : snapshot.selectedMatch;
    const previewState = snapshot.targetPreviewState;
    // The backend decides (ARCH-005): the page's own check is an instant
    // mirror; this is the verdict. Unreachable backend = nothing starts.
    try {
      const response = await decideImportReviewRemote([{
        item,
        mbid,
        selected_match: sm ?? null,
        target_preview_state: previewState ?? null,
      }]);
      const verdict = response.decisions?.[0];
      if (!verdict || !verdict.can_apply) {
        setAction(item.id, {
          status: 'error',
          message: verdict?.apply_block_reason || 'The backend did not allow this action.',
        });
        return;
      }
    } catch {
      setAction(item.id, {
        status: 'error',
        message: 'Could not confirm this action with the backend; nothing was started.',
      });
      return;
    }
    // Exactly the request the confirmation dialog showed.
    const submission = applySubmission(item, snapshot);
    const { request } = submission;
    const label = actionLabel(item, sm, previewState?.preview);
    try {
      const started = await sendSubmission(request);
      if (request.kind === 'attach_recording' && (started as AttachRecordingResponse).changed === false) {
        setAction(item.id, { status: 'success', message: 'Recording ID already attached; no change needed.' });
        removeLocalItem(item);
        return;
      }
      // A 2xx without a job id does not say whether anything started.
      if (!started.job_id) { markOutcomeUnknown(item, label, submission.keepReviewAfterSuccess, request.kind); return; }
      startBackgroundJob(item, started.job_id, label, submission.keepReviewAfterSuccess, request.kind);
    } catch (err) {
      if (request.kind === 'attach_recording') {
        const body = apiErrorBody(err);
        if (body?.code === 'review_confirmation_required' && body.candidate) {
          setConfirmIntent({
            kind: 'attach_recording_confirm',
            item,
            mbid: request.recordingId,
            candidate: body.candidate as ReviewRecordingCandidate,
          });
          setAction(item.id, { status: 'idle', message: '' });
          return;
        }
      }
      if (startOutcomeUnknown(err)) {
        markOutcomeUnknown(item, label, submission.keepReviewAfterSuccess, request.kind);
        return;
      }
      setAction(item.id, actionError(err, 'Starting the job'));
    }
  }, [markOutcomeUnknown, removeLocalItem, setAction, startBackgroundJob]);

  // #813: open the explicit confirm dialog for a human-confirmed import of a
  // match the backend marked manual_import_allowed (correct album, every track
  // matched, 0 conflicts, Safe preview) but NOT automatically importable. The
  // dialog — not this call — authorizes the write.
  const startConfirmImport = useCallback((item: ReviewItem) => {
    const sm = selectedMatches[item.id];
    if (!sm || sm.manual_import_allowed !== true) return;
    const releaseGroupId = (sm.release_group_id || '').trim();
    const representativeReleaseId = (sm.representative_release_id || '').trim();
    if (!releaseGroupId || !representativeReleaseId) {
      setAction(item.id, { status: 'error', message: 'This match is missing the Release Group or representative release needed to import.' });
      return;
    }
    setConfirmIntent({
      kind: 'confirm_import', item, releaseGroupId, representativeReleaseId,
      selectedMatch: sm, targetPreviewState: currentTargetPreviewState(item, sm, targetPreviews),
    });
  }, [selectedMatches, setAction, targetPreviews]);

  // #813: the human-confirmed import itself. Bypasses the auto decision gate on
  // purpose — the confirm dialog IS the authorization (see spec #813) — and
  // posts the minimal controlled import-with-id body. queue_review keeps an
  // uncertain outcome in Review rather than failing; the job result (success /
  // already-in-library / error) is surfaced honestly by pollJobBackground.
  const runConfirmedImport = useCallback(async (
    item: ReviewItem,
    releaseGroupId: string,
    representativeReleaseId: string,
    sm: SelectedMatch,
    previewState?: TargetPreviewState,
  ) => {
    if (runningJobItemIdsRef.current.has(item.id)) return;
    setAction(item.id, { status: 'running', message: 'Starting confirmed import…' });
    // Exactly the request the confirmation dialog showed.
    const submission = confirmImportSubmission(item, releaseGroupId, representativeReleaseId, sm, previewState);
    const label = 'Confirm match & import';
    try {
      const started = await sendSubmission(submission.request);
      if (!started.job_id) { markOutcomeUnknown(item, label, submission.keepReviewAfterSuccess, 'import'); return; }
      startBackgroundJob(item, started.job_id, label, submission.keepReviewAfterSuccess, 'import');
    } catch (err) {
      if (startOutcomeUnknown(err)) {
        markOutcomeUnknown(item, label, submission.keepReviewAfterSuccess, 'import');
        return;
      }
      setAction(item.id, actionError(err, 'Starting the import'));
    }
  }, [markOutcomeUnknown, setAction, startBackgroundJob]);

  // Separate from runApply on purpose: a confirmed-review attach must only
  // ever be reachable through the explicit confirm dialog (see
  // ConfirmDialog's 'attach_recording_confirm' branch), never through the
  // same one-click path used for backend-declared-safe candidates.
  const runConfirmedAttach = useCallback(async (
    item: ReviewItem,
    mbid: string,
    candidate: ReviewRecordingCandidate,
    reason: string,
  ) => {
    if (!item.item_id || runningJobItemIdsRef.current.has(item.id)) return;
    setAction(item.id, { status: 'running', message: 'Starting backend job...' });
    const label = 'Attach recording ID (confirmed review)';
    try {
      const started = await confirmAttachRecording(item.item_id, mbid, candidate.decision_version || '', reason);
      if (started.changed === false) {
        setAction(item.id, { status: 'success', message: 'Recording ID already attached; no change needed.' });
        removeLocalItem(item);
        return;
      }
      if (!started.job_id) { markOutcomeUnknown(item, label, false, 'attach_recording'); return; }
      startBackgroundJob(item, started.job_id, label, false, 'attach_recording');
    } catch (err) {
      if (startOutcomeUnknown(err)) {
        markOutcomeUnknown(item, label, false, 'attach_recording');
        return;
      }
      setAction(item.id, actionError(err, 'Attaching the Recording ID'));
    }
  }, [markOutcomeUnknown, removeLocalItem, setAction, startBackgroundJob]);

  const requestDismiss = useCallback((item: ReviewItem) => {
    if (item.type === 'pending_ai' || item.type === 'skipped') { setConfirmIntent({ kind: 'dismiss', item }); return; }
    removeLocalItem(item);
  }, [removeLocalItem]);

  const requestDeleteFolder = useCallback((item: ReviewItem) => {
    if (!item.path) {
      setAction(item.id, { status: 'error', message: 'No source folder path is available for this review item.' });
      return;
    }
    // Open the confirm dialog immediately. Folder stats are best-effort extra
    // detail (file counts) and must NOT gate the dialog: getFolderStats scans
    // the folder on the backend, and over a slow or stalled mount that await
    // would leave the button doing nothing at all — no dialog, no error, no
    // spinner (#delete-folder-noop). Fetch stats in the background and fold
    // them into the open intent when they arrive.
    setConfirmIntent({ kind: 'delete_folder', item });
    void getFolderStats(item.path)
      .then((folderStats) => {
        setConfirmIntent((current) =>
          current && current.kind === 'delete_folder' && current.item.id === item.id
            ? { ...current, folderStats }
            : current,
        );
      })
      .catch(() => {
        // best-effort — the dialog is already shown without stats
      });
  }, [setAction]);

  const runDismiss = useCallback(async (item: ReviewItem) => {
    setAction(item.id, { status: 'running', message: 'Removing review item...' });
    try {
      if ((item.type === 'pending_ai' || item.type === 'skipped') && item.path) await deletePendingReview(item.path);
      removeLocalItem(item);
    } catch (err) {
      setAction(item.id, actionError(err, 'Removing the review item'));
    }
  }, [removeLocalItem, setAction]);

  const requestCleanupFiles = useCallback((item: ReviewItem) => {
    if (!item.path) {
      setAction(item.id, { status: 'error', message: 'No source folder path is available for this review item.' });
      return;
    }
    const sm = selectedMatches[item.id];
    const preview = currentTargetPreviewState(item, sm, targetPreviews)?.preview;
    const files = selectedCleanupSourceFiles(sm, preview);
    if (files.length < 1) {
      setAction(item.id, { status: 'error', message: 'No rejected or extra source files are selected for cleanup.' });
      return;
    }
    setConfirmIntent({ kind: 'cleanup_files', item, files, wrongAudio: hasWrongAudioCleanupMismatch(sm, preview) });
  }, [selectedMatches, setAction, targetPreviews]);

  // Sends exactly the files the user confirmed in the dialog. Always a
  // quarantine: the server cannot prove a file is rejected, so it never
  // deletes on this path (#380/#392); quarantined files can be restored.
  const runCleanupFiles = useCallback(async (item: ReviewItem, files: string[]) => {
    if (!item.path) return;
    setAction(item.id, { status: 'running', message: `Quarantining ${files.length} rejected file${files.length === 1 ? '' : 's'}...` });
    try {
      const result = await cleanupReviewFiles({
        path: item.path,
        review_item_id: item.id,
        files,
        action: 'quarantine_rejected',
        allow_delete: false,
      });
      const handled = (result.quarantined_count ?? 0) + (result.deleted_count ?? 0);
      setAction(item.id, { status: 'success', message: cleanupResultMessage(result) });
      if (result.pending_review_removed || result.remaining_audio_count === 0) {
        removeLocalItem(item);
      } else if (handled > 0) {
        void loadQueue(true);
      }
    } catch (err) {
      setAction(item.id, actionError(err, 'Quarantining the files'));
    }
  }, [loadQueue, removeLocalItem, setAction]);

  // REV-01: rejected-file cleanup never runs on view; only requestCleanupFiles -> confirm.

  const runDeleteFolder = useCallback(async (item: ReviewItem) => {
    if (!item.path) {
      setAction(item.id, { status: 'error', message: 'No source folder path is available for this review item.' });
      return;
    }
    setAction(item.id, { status: 'running', message: 'Deleting source folder from disk...' });
    try {
      const result = await deleteReviewFolder(item.path, isMusicLibraryPath(item.path), item.album_id);
      removeLocalItem(item);
      const message = deleteFolderResultMessage(result);
      setAction(item.id, { status: 'success', message });
      // The item leaves the list at once, so its card never shows the action
      // message; repeat it on the page status line.
      setCleanupMsg(message);
      void loadQueue(true);
    } catch (err) {
      setAction(item.id, actionError(err, 'Deleting the folder'));
    }
  }, [loadQueue, removeLocalItem, setAction]);

  const confirm = useCallback((reason?: string) => {
    const intent = confirmIntent;
    setConfirmIntent(null);
    if (!intent) return;
    if (intent.kind === 'apply') void runApply(intent.item, intent.snapshot);
    else if (intent.kind === 'confirm_import') {
      void runConfirmedImport(intent.item, intent.releaseGroupId, intent.representativeReleaseId, intent.selectedMatch, intent.targetPreviewState);
    }
    else if (intent.kind === 'dismiss') void runDismiss(intent.item);
    else if (intent.kind === 'cleanup_files') void runCleanupFiles(intent.item, intent.files);
    else if (intent.kind === 'attach_recording_confirm') {
      void runConfirmedAttach(intent.item, intent.mbid, intent.candidate, reason || '');
    } else if (intent.kind === 'revalidate') void handleRevalidateQueue(intent.ids);
    else if (intent.kind === 'clean_stale') void handleCleanupStale();
    else if (intent.kind === 'return_unknown') returnUnknownToReview(intent.item.id);
    else void runDeleteFolder(intent.item);
  }, [confirmIntent, handleCleanupStale, handleRevalidateQueue, returnUnknownToReview, runApply, runConfirmedImport, runCleanupFiles, runConfirmedAttach, runDeleteFolder, runDismiss]);

  const selectFilter = useCallback((nextFilter: QueueFilter) => {
    setFilter(nextFilter);
    onFilterChange?.(nextFilter);
  }, [onFilterChange]);

  const selectSourceFilter = useCallback((nextFilter: SourceFilter) => {
    setSourceFilter(nextFilter);
  }, []);

  const clearFilters = useCallback(() => {
    setFilter('all');
    setSourceFilter('all');
    setQuery('');
    setEvidenceOnly(false);
    setKind('all');
    onFilterChange?.('all');
  }, [onFilterChange]);

  const filterCounts = useMemo((): Record<QueueFilter, number> => {
    const nonSkipped = items.filter((i) => i.type !== 'skipped');
    const ready = nonSkipped.filter((i) => {
      const selectedMatch = selectedMatches[i.id];
      const previewState = currentTargetPreviewState(i, selectedMatch, targetPreviews);
      return shouldShowReadyBucket(i, mbids[i.id] ?? initialMbid(i), selectedMatch, previewState);
    }).length;
    const blocked = nonSkipped.filter((i) => {
      const selectedMatch = selectedMatches[i.id];
      const previewState = currentTargetPreviewState(i, selectedMatch, targetPreviews);
      return shouldShowBlockedBucket(i, mbids[i.id] ?? initialMbid(i), selectedMatch, previewState);
    }).length;
    const audioMismatch = nonSkipped.filter((i) => itemMatchBucket(i) === 'audio_mismatch').length;
    const failed = nonSkipped.filter((i) => itemMatchBucket(i) === 'failed').length;
    const noCand = nonSkipped.filter((i) => itemMatchBucket(i) === 'no_candidate').length;
    return {
      all: counts.all ?? total,
      pending_ai: counts.pending_ai ?? 0,
      skipped: counts.skipped ?? 0,
      ready,
      blocked,
      audio_mismatch: audioMismatch,
      no_candidate: noCand,
      failed,
    };
  }, [counts, items, mbids, selectedMatches, total, targetPreviews]);

  const sourceFilterCounts = useMemo((): Record<SourceFilter, number> => {
    const result = Object.fromEntries(originFilters.map((entry) => [entry.id, originCountFor(originCounts, entry.id)])) as Record<SourceFilter, number>;
    if (!result.all) result.all = originCounts.all ?? items.length;
    return result;
  }, [items.length, originCounts]);
  const pageStart = total ? Math.min(offset + 1, total) : 0;
  const pageEnd = Math.min(offset + REVIEW_PAGE_SIZE, total);
  const hasPrevPage = offset > 0;
  const hasNextPage = offset + REVIEW_PAGE_SIZE < total;
  const pageBucketFilter = filter !== 'all' && filter !== 'pending_ai' && filter !== 'skipped';
  const resultsAnnouncement = error
    ? ''
    : total === 0
      ? (debouncedQuery ? `No results for "${debouncedQuery}".` : 'No items.')
      : `Showing ${pageStart} to ${pageEnd} of ${total}${debouncedQuery ? ` results for "${debouncedQuery}"` : ''}.`;

  const statusFilterLabel = filters.find((entry) => entry.id === filter)?.label ?? 'All';
  const sourceFilterLabel = originLabel(sourceFilter);
  const activeFilterSummary = [sourceFilter !== 'all' ? sourceFilterLabel : '', filter !== 'all' ? statusFilterLabel : '']
    .filter(Boolean)
    .join(' + ');
  const hasExtraFilters = filter !== 'all' || sourceFilter !== 'all' || Boolean(query.trim()) || evidenceOnly || kind !== 'all';

  const moveToIndex = useCallback((nextIndex: number) => {
    if (visibleItems.length < 1) return;
    const clamped = Math.max(0, Math.min(visibleItems.length - 1, nextIndex));
    setCursor(clamped);
    setActiveItemId(visibleItems[clamped]?.id || '');
  }, [visibleItems]);
  const handlePrev = useCallback(() => moveToIndex(activeIndex - 1), [activeIndex, moveToIndex]);
  const handleNext = useCallback(() => moveToIndex(activeIndex + 1), [activeIndex, moveToIndex]);
  const handleSkip = useCallback(() => moveToIndex(activeIndex + 1), [activeIndex, moveToIndex]);

  // Stable per-item callbacks (avoid inline closures in the card render)
  const handleMbidChange = useCallback((value: string) => {
    if (!activeItem) return;
    const item = activeItem;
    setMbids((current) => ({ ...current, [item.id]: value }));
    setManualValidations((current) => ({
      ...current,
      [item.id]: value.trim()
        ? { status: 'idle', message: 'MusicBrainz ID changed. Validate ID before importing.' }
        : { status: 'idle', message: '' },
    }));
    setTargetPreviews((current) => { const next = { ...current }; delete next[item.id]; return next; });
    delete targetPreviewKeysRef.current[item.id];
  }, [activeItem]);

  const applyUseCandidate = useCallback((itemId: string, value: string) => {
    const item = { id: itemId };
    const next = typeof value === 'string' ? value : '';
    // Adopt the chosen id AND clear any stale selection/validation/preview for
    // this item across ALL target kinds (QA "Defect E"). Album targets used to
    // skip this clear, so a previous selectedMatch/validation/preview stayed and
    // the UI showed contradictory state. The explicit "Use this release" button
    // additionally auto-validates the chosen id (see ReviewCard.onUseAltCandidate),
    // which is what unblocks Import; Apply stays an explicit user action.
    setMbids((current) => ({ ...current, [item.id]: next }));
    setSelectedMatches((current) => {
      if (!current[item.id]) return current;
      const n = { ...current };
      delete n[item.id];
      return n;
    });
    setManualValidations((current) => {
      if (!current[item.id]) return current;
      const n = { ...current };
      delete n[item.id];
      return n;
    });
    setTargetPreviews((current) => { const n = { ...current }; delete n[item.id]; return n; });
    delete targetPreviewKeysRef.current[item.id];
  }, []);

  const handleUseCandidate = useCallback((value: string) => {
    if (!activeItem) return;
    // The carousel also calls this after an async tracklist fetch; never swap
    // the identity under a running mutation or an open confirmation. Hold it
    // and apply it once the item is no longer in flight.
    if (mutationInFlight(activeItem.id)) {
      (deferredSelectionsRef.current[activeItem.id] ??= []).push({ kind: 'use', value });
      return;
    }
    applyUseCandidate(activeItem.id, value);
  }, [activeItem, applyUseCandidate, mutationInFlight]);

  const applySelectMatch = useCallback((itemId: string, match: SelectedMatch) => {
    setSelectedMatches((c) => ({ ...c, [itemId]: match }));
    setMbids((c) => ({ ...c, [itemId]: match.release_group_id }));
    setManualValidations((c) => ({ ...c, [itemId]: { status: 'valid', message: 'Backend match selected from visible evidence.' } }));
    setTargetPreviews((c) => { const n = { ...c }; delete n[itemId]; return n; });
    delete targetPreviewKeysRef.current[itemId];
  }, []);

  const handleSelectMatch = useCallback((match: SelectedMatch) => {
    if (!activeItem) return;
    if (mutationInFlight(activeItem.id)) {
      (deferredSelectionsRef.current[activeItem.id] ??= []).push({ kind: 'select', match });
      return;
    }
    applySelectMatch(activeItem.id, match);
  }, [activeItem, applySelectMatch, mutationInFlight]);

  // Replay held selections when a confirmation closes (cancelled), a
  // mutation settles, or a job guard / submitted marker clears. Runs after the ref-sync effects declared above.
  useEffect(() => {
    for (const [itemId, ops] of Object.entries(deferredSelectionsRef.current)) {
      if (mutationInFlight(itemId)) continue;
      delete deferredSelectionsRef.current[itemId];
      for (const op of ops) {
        if (op.kind === 'use') applyUseCandidate(itemId, op.value);
        else applySelectMatch(itemId, op.match);
      }
    }
  }, [actions, confirmIntent, inFlightVersion, applySelectMatch, applyUseCandidate, mutationInFlight]);

  const handleFocusManualEntry = useCallback(() => {
    setManualFocusToken((value) => value + 1);
  }, []);

  const handleClearManualId = useCallback(() => {
    if (!activeItem) return;
    const item = activeItem;
    setMbids((current) => ({ ...current, [item.id]: '' }));
    setManualValidations((current) => {
      const next = { ...current };
      delete next[item.id];
      return next;
    });
    setSelectedMatches((current) => {
      const next = { ...current };
      delete next[item.id];
      return next;
    });
    setTargetPreviews((current) => { const next = { ...current }; delete next[item.id]; return next; });
    delete targetPreviewKeysRef.current[item.id];
  }, [activeItem]);

  const handleValidateManualId = useCallback(async (overrideValue?: string) => {
    if (!activeItem) return;
    // `overrideValue` lets "Use this release" validate the chosen id directly,
    // without waiting for the setMbids state update to flush. A click handler
    // can pass a SyntheticEvent here, so only a string override is honoured.
    const value = ((typeof overrideValue === 'string' ? overrideValue : mbids[activeItem.id]) ?? '').trim();
    await validateManualId(activeItem, value, staleInput(activeItem.id, value));
  }, [activeItem, mbids, staleInput, validateManualId]);

  // A layout effect, so the shortcut handler is swapped in the same commit that
  // shows a new list. With a passive effect, a key pressed right after a reload
  // still ran the previous render's handler and moved within the old list.
  useLayoutEffect(() => {
    // REV-15: the panel stays mounted while another Import tab is shown, so gate on `active`.
    if (!active) return;
    const handler = (e: KeyboardEvent) => {
      if (confirmIntent || isEditableTarget(e.target) || isCommandChord(e)) return;
      if (e.key === '[') { e.preventDefault(); handlePrev(); }
      if (e.key === ']') { e.preventDefault(); handleNext(); }
      if (e.key.toLowerCase() === 'i') { e.preventDefault(); handleFocusManualEntry(); }
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [active, confirmIntent, handleFocusManualEntry, handlePrev, handleNext]);

  return (
    <section className="flex flex-col gap-5">
      {missingIdsMode ? null : <ReconciliationReviewPanel />}
      {/* Counts + action bar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs">
          {!countsLoaded ? (
            <span role="status" className="text-graphite-200">{loading ? 'Loading counts…' : 'Counts unavailable'}</span>
          ) : null}
          {countsLoaded ? <span className="text-graphite-200">{total} total</span> : null}
          {countsLoaded && reloading ? <span role="status" className="text-muted">Updating…</span> : null}
          {countsLoaded && error ? <span className="text-amber-200">Counts may be out of date</span> : null}
          {activeJobHiddenCount ? <span className="text-graphite-200">{activeJobHiddenCount} active job hidden</span> : null}
          {!countsLoaded ? null : missingIdsMode ? (
            <>
              <span className="text-graphite-200">{kindCounts.album} album{kindCounts.album === 1 ? '' : 's'} without a Release or Release Group ID</span>
              <span className="text-graphite-200">{kindCounts.item} track{kindCounts.item === 1 ? '' : 's'} without a Recording ID</span>
            </>
          ) : (
            <>
              {(
                [
                  { id: 'pending_ai', label: 'need a match' },
                  { id: 'skipped', label: 'skipped' },
                ] as Array<{ id: ReviewItemType; label: string }>
              ).map(({ id, label }) => (
                <span key={id} className="text-graphite-200">
                  {countFor(counts, id)} {label}
                </span>
              ))}
              <Link to="/import?tab=missing-ids" className="text-sky-300 underline underline-offset-2">
                Library albums and tracks missing IDs are under Missing IDs
              </Link>
            </>
          )}
        </div>
        <div className="flex flex-col items-end gap-1.5">
          <div className="flex gap-2">
            {missingIdsMode ? null : (
              <>
                <Button
                  disabled={revalidateBusy || loading || revalidatePendingCount < 1}
                  size="small"
                  variant="outlined"
                  onClick={requestRevalidateQueue}
                  title="Re-check visible pending items; eligible items may be imported after you confirm"
                >
                  {revalidateBusy ? 'Revalidating…' : 'Revalidate & Import…'}
                </Button>
                <Button disabled={cleanupBusy || loading} size="small" variant="outlined" onClick={() => setConfirmIntent({ kind: 'clean_stale' })}>
                  {cleanupBusy ? 'Cleaning…' : 'Clean Stale…'}
                </Button>
              </>
            )}
            <Button variant="outlined" onClick={() => void loadQueue()} disabled={loading}>
              Refresh
            </Button>
          </div>
          {queueUpdatesAvailable ? (
            <span className="inline-flex items-center gap-2 text-xs font-medium text-graphite-200">
              {missingIdsMode ? 'Updates to this list are available.' : 'Review queue updates are available.'}
              <Button size="small" variant="text" onClick={() => void loadQueue()} disabled={loading}>Load updates</Button>
            </span>
          ) : null}
          {revalidateMsg ? <span className="text-xs text-graphite-200">{revalidateMsg}</span> : null}
          {cleanupMsg ? <span role="status" className="text-xs text-graphite-200">{cleanupMsg}</span> : null}
        </div>
      </div>

      {/* Filter / search card */}
      <Card variant="outlined" sx={{ borderRadius: 2, borderColor: 'rgba(148, 163, 184, 0.22)' }}>
        <CardContent>
          <div className="grid gap-4 lg:grid-cols-[1fr_auto] lg:items-center">
            <TextField
              label={missingIdsMode ? 'Search title, artist, album or path' : 'Search review queue'}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              size="small"
              fullWidth
            />
            {missingIdsMode ? null : (
              <div className="flex items-center justify-between gap-3 rounded border border-graphite-700 bg-graphite-850 px-3 py-2">
                <span className="text-sm font-medium text-graphite-200">Evidence only</span>
                <Switch
                  checked={evidenceOnly}
                  onChange={setEvidenceOnly}
                  className="group inline-flex h-7 w-12 items-center rounded-full bg-graphite-600 transition data-[checked]:bg-brass-500"
                >
                  <span className="size-5 translate-x-1 rounded-full bg-graphite-300 shadow transition group-data-[checked]:translate-x-6 group-data-[checked]:bg-graphite-950" />
                </Switch>
              </div>
            )}
          </div>
          {activeFilterSummary ? (
            <div className="mt-3 flex flex-wrap items-center gap-2 text-xs text-muted">
              <span>Active: {activeFilterSummary}</span>
              {hasExtraFilters ? (
                <Button size="small" variant="text" onClick={clearFilters}>Clear filters</Button>
              ) : null}
            </div>
          ) : hasExtraFilters ? (
            <div className="mt-3 flex justify-end">
              <Button size="small" variant="text" onClick={clearFilters}>Clear filters</Button>
            </div>
          ) : null}
          {missingIdsMode ? (
            <div className="mt-4 flex flex-wrap gap-2" role="group" aria-label="Missing ID kind">
              {missingKindFilters.map((entry) => (
                <Button
                  key={entry.id}
                  size="small"
                  variant={kind === entry.id ? 'contained' : 'outlined'}
                  aria-pressed={kind === entry.id}
                  onClick={() => setKind(entry.id)}
                >
                  {entry.label}{countsLoaded ? ` (${kindCounts[entry.id]})` : ''}
                </Button>
              ))}
            </div>
          ) : (
          <>
          <div className="mt-4 flex flex-wrap gap-2" role="group" aria-label="Review queue filter">
            {filters.map((entry) => {
              const count = filterCounts[entry.id];
              const active = filter === entry.id;
              if (count === 0 && !active) return null;
              return (
                <Button
                  key={entry.id}
                  size="small"
                  color={entry.id === 'failed' || entry.id === 'audio_mismatch' ? 'error' : entry.id === 'blocked' ? 'warning' : 'primary'}
                  variant={active ? 'contained' : 'outlined'}
                  aria-pressed={active}
                  onClick={() => selectFilter(entry.id)}
                >
                  {entry.label}{countsLoaded ? ` (${count})` : ''}
                </Button>
              );
            })}
          </div>
          {pageBucketFilter ? (
            <div className="mt-2 text-xs text-muted">
              This filter applies to the {items.length} item{items.length === 1 ? '' : 's'} on this page.
            </div>
          ) : null}
          <div className="mt-3 flex flex-wrap items-center gap-2" role="group" aria-label="Source filter">
            <span className="text-xs font-semibold text-muted">Source</span>
            {originFilters.map((entry) => {
              const count = sourceFilterCounts[entry.id];
              const active = sourceFilter === entry.id;
              if (entry.id !== 'all' && count === 0 && !active) return null;
              return (
                <Button
                  key={entry.id}
                  size="small"
                  color={active ? 'primary' : 'inherit'}
                  variant={active ? 'contained' : 'outlined'}
                  aria-pressed={active}
                  onClick={() => selectSourceFilter(entry.id)}
                >
                  {entry.label}{countsLoaded ? ` (${count})` : ''}
                </Button>
              );
            })}
          </div>
          </>
          )}
          {/* Screen readers hear page changes and search results (QA #395 F5). */}
          <div role="status" aria-live="polite" className="sr-only">
            {loading ? '' : resultsAnnouncement}
          </div>
          {total > REVIEW_PAGE_SIZE || offset > 0 ? (
            <nav aria-label="Pages" className="mt-3 flex flex-wrap items-center gap-2 text-xs text-muted">
              <span>Showing {pageStart}–{pageEnd} of {total}</span>
              <Button size="small" variant="outlined" disabled={!hasPrevPage || loading} onClick={() => setOffset(Math.max(0, offset - REVIEW_PAGE_SIZE))}>
                Previous page
              </Button>
              <Button size="small" variant="outlined" disabled={!hasNextPage || loading} onClick={() => setOffset(offset + REVIEW_PAGE_SIZE)}>
                Next page
              </Button>
            </nav>
          ) : null}
        </CardContent>
        {loading ? <LinearProgress /> : null}
      </Card>

      {error ? (
        <Alert severity="error">
          {sentences(
            `${missingIdsMode ? 'Could not load library albums and tracks missing MusicBrainz IDs' : 'Could not load the review queue'}: ${error}`,
            missingIdsMode ? 'This list is read from Beets; check the Beets status on the System page, then click Refresh.' : 'Click Refresh to try again.',
          )}
        </Alert>
      ) : null}

      {missingIdsMode ? <MissingIdsBatchPanel rows={items} onWritten={() => void loadQueue(true)} /> : null}

      {/* Background import status strip */}
      {Object.keys(backgroundJobs).length > 0 ? (
        <BackgroundJobsStrip
          jobs={backgroundJobs}
          onClearQueue={() => {
            setBackgroundJobs((prev) => {
              const next: Record<string, BgJob> = {};
              for (const [itemId, job] of Object.entries(prev)) {
                // An unknown outcome is kept: the job may still be running.
                if (isActiveBgJob(job) || isUnresolvedBgJob(job)) next[itemId] = job;
                else submittedItemIdsRef.current.delete(itemId);
              }
              persistSubmittedItemIds(submittedItemIdsRef.current);
              return next;
            });
            void loadQueue(true);
          }}
          onReconcileAll={() => {
            for (const [itemId, job] of Object.entries(backgroundJobsRef.current)) {
              if (job.status === 'status_unknown' || job.status === 'still_running') handleRetryJob(itemId);
            }
          }}
          onDismissJob={(itemId) =>
            setBackgroundJobs((prev) => { const n = { ...prev }; delete n[itemId]; return n; })
          }
          onRetryJob={handleRetryJob}
          onReturnUnknown={(itemId) => {
            const job = backgroundJobsRef.current[itemId];
            if (job) setConfirmIntent({ kind: 'return_unknown', item: job.item, jobId: job.jobId });
          }}
        />
      ) : null}

      {/* One-at-a-time queue */}
      {loading && !error && visibleItems.length === 0 ? (
        // Initial-load skeleton: the shelf rail and one entry plank in graphite,
        // so the queue has structure before data arrives instead of a blank gap.
        // Decorative only — the sr-only live region above announces load state.
        <div aria-hidden className="space-y-5">
          <div className="h-12 rounded-lg border border-graphite-700 bg-graphite-850 shadow-[inset_0_1px_0_rgba(246,240,231,0.05)] motion-safe:animate-pulse" />
          <div className="rounded-lg border border-graphite-700 bg-graphite-900 p-5 shadow-[inset_0_1px_0_rgba(246,240,231,0.05)]">
            <div className="flex flex-wrap gap-2">
              <div className="h-6 w-28 rounded-md bg-graphite-800 motion-safe:animate-pulse" />
              <div className="h-6 w-24 rounded-md bg-graphite-800 motion-safe:animate-pulse" />
              <div className="h-6 w-20 rounded-md bg-graphite-800 motion-safe:animate-pulse" />
            </div>
            <div className="mt-4 h-7 w-2/3 rounded bg-graphite-800 motion-safe:animate-pulse" />
            <div className="mt-2 h-4 w-1/3 rounded bg-graphite-800 motion-safe:animate-pulse" />
            <div className="mt-5 h-24 rounded bg-graphite-850 motion-safe:animate-pulse" />
          </div>
        </div>
      ) : !loading && !error && visibleItems.length === 0 ? (
        hasExtraFilters ? (
          <Alert severity="info">Nothing matches these filters{pageBucketFilter ? ' on this page' : ''}. Clear the filters to see everything.</Alert>
        ) : (
          <div
            role="status"
            className="rounded-lg border border-graphite-700 bg-graphite-900 px-6 py-10 text-center shadow-[inset_0_1px_0_rgba(246,240,231,0.05)]"
          >
            <div
              aria-hidden
              className="mx-auto flex h-11 w-11 items-center justify-center rounded-full border border-graphite-700 bg-graphite-850 text-lg font-semibold text-graphite-100"
            >
              ✓
            </div>
            <p className="mt-4 text-base font-semibold text-graphite-50">
              {missingIdsMode ? 'No library albums or tracks are missing MusicBrainz IDs.' : 'No more albums need review.'}
            </p>
          </div>
        )
      ) : visibleItems.length > 0 ? (
        <>
          {/* Queue position navigator — the shelf rail that holds the current entry */}
          <div className="flex items-center gap-2 rounded-lg border border-graphite-700 bg-graphite-850 px-3 py-2.5 shadow-[inset_0_1px_0_rgba(246,240,231,0.05)]">
            <button
              aria-label="Previous item"
              title="Previous [[]"
              className="flex h-8 w-8 items-center justify-center rounded text-graphite-100 transition hover:bg-graphite-700 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-300 disabled:cursor-not-allowed disabled:text-muted"
              disabled={activeIndex <= 0}
              onClick={handlePrev}
            >
              ←
            </button>
            <div className="min-w-0 flex-1 text-center">
              <div className="text-xs text-muted">
                {activeIndex + 1} of {visibleItems.length} shown · items {pageStart}–{pageEnd} of {total}
                {activeJobHiddenCount ? ` · ${activeJobHiddenCount} hidden by active jobs` : ''}
              </div>
              {activeItem ? (
                <div className="mt-0.5 truncate text-sm font-semibold text-graphite-50" title={itemTitle(activeItem)}>
                  {itemTitle(activeItem)}
                </div>
              ) : null}
            </div>
            <button
              aria-label="Next item"
              title="Next []]"
              className="flex h-8 w-8 items-center justify-center rounded text-graphite-100 transition hover:bg-graphite-700 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-300 disabled:cursor-not-allowed disabled:text-muted"
              disabled={activeIndex >= visibleItems.length - 1}
              onClick={handleNext}
            >
              →
            </button>
            <button
              className="rounded border border-graphite-400 px-3 py-1 text-xs font-medium text-graphite-100 transition hover:border-graphite-300 hover:text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-300 disabled:border-graphite-700 disabled:text-muted"
              disabled={activeIndex >= visibleItems.length - 1}
              onClick={handleSkip}
            >
              Skip
            </button>
          </div>

          {activeItem && possiblyImported.includes(activeItem.id) ? (
            <Alert
              severity="warning"
              data-testid="possibly-imported"
              action={(
                <Button size="small" color="inherit" onClick={() => clearPossiblyImported(activeItem.id)}>
                  Dismiss
                </Button>
              )}
            >
              Possibly already imported: this item was returned to review while its import's outcome was unknown. Check the Library for this album before you import it again.
            </Alert>
          ) : null}

          {activeItem?.evidence?.singleton?.source_file ? (
            <SingletonReviewActions
              key={`singleton-${activeItem.id}`}
              singleton={activeItem.evidence.singleton}
              onFinished={() => void loadQueue()}
            />
          ) : null}

          {/* Active review card — single item only */}
          {activeItem ? (
            <ReviewCard
              key={activeItem.id}
              item={activeItem}
              mbid={mbids[activeItem.id] ?? initialMbid(activeItem)}
              suggestion={suggestions[activeItem.id]}
              actionState={actions[activeItem.id]}
              selectedMatch={selectedMatches[activeItem.id]}
              targetPreviewState={currentTargetPreviewState(activeItem, selectedMatches[activeItem.id], targetPreviews)}
              manualValidation={manualValidations[activeItem.id]}
              manualFocusToken={manualFocusToken}
              onMbidChange={handleMbidChange}
              onUseCandidate={handleUseCandidate}
              onSelectMatch={handleSelectMatch}
              onFocusManualEntry={handleFocusManualEntry}
              onValidateManualId={handleValidateManualId}
              addMbidsState={activeItem.album_id ? addMbidsStates[activeItem.album_id] : undefined}
              onAddMbidsState={updateAddMbidsState}
              onAddMbidsClosed={clearAddMbidsState}
              onClearManualId={handleClearManualId}
              onSuggest={() => void handleSuggest(activeItem)}
              onApply={() => startApply(activeItem)}
              onConfirmImport={() => startConfirmImport(activeItem)}
              onDismiss={() => requestDismiss(activeItem)}
              onDeleteFolder={() => void requestDeleteFolder(activeItem)}
              onCleanupFiles={() => requestCleanupFiles(activeItem)}
              suggesting={Boolean(suggesting[activeItem.id])}
              suggestOutcome={suggestOutcomes[activeItem.id]}
              importJobActive={
                backgroundJobs[activeItem.id]?.status === 'running' ||
                backgroundJobs[activeItem.id]?.status === 'still_running'
              }
            />
          ) : null}
        </>
      ) : null}

      <ConfirmDialog
        intent={confirmIntent}
        onClose={() => setConfirmIntent(null)}
        onConfirm={confirm}
      />
    </section>
  );
}
