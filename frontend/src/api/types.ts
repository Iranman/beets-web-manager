import type { JobStatus } from '../types/api';

export type ReviewItemType = 'all' | 'pending_ai' | 'skipped' | 'library_no_mb';

export type ReviewOriginType =
  | 'all'
  | 'playlist'
  | 'batch_import'
  | 'manual_import'
  | 'downloads'
  | 'missing_track_acquisition'
  | 'cleanup_leftover'
  | 'unknown';

export type ReviewCounts = Partial<Record<ReviewItemType, number>>;
export type ReviewOriginCounts = Partial<Record<ReviewOriginType, number>>;

export interface ReviewQueueParams {
  limit?: number;
  offset?: number;
  status?: string;
  origin_type?: ReviewOriginType;
  search?: string;
  evidence_only?: boolean;
}

export interface ReviewCandidate {
  artist?: string;
  album?: string;
  year?: number | string;
  date?: number | string;
  mb_albumid?: string;
  mb_url?: string;
  mb_releasegroupid?: string;
  mb_releasegroupurl?: string;
  release_group_primary_type?: string;
  country?: string;
  formats?: string[];
  mediums?: Array<{ position?: number; format?: string; tracks?: number }>;
  format_summary?: string;
  is_vinyl?: boolean;
  status?: string;
  packaging?: string;
  label?: string;
  labels?: string[];
  catalog_numbers?: string[];
  label_entries?: Array<{ label?: string; catalog_number?: string }>;
  barcode?: string;
  cover_art?: boolean | null;
  front_art?: boolean | null;
  cover_art_count?: number;
  edition_count?: number;
  edition_alternates?: ReviewCandidate[];
  is_current?: boolean;
  tracks?: number;
  match_total?: number | string;
  acoustid_hits?: number;
  acoustid_release_hits?: number;
  score?: number | string;
}

export interface RecordingLocalEvidence {
  filename?: string;
  source_path?: string;
  title?: string;
  artist?: string;
  album?: string;
  albumartist?: string;
  year?: number | string;
  track?: number | string;
  disc?: number | string;
  duration?: string;
  duration_seconds?: number;
  mb_trackid?: string;
  mb_albumid?: string;
  mb_releasegroupid?: string;
  fingerprint_status?: string;
}

export interface RecordingLinkedRelease {
  mb_albumid?: string;
  mb_url?: string;
  album?: string;
  artist?: string;
  date?: string;
  year?: string;
  country?: string;
  status?: string;
  label?: string;
  mb_releasegroupid?: string;
  mb_releasegroupurl?: string;
  release_group_primary_type?: string;
  release_group_secondary_types?: string[];
  disc?: string;
  medium_position?: number | null;
  medium_format?: string;
  media_format?: string;
  track?: string;
  track_number?: string;
  track_position?: number | null;
  tracktotal?: string;
  tracks?: number;
  track_count?: number;
  duration_ms?: number | null;
  local_match?: {
    album_score?: number;
    artist_score?: number;
    year_score?: number;
    year_match?: boolean;
    year_delta?: number | null;
    total?: number;
  };
}

export interface RecordingMatchField {
  status?: 'yes' | 'no' | 'fuzzy' | 'conflict' | 'unknown' | 'tolerance';
  score?: number;
  local?: string;
  suggested?: string;
  delta_seconds?: number | null;
}

export interface RecordingMatchDecision {
  title_match?: RecordingMatchField;
  artist_match?: RecordingMatchField;
  album_match?: RecordingMatchField;
  year_match?: RecordingMatchField;
  duration_match?: RecordingMatchField;
  release_group_match?: RecordingMatchField;
  confidence_score?: number;
  safety_result?: string;
  /** Canonical backend decision (backend/matching/recording.py). The UI
   * displays these; it never recomputes eligibility from scores. */
  confidence_state?: 'confirmed' | 'strong_match' | 'review_recommended' | 'conflict' | 'insufficient_evidence' | string;
  identity_proof?: 'insufficient' | 'textual_support' | 'embedded_recording_id' | 'acoustid_recording_id' | 'multi_source_deterministic' | string;
  hard_conflicts?: string[];
  review_reasons?: string[];
  warnings?: string[];
  eligibility_reason?: string;
  action_eligibility?: { attach_without_review?: boolean; destructive_use?: boolean };
}

export interface ReviewRecordingCandidate {
  candidate_index?: number;
  candidate_type?: 'recording' | 'release' | 'release_group';
  mb_trackid?: string;
  mb_url?: string;
  musicbrainz_url?: string;
  title?: string;
  artist?: string;
  recording_title?: string;
  recording_artist?: string;
  album?: string;
  year?: string | number;
  release_title?: string;
  release_artist?: string;
  release_date?: string;
  release_year?: string | number;
  mb_albumid?: string;
  mb_albumids?: string[];
  mb_releasegroupid?: string;
  mb_releasegroupurl?: string;
  track_number?: string;
  medium_position?: number | null;
  country?: string;
  medium_format?: string;
  media_format?: string;
  duration?: string;
  source?: string;
  match_method?: string;
  score?: number | string;
  match_total?: number | string;
  confidence?: string;
  confidence_score?: number | null;
  acoustid_score?: number | null;
  score_breakdown?: Record<string, number | string>;
  selected_release?: RecordingLinkedRelease;
  linked_releases?: RecordingLinkedRelease[];
  same_recording_release_count?: number;
  matching_local_release_found?: boolean;
  decision?: RecordingMatchDecision;
  conflicts?: string[];
  warnings?: string[];
  review_required?: boolean;
  action_eligibility?: { attach_without_review?: boolean; destructive_use?: boolean };
  decision_version?: string;
  recommended_action?: string;
  requires_confirmation?: boolean;
  safety_result?: string;
  safety_key?: 'safe' | 'review' | 'conflict' | 'none' | string;
  reason?: string;
}
/** One of the five independent checks the album matching decision answers
 * (req-7). Mirrors backend/matching_contract.py `decision_dimensions`.
 * `ok` is descriptive only — `MatchingDecision.action_allowed` is the single
 * authorization field; a dimension never grants authority. Read-only. */
export interface MatchingDecisionDimension {
  ok?: boolean;
  status?: string;
  detail?: string;
}

/** The five serialized decision dimensions, surfaced separately so the UI can
 * show exactly which check passed or failed instead of one collapsed blob. */
export interface MatchingDecisionDimensions {
  identifier_syntax?: MatchingDecisionDimension;
  mb_entity_lookup?: MatchingDecisionDimension;
  album_identity_verification?: MatchingDecisionDimension;
  downloaded_recording_verification?: MatchingDecisionDimension;
  import_eligibility?: MatchingDecisionDimension;
}

/** Canonical album matching decision contract v3 (build_album_matching_decision
 * → backend/matching_contract.py `decision_payload`). The UI displays these; it
 * never recomputes eligibility from scores. `action_allowed` is the single
 * authorization field. Read-only. */
export interface MatchingDecision {
  action_allowed?: boolean;
  /** A person may confirm this match by hand (backend matching_contract); never an automatic grant. */
  manual_import_allowed?: boolean;
  explanation?: string;
  reason_code?: string;
  reason?: string;
  eligibility_reason?: string;
  recommended_action?: string;
  identity_proof?: string;
  identity_verified?: boolean;
  review_required?: boolean;
  confidence_score?: number | null;
  confidence_tier?: string;
  /** "release_group" (RG-derived) or "metadata" (slot-derived). */
  confidence_source?: string;
  safety_result?: string;
  safety_key?: string;
  conflicts?: string[];
  warnings?: string[];
  dimensions?: MatchingDecisionDimensions;
}

/** One provider's last classified call outcome since process start, from
 * backend/provider_boundary.py `provider_health()` (redacted: no URLs/keys).
 * Surfaced under `/api/health/detail` → `provider_health`. Read-only. */
export interface ProviderHealthRow {
  provider?: string;
  calls?: number;
  failures?: number;
  retries?: number;
  last_outcome?: string | null;
  last_status_code?: number | null;
  last_message?: string;
  last_reason?: string | null;
  last_success_at?: number | null;
  last_failure_at?: number | null;
}

/** Structured AI-provider status on an ai-suggest response (routes_library.py).
 * `configured` is env-var PRESENCE; `contributed`/`available` is whether AI
 * actually produced the suggestion. The UI must NEVER present AI confidence
 * when `contributed` is false (not run, or key rejected/unreachable). Read-only. */
export interface AiStatus {
  configured?: boolean;
  attempted?: boolean;
  contributed?: boolean;
  available?: boolean;
  unavailable_reason?: string;
  last_outcome?: string | null;
  last_status_code?: number | null;
}

/** Per expected (missing) recovery track with its download/verification status.
 * Mirrors backend/recovery_carrier.py `_per_track_status`. Read-only. */
export interface RecoveryTrackStatus {
  recording_id?: string;
  title?: string;
  disc?: number | string | null;
  position?: number | string | null;
  status?: 'imported' | 'verified' | 'downloaded' | 'pending' | string;
}

export interface ReviewPreflight {
  ok?: boolean;
  /** The tracklist heuristic alone passed; `ok` can still be false when the identity decision refuses. */
  tracklist_ok?: boolean;
  matches?: number;
  expected?: number;
  audio_count?: number;
  min_required?: number;
  match_ratio?: number;
  source_match_ratio?: number;
  artist_ok?: boolean;
  artist_score?: number;
  too_many_extras?: boolean;
  oversized_subset_complete?: boolean;
  acoustid_mismatch?: boolean;
  acoustid_target_hits?: number;
  acoustid_top_release?: string;
  acoustid_top_hits?: number;
  acoustid_release_hits?: Record<string, number>;
  release_title?: string;
  release_artist?: string;
  release_group?: string;
  error?: string;
  examples?: string[];
  reason?: string;
  /** Canonical album decision (build_album_matching_decision), contract v3. */
  matching_decision?: MatchingDecision | null;
}

export interface ReviewEvidence {
  /** Singleton import (beet import -s) Review row: the one file, its accepted
   * Recording ID (empty when AcoustID did not confirm one), the identity
   * decision, and, when the recording is on a library album, the
   * Import-with-ID body that attaches the file to that album. */
  singleton?: {
    source_file: string;
    mb_trackid?: string;
    release_group_ids?: string[];
    identity?: { mb_recording_id_candidate?: string; decision_reason?: string; [key: string]: unknown };
    attach?: ImportWithIdPayload & { selected_source_files: string[]; existing_album_id: number };
  };
  /** Batch import review rows (#394): where the folder stopped. */
  origin_step?: 'pre_import' | 'beets_partial' | 'beets_skip' | string;
  /** pre_import: symlinked_audio or unverifiable_folder. */
  conflict?: string;
  /** symlinked_audio: the links found. */
  symlinked_paths?: string[];
  /** unverifiable_folder: folders that could not be listed (may be empty). */
  unreadable_paths?: string[];
  /** beets_partial: paths Beets skipped while importing the rest. */
  skipped_paths?: string[];
  /** Where the folder came from; "qbittorrent" rows are seeding torrents (no Delete Folder). */
  source_mode?: string;
  /** origin_step quality_upgrade: same release group as a library album, higher-quality source. */
  duplicate_rule?: string;
  quality_upgrade?: {
    release_group_id?: string;
    library_album_ids?: number[];
    library_format?: string;
    source_format?: string;
  };
  top_candidates?: ReviewCandidate[];
  current?: RecordingLocalEvidence;
  recording_candidates?: ReviewRecordingCandidate[];
  selected_recording_candidate?: ReviewRecordingCandidate;
  missing_id_type?: string;
  fingerprint?: {
    /** "unavailable" means not checked (see unavailable_reason); "no_result"
     * is a real empty answer. */
    status?: string;
    unavailable_reason?: string;
    acoustid_status?: string;
    score?: number;
    acoustid_id?: string;
    mb_trackid?: string;
    mb_releasegroupid?: string;
  };
  preflight?: ReviewPreflight | null;
  /** Full deterministic FolderIdentity for a beets-skip Review row (ai_service).
   * ARCH-005: `auto_import.eligible` here is the primary authority for the
   * Review "ready" bucket; eligible=false is an explicit refusal. */
  deterministic_decision?: { auto_import?: { eligible: boolean; reasons: string[] } } | null;
  /** Missing-track recovery (ARCH-030): structured identity of the existing
   * album this staged download is being recovered into. Read-only. */
  recovery_carrier?: RecoveryCarrierIdentity;
  folder?: {
    path?: string;
    guessed_artist?: string;
    guessed_album?: string;
    guessed_year?: string;
    track_count?: number;
    nested_audio_count?: number;
    track_titles?: string[];
    filenames?: string[];
  };
}

/** PR3/Lane C: per-track matched/failed/why for one ranked alt-candidate,
 * projected from the stored track_alignment (serialize_review_alt_candidates).
 * A pure projection of already-stored evidence — never a MusicBrainz round-trip.
 * The live, authoritative per-track view for a SELECTED release stays
 * GET /api/candidates/<id>/tracks. */
export interface ReviewAltCandidatePerTrack {
  /** 1-based release position, or null for an unmatched local file. */
  position: number | null;
  local_title: string;
  mb_title: string;
  recording_id: string;
  /** e.g. matched / fuzzy / unmatched_local / missing. */
  status: string;
  acoustid_status: string;
  is_deterministic: boolean;
  /** Human-readable why (conflicts/warnings, or why a track is missing/extra). */
  reason: string;
}

/** PR3/Lane C: one ranked Release-Group candidate the deterministic identifier
 * already produced, reshaped for the Review UI by serialize_review_alt_candidates.
 * Rendered in the given deterministic order — never re-sorted by the frontend. */
export interface ReviewAltCandidate {
  release_group_id: string;
  representative_release_id: string;
  deterministic_rank: number;
  ai_rank?: number | null;
  /** Canonical 0..1 match score read from the representative release. */
  score: number;
  /** The auto-import verdict for THIS candidate: true = validated/importable,
   * false = a suggestion that was not validated. */
  action_allowed: boolean;
  /** Why this candidate still needs review (empty when action_allowed). */
  review_reasons: string[];
  conflicts: string[];
  coverage: { local_tracks_verified: number; local_tracks_total: number };
  sources: string[];
  edition_match: string[];
  mb_release_url: string;
  mb_release_group_url: string;
  /** True only for the single best verified Release Group in this set. */
  is_best_verified: boolean;
  per_track?: ReviewAltCandidatePerTrack[];
}

/** PR3/Lane C: the ranked alt-candidate contract on a pending_ai review row
 * (routes_import serialize_review_alt_candidates). `auto_import` is the folder's
 * authoritative deterministic verdict (the "why"); candidates are ordered. */
/** Folder completeness projected from the top candidate's stored per-track
 * alignment (backend `_alt_completeness`). `incomplete` means release tracks are
 * missing locally (an incomplete download); `summary` is the ready human phrase,
 * e.g. "Incomplete download — 1 of 14 tracks present". */
export interface ReviewAltCompleteness {
  tracks_present: number;
  tracks_total: number;
  extra_files: number;
  /** Local files placed on a release slot whose evidence contradicts it; not counted as present. */
  conflict_files?: number;
  incomplete: boolean;
  summary: string;
}

export interface ReviewAltCandidates {
  best_verified_release_group_id: string;
  auto_import: { eligible: boolean | null; reasons: string[] };
  /** Present on rows served by GET /api/import/review-queue; older cached rows
   * may omit it, so treat it as optional. */
  completeness?: ReviewAltCompleteness;
  candidates: ReviewAltCandidate[];
}

export interface ReviewItem {
  id: string;
  type: Exclude<ReviewItemType, 'all'>;
  status?: string;
  status_key?: string;
  blocked_reason?: string;
  blocked_next_action?: string;
  title?: string;
  artist?: string;
  album?: string;
  albumartist?: string;
  year?: number | string;
  track?: number | string;
  disc?: number | string;
  duration?: string;
  duration_seconds?: number;
  album_id?: number;
  first_item_id?: number;
  item_id?: number;
  /** For type "library_no_mb": "item" means this is a singleton (no album
   * row) needing a recording ID, not a release ID like the album case. */
  target_kind?: 'album' | 'item';
  tracks?: number;
  path?: string;
  folder?: string;
  folder_name?: string;
  confidence?: string;
  reason?: string;
  mb_albumid?: string;
  mb_trackid?: string;
  mb_releasegroupid?: string;
  mb_releasegroupurl?: string;
  mb_url?: string;
  mb_valid?: boolean;
  /** Review queue: set only when the release-art cache already holds this release group's cover. */
  cover_art_url?: string;
  /** Deterministic auto-import verdict (backend decide_auto_import); ARCH-005
   * single authority for the Review "ready" bucket. eligible=false is an
   * explicit refusal (reasons e.g. release_lookup_failed, no_release_group_verified). */
  auto_import?: { eligible: boolean; reasons: string[] };
  missing_id_type?: string;
  /** Missing IDs album rows: "missing_release_group" when the album has a Release ID but no Release Group. */
  missing_reason?: 'missing_release_group' | 'missing_release_id' | string;
  /** Missing IDs album rows: the album's current Release ID (may be empty). */
  current_mb_albumid?: string;
  existing_album_ids?: number[];
  existing_album_id?: number;
  sort_ts?: number;
  evidence?: ReviewEvidence;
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
  /** ARCH-034: the stored AI suggestion's folder_signature no longer matches
   * the folder's current contents, so it should be re-run (Find Match) before
   * trusting it. Apply still requires its own fresh match/preview regardless. */
  suggestion_stale?: boolean;
  suggestion?: AiSuggestion;
  origin_type?: ReviewOriginType;
  origin_label?: string;
  origin_id?: string;
  source_playlist_id?: string;
  source_playlist_name?: string;
  source_batch_id?: string;
  source_folder?: string;
  created_by_workflow?: string;
  /** Missing-IDs rows: a Pending Review folder already claims this album. */
  in_import_review?: boolean;
  /** PR3/Lane C: ranked alternative candidates (best verified + why +
   * alternatives, with per-track from stored evidence) projected on each
   * pending_ai row by serialize_review_alt_candidates. Already ranked. */
  alt_candidates?: ReviewAltCandidates;
}

export interface ReviewQueueResponse {
  ok: true;
  items: ReviewItem[];
  /** Rows matching every filter (the whole filtered list, not this page). */
  total: number;
  offset?: number;
  limit?: number;
  counts: ReviewCounts;
  origin_counts?: ReviewOriginCounts;
  /** Set when the requested status moved elsewhere (status=library_no_mb). */
  moved_to?: string;
}

export type LibraryMissingMbKind = 'all' | 'album' | 'item';

export interface LibraryMissingMbParams {
  kind?: LibraryMissingMbKind;
  search?: string;
  offset?: number;
  /** Server maximum is 500. */
  limit?: number;
  sort?: 'added_desc' | 'added_asc' | 'artist' | 'title';
}

/** GET /api/library/missing-mb-ids: library albums with no Release ID or no Release Group and
 * singleton tracks with no Recording ID (rows of type "library_no_mb"). */
export interface LibraryMissingMbResponse {
  ok: true;
  items: ReviewItem[];
  /** Rows after search and kind (the whole list, not this page). */
  total: number;
  offset: number;
  limit: number;
  /** Per kind, after the search filter. */
  counts: { all: number; album: number; item: number };
}

/** Missing IDs batch fix (#399). The server proves each row; the UI only shows its decision. */
export type MissingMbBatchPreviewPayload =
  | { ids: string[] }
  | { kind: LibraryMissingMbKind; search?: string; limit: number };

export interface MissingMbBatchStartResponse extends ApiOkResponse {
  job_id: string;
  /** Preview: number of rows selected. */
  rows?: number;
  transaction_id?: string;
  /** Set when the start was followed to a job that was already running (409). */
  already_running?: boolean;
}

export type MissingMbWrite = { mb_releasegroupid?: string; mb_albumid?: string; mb_trackid?: string };

export interface MissingMbPreviewRow {
  row_id: string;
  kind: 'album' | 'item' | '';
  target_id: number;
  proven: boolean;
  status: 'proven' | 'needs_review';
  reasons: string[];
  write: MissingMbWrite;
  /** Fixed user-facing text from the server. */
  message: string;
  evidence?: {
    /** Album ids that already hold the proposed release group. */
    release_group_held_by?: number[];
    /** Another selected album proves the same release group. */
    duplicate_in_batch?: boolean;
    /** "release_group": only the Release Group is filled; the Release ID is kept. */
    fill?: string;
    release_id?: string;
    release_group_from_release?: string;
  } & Record<string, unknown>;
}

export interface MissingMbPreviewResult {
  ok: boolean;
  /** null when no row was proven: there is nothing to apply. */
  transaction_id: string | null;
  confirm_token: string | null;
  counts: { rows: number; proven: number; needs_review: number };
  rows: MissingMbPreviewRow[];
}

export type MissingMbApplyRowStatus =
  | 'written' | 'already_set' | 'evidence_changed' | 'no_longer_proven' | 'evidence_unavailable'
  | 'write_failed' | 'recovery_required' | 'cancelled' | 'not_attempted';

export interface MissingMbApplyRow {
  row_id: string;
  kind: 'album' | 'item' | '';
  target_id: number;
  status: MissingMbApplyRowStatus | string;
  message: string;
  write: MissingMbWrite;
  transaction_ids?: string[];
  reasons?: string[];
}

export interface MissingMbApplyResult {
  ok: boolean;
  transaction_id: string;
  status: 'Completed' | 'Failed' | 'Recovery Required' | 'Cancelled' | string;
  counts: Record<string, number>;
  rows: MissingMbApplyRow[];
  code?: string;
  error?: string;
}

export interface ApiOkResponse {
  ok: boolean;
  error?: string | null;
}

/** A non-blocking problem setup completed with (e.g. `musicbrainz_not_loaded`). */
export interface SetupCompleteWarning {
  id: string;
  severity: string;
  message: string;
}

/** POST /api/setup/complete. */
export interface SetupCompleteResponse extends ApiOkResponse {
  message?: string;
  warnings?: SetupCompleteWarning[];
}

/** Missing-track recovery sweep counts (#762). Canonical names are duplicated
 * with the raw advancer names (examined=scanned, recovered=handed_off,
 * still_unresolved=kept_review); bind either. All optional: the status is `{}`
 * before the first sweep, and the UI treats a missing count as 0. */
export interface RecoveryAdvanceCounts {
  examined?: number;
  scanned?: number;
  missing_found?: number;
  recovery_attempted?: number;
  recovered?: number;
  handed_off?: number;
  still_unresolved?: number;
  kept_review?: number;
  newly_review?: number;
  skipped?: number;
  skipped_unchanged?: number;
  adopted?: number;
  removed?: number;
}

/** Rolling status of the missing-track recovery advancer (#762), also carried
 * as a recovery-advance Job's result. `{}` before the first run. */
export interface RecoveryAdvanceStatus {
  last_run?: number;
  trigger?: 'scheduled' | 'manual';
  changes_made?: boolean;
  needs_attention?: boolean;
  error?: string;
  next_scheduled_check?: number | null;
  counts?: RecoveryAdvanceCounts;
  summary?: Record<string, unknown>;
  log?: string[];
}

export interface RecoveryAdvanceStatusResponse extends ApiOkResponse {
  has_run: boolean;
  status: RecoveryAdvanceStatus;
}
export type TransactionStatus =
  | 'Pending'
  | 'Preview'
  | 'Approved'
  | 'Running'
  | 'Completed'
  | 'Cancelled'
  | 'Failed'
  | 'Rolled Back'
  | 'Partially Rolled Back';

export interface TransactionConfidence {
  overall?: number | null;
  ai?: number | null;
  acoustid?: number | null;
  musicbrainz?: number | null;
  artwork?: number | null;
}

export interface TransactionRollback {
  available: boolean;
  reason?: string;
  // Server-computed: would POST /api/transactions/<id>/rollback accept it now
  // (#228). Optional because older backends do not send it.
  allowed?: boolean;
  allowed_code?: string;
  allowed_reason?: string;
}

export interface TransactionCounts {
  items?: number;
  files?: number;
  changes?: number;
  warnings?: number;
  errors?: number;
  [key: string]: number | undefined;
}

export interface TransactionSummary {
  id: string;
  created_at: number;
  updated_at: number;
  initiating_user?: string;
  originating_job?: string | null;
  operation_type: string;
  status: TransactionStatus | string;
  dry_run: boolean;
  summary: string;
  reason?: string;
  source?: string;
  confidence: TransactionConfidence;
  counts: TransactionCounts;
  rollback: TransactionRollback;
  metadata?: Record<string, unknown>;
}

export interface TransactionMetadataDiffRow {
  field: string;
  old?: unknown;
  new?: unknown;
  changed?: boolean;
}

export interface TransactionFilesystemChange {
  operation?: string;
  old?: string;
  new?: string;
}

export interface TransactionChange {
  id?: string;
  operation?: string;
  artist?: string;
  album?: string;
  track?: string;
  current_metadata?: Record<string, unknown>;
  new_metadata?: Record<string, unknown>;
  metadata_diff?: TransactionMetadataDiffRow[];
  filesystem?: TransactionFilesystemChange[];
  artwork?: Record<string, unknown>;
  confidence?: TransactionConfidence;
  reason?: string;
  source?: string;
  warnings?: string[];
  errors?: string[];
}

/** Server-owned cancel eligibility (#356). `mode: "transaction"` cancels the
 * record (200); `mode: "engine"` asks Beets to stop the sync (202). `reason`
 * is operator-facing text; branch on `allowed`/`mode`, not on `reason`. */
export interface TransactionCancel {
  allowed: boolean;
  mode: 'transaction' | 'engine' | null;
  code: string;
  reason: string;
  engine_operation_id?: string;
}

export interface TransactionDetail extends TransactionSummary {
  /** Only the detail GET has it; older servers omit it. */
  cancel?: TransactionCancel;
  changes: TransactionChange[];
  changes_total: number;
  changes_offset?: number;
  changes_limit?: number;
  logs?: string[];
  backup?: Record<string, unknown>;
  result_summary?: Record<string, unknown>;
}

export interface TransactionListResponse {
  ok: boolean;
  transactions: TransactionSummary[];
  total: number;
}

export interface TransactionDetailResponse {
  ok: boolean;
  transaction: TransactionDetail;
  /** Rollback results: items restored, of which `adopted` were already back
   * after an interrupted earlier rollback (no move was needed). */
  restored?: number | unknown[];
  adopted?: number;
  /** Composite-family rollback counts (changes undone / not undone). */
  rollback_ok?: number;
  rollback_failed?: number;
  status?: string;
  /** Cancel of a running library sync: engine_cancelling (202). */
  code?: string;
  /** Confirmed-import rollback (Q1b-D12): where the files went and which
   * now-empty folders were removed. */
  quarantine_dir?: string;
  pruned_dirs?: string[];
  /** Whether the source folder went back to the Review queue. The backend is
   * adding it; absent means not reported. */
  returned_to_review?: boolean;
}

/** GET /api/transactions/<id>/rollback-preview (Q1b-D11). `preview` is null
 * for families without a preview executor (only confirmed imports have one). */
export interface TransactionRollbackPreview {
  ok: boolean;
  error?: string;
  supported?: boolean;
  album_id?: number;
  album_present?: boolean;
  album?: { albumartist?: string; album?: string };
  items?: number;
  /** False: the album changed since the import, so the rollback will refuse. */
  membership_matches?: boolean;
  move_files?: boolean;
  files?: string[];
  art?: string;
  quarantine_root?: string;
  folders_removed_if_empty?: string[];
  /** False: Beets' dry run did not run, so files are the live tracks and art/folders are not claimed. */
  plan_exact?: boolean;
  /** Set when the rollback will refuse; the message says why. Empty otherwise. */
  refusal_code?: string;
  refusal_message?: string;
  /** In-place import: the tags written into the files stay after rollback. */
  tags_remain?: boolean;
}

export interface TransactionRollbackPreviewResponse {
  ok: boolean;
  transaction_id: string;
  rollback: TransactionRollback;
  preview: TransactionRollbackPreview | null;
}

export interface TransactionSettings {
  enabled: boolean;
  backups_enabled: boolean;
  rollback_enabled: boolean;
  backup_retention_days: number;
  automatic_approval_threshold: number;
  require_review_below_threshold: boolean;
  maximum_undo_history: number;
  dry_run_by_default: boolean;
}

export interface TransactionSettingsResponse {
  ok: boolean;
  settings: TransactionSettings;
}

export interface SetupPathCheck {
  path: string;
  exists: boolean;
  /** Overall usability: exists AND is a dir AND readable (AND writable where required).
   * False means the path is configured but not usable (e.g. not mounted into the container). */
  ok?: boolean;
  readable?: boolean;
  writable?: boolean;
  error?: string;
}

export interface SetupFirstRunRequest {
  username?: string;
  password?: string;
}

export interface SetupFirstRunResponse {
  ok: boolean;
  message?: string;
  error?: string;
  unmet_requirements?: string[];
}

export interface SetupAccountRequest {
  current_password: string;
  username?: string;
  password?: string;
}

export interface SetupAccountResponse {
  ok: boolean;
  message?: string;
  error?: string;
  unmet_requirements?: string[];
  username?: string;
  username_changed?: boolean;
  password_changed?: boolean;
}

export interface AuthMeResponse {
  ok: boolean;
  authenticated: boolean;
  username: string;
  first_run_required?: boolean;
  setup_complete?: boolean;
  auth_disabled?: boolean;
}

export interface LoginRequest {
  username?: string;
  password?: string;
  remember?: boolean;
}

export interface LoginResponse {
  ok: boolean;
  username?: string;
  message?: string;
  error?: string;
}

export interface LogoutResponse {
  ok: boolean;
  message?: string;
  error?: string;
}

export interface SetupTestBeetsResponse {
  ok: boolean;
  status: 'connected' | 'failed' | string;
  version?: string;
  beets_version?: string;
  beetsdir?: string;
  message?: string;
  error?: string;
  /** Integration plugin (/webmanager/status) handshake, tested independently of the primary stock Beets read test. */
  plugin_status?: {
    ok: boolean;
    beets_version?: string;
    plugin_version?: string;
    protocol_version?: string;
    library_ready?: boolean;
    error?: string;
  };
  /** Legacy mutation transport (temporary during migration) -- informational only, never affects `ok` above. */
  legacy_mutation_status?: {
    available: boolean;
    beets_version?: string;
    beetsdir?: string;
    message?: string;
  };
}

export interface SetupStatusResponse {
  ok: boolean;
  status: 'ready' | 'warning' | string;
  version: string;
  /** Git revision the image was built from; 'unknown' when not stamped. */
  revision?: string;
  demo_mode: boolean;
  setup_complete: boolean;
  first_run?: {
    required: boolean;
  };
  blocking_reasons: string[];
  paths: {
    config: SetupPathCheck;
    music_library: SetupPathCheck;
    downloads: SetupPathCheck;
    beets_config: Pick<SetupPathCheck, 'path' | 'exists'>;
  };
  fpcalc: {
    available: boolean;
    path: string;
    /** available | missing | unknown (Beets unavailable). Older servers omit it. */
    state?: string;
  };
  beets?: {
    available: boolean;
    path?: string;
    version?: string;
    configured_plugins?: string[];
    pluginpath?: string[];
    plugin_failures?: string[];
    /** Exit code of the supported plugin-loader probe (`beet -c <config>
     * -vv version`) -- kept under its original name for compatibility, but
     * it no longer reflects an unsupported `beet plugins` command. */
    plugins_returncode?: number | null;
    plugin_loader_returncode?: number | null;
    plugin_loader_ok?: boolean;
    plugin_loader_timed_out?: boolean;
    plugin_loader_error?: string;
    replaygain_backend?: string;
    replaygain_command?: string;
    discogs_token_configured?: boolean;
    listenbrainz_token_configured?: boolean;
    engine_release?: string;
    engine_revision?: string;
    control_api_version?: number | null;
    engine_compatibility?: {
      compatible: boolean;
      state: string;
      engine_release?: string;
      engine_revision?: string;
      control_api_version?: number | null;
      expected_release?: string;
      expected_api_version?: number;
      message?: string;
    };
  };
  auth: {
    token_configured: boolean;
    token_auto_generated: boolean;
    password_configured: boolean;
    password_auto_generated?: boolean;
    username?: string;
    first_run_required?: boolean;
  };
  integrations: Record<string, {
    configured: boolean;
    required: boolean;
    state?: 'configured' | 'not_configured' | 'installed_but_disabled' | 'dependency_plugin_missing' | 'plugin_loader_failed' | 'connection_test_failed' | 'connected' | 'unavailable' | string;
    note?: string;
    detail?: string;
    /** "service" (MusicBrainz, AcoustID, AI, Plex, ...) vs "beets_plugin"
     * (fetchart, embedart, mbsync, ...) -- lets the UI render external
     * services and togglable Beets plugins as visually distinct groups
     * instead of one flat list. */
    category?: 'service' | 'beets_plugin' | string;
    /** musicbrainz only: why Beets did not load it; null when connected. */
    cause?: MusicbrainzCause | null;
  }>;
  plugins?: BeetsPluginsReport;
  plugins_ready?: boolean;
}

export interface PluginHealthStatus {
  name: string;
  display_name: string;
  category: 'REQUIRED' | 'OPTIONAL' | 'INTEGRATION';
  plugin_type: 'builtin' | 'bundled' | 'third_party';
  description: string;
  installed: boolean;
  enabled: boolean;
  loaded: boolean;
  healthy: boolean;
  binaries?: Record<string, boolean>;
  python_packages?: Record<string, boolean>;
  commands_available?: Record<string, boolean>;
  template_fields_available?: Record<string, boolean>;
  errors?: string[];
  note: string;
  /** musicbrainz only: why Beets did not load it; null otherwise. Read this, never `note`. */
  cause?: MusicbrainzCause | null;
}

/** Why Beets did not load musicbrainz (backend/beets_plugins.py musicbrainz_cause). */
export type MusicbrainzCause = 'not_listed' | 'disabled_plugins' | 'enabled_false' | 'listed_not_loaded' | 'config_invalid';

/** GET /api/setup/plugins/recommended[?plugins=a,b]: with `plugins`, missing/would_change/diff
 * describe exactly what the apply for that list writes; an unknown name is a 400. */
export interface RecommendedPluginsPreview {
  recommended: string[];
  configured: string[];
  missing: string[];
  would_change: boolean;
  diff: string;
  /** Send back to apply: config.yaml changed since this preview is a 409 (config_revision_conflict). */
  revision: string;
}

/** POST /api/setup/plugins/recommended/apply {plugins: [...]}. */
export interface RecommendedPluginsApplyResponse {
  ok: boolean;
  changed: boolean;
  added: string[];
  backup: string | null;
  restart_required: boolean;
  /** The restart instruction; present whenever restart_required is true. */
  message?: string;
}

export interface BeetsPluginsReport {
  ok: boolean;
  all_required_healthy: boolean;
  /** Verification itself could not run: plugin state is unknown, never ready (#892 G6). */
  verification_failed?: boolean;
  required_count: number;
  required_healthy_count: number;
  plugins: PluginHealthStatus[];
  categories: {
    required: PluginHealthStatus[];
    optional: PluginHealthStatus[];
    integration: PluginHealthStatus[];
  };
  summary: {
    total: number;
    healthy: number;
    errors: string[];
  };
  provisioned_files?: string[];
  config_updated?: boolean;
  message?: string;
  error?: string;
}

/** Response from POST /api/setup/auth-token/regenerate. `token` is the
 * plaintext value and is returned exactly once, here -- every other read of
 * BEETS_WEB_AUTH_TOKEN (GET /api/setup/env) is masked, so the caller must
 * capture and display it immediately and never expect to fetch it again. */
export interface SetupAuthTokenRegenerateResponse {
  ok: boolean;
  error?: string;
  token?: string;
  warning?: string;
  backup_path?: string;
}

/** Live connectivity test result from /api/setup/test/{ai,musicbrainz,acoustid,plex}.
 * Each integration is tested and reported independently -- one failing must
 * never block or hide the others. */
export interface SetupIntegrationTestResponse {
  ok: boolean;
  status: 'ready' | 'failed' | 'not_configured' | string;
  error?: string;
  /** e.g. 'outbound_not_allowlisted' (the error then names the allowlist entry). */
  reason?: string;
  hint?: string;
  model?: string;
  fpcalc_available?: boolean;
  fpcalc_version?: string;
  music_libraries?: string[];
}

export interface SetupEnvVariable {
  name: string;
  section: string;
  secret: boolean;
  configured: boolean;
  editable?: boolean;
  restart_required?: boolean;
  type?: string;
  /** Whether POST /api/setup/env/<name>/reveal can return a plaintext value
   * for this setting. Only ever true when `secret` is also true -- e.g.
   * false for BEETS_WEB_PASSWORD (stored only as a password hash, so no
   * plaintext exists to recover), true for BEETS_WEB_AUTH_TOKEN and most
   * other secret settings. The UI must only render a Show control when
   * this is true. */
  revealable?: boolean;
  value: string;
  effective_value?: string | null;
  saved_value?: string | null;
  has_saved_value?: boolean;
  is_overridden?: boolean;
  status_message?: string;
  default?: string | null;
  container_path?: string | null;
  host_path?: string | null;
  description?: string | null;
  source: 'environment' | 'persisted' | 'runtime' | 'default' | 'not_configured' | 'file' | 'process' | 'example' | string;
  has_value: boolean;
  runtime_has_value: boolean;
  runtime_value: string;
}

/** One row of the read-only Configuration Overview (GET /api/setup/config-overview).
 * `value` is always redacted: masked for secrets, and null for host/deployment/
 * container-layer keys (which can be host bind-mount sources or container
 * paths). The endpoint never returns a plaintext secret or a host path. */
export interface ConfigOverviewSetting {
  name: string;
  section: string;
  /** host | deployment | container | app | secret | unknown */
  layer: string;
  /** environment | persisted | runtime | default | not_configured */
  source: string;
  /** live | restart | deploy */
  apply: string;
  restart_required: boolean;
  /** Operator-only (security boundary / command / credential-file) setting. */
  operator: boolean;
  secret: boolean;
  configured: boolean;
  missing: boolean;
  value: string | null;
  status_message?: string | null;
}

export interface ConfigOverviewResponse {
  ok: boolean;
  settings: ConfigOverviewSetting[];
  error?: string;
}

/** Response from POST /api/setup/env/<name>/reveal. `value` is the single
 * requested secret's plaintext, returned only when `revealable` was true
 * for that setting and it currently has an effective value -- never bulk,
 * never cached (server sends Cache-Control: no-store). */
export interface SetupEnvRevealResponse {
  ok: boolean;
  name?: string;
  value?: string;
  configured?: boolean;
  error?: string;
  /** True when the request was rejected specifically because a reveal
   * authorization window has not been opened yet (or has expired) --
   * distinct from other rejection reasons so the UI knows to prompt for
   * the administrator password and retry, rather than just showing an
   * error. */
  reauth_required?: boolean;
}

/** Response from POST /api/setup/env/reveal-auth (password confirmation
 * that opens a short reveal-authorization window on this session). On an
 * install with no browser password configured (token/headless auth only)
 * this always succeeds trivially -- no password is ever asked for. */
export interface SetupEnvRevealAuthResponse {
  ok: boolean;
  authorized?: boolean;
  error?: string;
}

export interface SetupEnvResponse {
  ok: boolean;
  error?: string;
  env_file: string;
  exists: boolean;
  example_file: string;
  restart_required_after_save: boolean;
  variables: SetupEnvVariable[];
  saved?: string[];
  backup_path?: string;
  process_applied?: boolean;
}

export interface SetupEnvSavePayload {
  variables: Record<string, string>;
  clear?: string[];
}

export interface SubmissionReadiness {
  plugins: Record<string, boolean>;
  fpcalc_available: boolean;
  fpcalc_path?: string;
  pyacoustid_available: boolean;
  acoustid_key_configured: boolean;
  beet_available: boolean;
}

export interface SubmissionSummary {
  target_type: 'album' | 'item' | string;
  album_id?: number;
  item_id?: number;
  title: string;
  albumartist: string;
  release_type?: string;
  secondary_type?: string;
  release_status?: string;
  release_date?: string | number;
  country?: string;
  label?: string;
  catalog_number?: string;
  barcode?: string;
  format?: string;
  disc_count?: number;
  track_count?: number;
  runtime?: number;
  runtime_display?: string;
  source_path?: string;
  mb_albumartistid?: string;
  mb_albumartistids?: string;
  mb_releasegroupid?: string;
  mb_albumid?: string;
  cover_art_url?: string;
  workflow_stage?: string;
  resolved_state?:
    | 'imported_album'
    | 'imported_singleton'
    | 'imported_singletons'
    | 'unimported_album'
    | 'loose_tracks'
    | 'empty'
    | 'inaccessible'
    | string;
}

export interface ReferenceUrlField {
  field: string;
  value: string;
  source: string;
  confidence: 'high' | 'medium' | 'low' | string;
}

export interface ReferenceUrlArtworkCandidate {
  url: string;
  width?: number;
  height?: number;
}

export interface ReferenceUrlEntry {
  id: string;
  url: string;
  source: 'youtube' | 'musicbrainz' | 'discogs' | 'bandcamp' | 'soundcloud' | 'web' | string;
  added_at?: number;
  status: 'ok' | 'error' | string;
  error?: string;
  raw?: Record<string, unknown>;
  normalized?: Record<string, unknown>;
  fields?: ReferenceUrlField[];
  artwork_candidates?: ReferenceUrlArtworkCandidate[];
  playlist_entries?: Array<{ title: string; duration?: number; url?: string }>;
  mb_links?: string[];
  discogs_links?: string[];
  mb_entity_type?: string;
  mb_mbid?: string;
}

export interface SubmissionTrack {
  index: number;
  item_id: number;
  album_id?: number;
  disc: number;
  track: number;
  title: string;
  artist: string;
  album?: string;
  albumartist?: string;
  duration?: number;
  duration_display?: string;
  file_name?: string;
  file_path?: string;
  file_available?: boolean;
  format?: string;
  mb_trackid?: string;
  mb_albumid?: string;
  fingerprint_status?: string;
  validation_status?: string;
}

export type SubmissionCheckSeverity = 'blocked' | 'needs_attention' | 'ready' | string;
export type SubmissionCheckStage = 'artist' | 'identify' | 'musicbrainz_prep' | 'attach_ids' | 'acoustid' | 'complete' | string;
export type SubmissionCheckGroup = 'local_files' | 'metadata' | 'musicbrainz' | 'acoustid' | 'system' | string;
export type SubmissionActionType =
  | 'rescan' | 'open_import_review' | 'edit_metadata' | 'edit_tracks' | 'resolve_artist'
  | 'review_duplicates' | 'open_mb_handoff' | 'open_settings' | 'view_setup_details' | '';

export interface SubmissionArtistMatch {
  id: string;
  name: string;
  score: number;
  disambiguation?: string;
}

export interface SubmissionPreflightCheck {
  id: string;
  label: string;
  /** @deprecated raw backend status; use severity for display */
  status: 'pass' | 'fail' | 'warning' | string;
  severity: SubmissionCheckSeverity;
  stage: SubmissionCheckStage;
  group: SubmissionCheckGroup;
  explanation?: string;
  action?: string;
  action_type?: SubmissionActionType;
  action_target?: string;
  affected?: string[];
  blocking?: boolean;
  current_stage_relevant?: boolean;
}

export interface SubmissionPreflight {
  checks: SubmissionPreflightCheck[];
  missing_count: number;
  warning_count: number;
  musicbrainz_ready: boolean;
  acoustid_ready: boolean;
  current_stage?: SubmissionCheckStage;
  current_stage_label?: string;
}

export interface SubmissionTargetResponse extends ApiOkResponse {
  target_type: 'album' | 'item' | 'folder' | string;
  target_id: number | string;
  summary: SubmissionSummary;
  tracks: SubmissionTrack[];
  preflight: SubmissionPreflight;
  readiness: SubmissionReadiness;
  draft?: Record<string, unknown>;
  artist_match?: SubmissionArtistMatch | Record<string, never>;
}

export interface SubmissionDraftResponse extends ApiOkResponse {
  draft: Record<string, unknown>;
  removed?: boolean;
}

export interface SubmissionReferenceUrlResponse extends ApiOkResponse {
  reference: ReferenceUrlEntry;
  draft: Record<string, unknown>;
}

export interface SubmissionMusicBrainzMapping {
  item_id?: number;
  disc?: number;
  track?: number;
  local_title?: string;
  musicbrainz_title?: string;
  recording_mbid?: string;
  duration_delta_ms?: number;
  status?: string;
  issues?: string[];
}

export interface SubmissionMusicBrainzValidationResponse extends ApiOkResponse {
  entity_type?: string;
  release_group_mbid?: string;
  requires_release_mbid?: boolean;
  message?: string;
  release?: {
    mb_albumid?: string;
    title?: string;
    albumartist?: string;
    mb_albumartistid?: string;
    mb_albumartistids?: string;
    mb_releasegroupid?: string;
    date?: string;
    country?: string;
    track_count?: number;
  };
  local?: SubmissionSummary;
  mapping?: SubmissionMusicBrainzMapping[];
  mismatches?: SubmissionMusicBrainzMapping[];
  needs_confirmation?: boolean;
}

export interface SubmissionAttachMbidsPayload {
  mb_albumartistid: string;
  mb_releasegroupid: string;
  mb_albumid?: string;
  recordings?: Array<{ item_id: number; mb_trackid: string }>;
}

export interface JobStartResponse extends ApiOkResponse {
  job_id: string;
  batch_job_id?: string;
  state?: AiBatchState;
  reconnected?: boolean;
  /** Nothing new started: this job was already running (Clean All answers
   * this itself; a 409 job_already_running/started is turned into it). */
  already_running?: boolean;
  replay?: boolean;
  job_status?: string;
}

export interface AttachRecordingResponse extends ApiOkResponse {
  job_id?: string;
  changed?: boolean;
  reason?: string;
  mode?: 'safe' | 'confirmed_review';
  recording_id?: string;
  decision_version?: string;
  audit_id?: string;
}


export type AiBatchFolderStatus =
  | 'queued'
  | 'claimed'
  | 'scanning'
  | 'ai_queued'
  | 'ai_running'
  | 'ai_completed'
  | 'importing'
  | 'retrying'
  | 'completed'
  | 'imported'
  | 'review_created'
  | 'review_required'
  | 'skipped'
  | 'policy_rejected'
  | 'replacement_queued'
  | 'replacement_unavailable'
  | 'completed_with_fallback'
  | 'handled_warning'
  | 'source_missing'
  | 'failed'
  | 'import_failed'
  | 'ai_failed'
  | 'timed_out'
  | 'canceled';

export interface AiBatchFolderState {
  folder_id: string;
  batch_job_id: string;
  source_folder: string;
  status: AiBatchFolderStatus | string;
  current_step?: string;
  ai_suggest_status?: string;
  ai_suggest_started_at?: number | null;
  ai_suggest_completed_at?: number | null;
  ai_suggest_error?: string;
  review_item_id?: string;
  detected_artist?: string;
  detected_album?: string;
  suggested_release_group_id?: string;
  failure_reason?: string;
  retry_count?: number;
  retry_exhausted?: boolean;
  max_retries?: number;
  manual_review_required?: boolean;
  metadata_imported?: boolean;
  identity_verified?: boolean;
  artwork_status?: string;
  artwork_retryable?: boolean;
  album_id?: number | null;
  album_ids?: number[];
  /** Deterministic import (#288 phase B). */
  stage?: 'beets_import' | 'identify' | 'pinned_import' | 'done' | string;
  /** Why Beets skipped the folder (duplicate, blank_identity, no_strong_match, no_candidates). */
  beets_skip_reason?: string;
  /** Codes, e.g. imported_without_fingerprint. */
  warnings?: string[];
  auto_import?: { eligible: boolean; reasons: string[] };
  missing_release_group_album_ids?: number[];
  /** Why a qBittorrent folder was refused at processing time (status source_missing). */
  source_check?: { code: 'source_unsafe' | 'source_changed' | 'source_modified_during_import' | 'source_mode_mismatch' | string; detail: string };
}

export interface AiBatchEvidenceCapabilities {
  beets_fingerprinting: boolean;
  acoustid_key: boolean;
  ai_configured: boolean;
}

export type AiBatchSource = 'local' | 'qbittorrent';

/** What the batch source offered (backend/ai_service.py _ai_batch_qbit_units). */
export interface AiBatchSourceReport {
  source: AiBatchSource | string;
  units?: number;
  torrents?: number;
  torrents_complete?: number;
  audio_files?: number;
  ownership_verified?: number;
  ownership_verified_pct?: number;
  eligible_files?: number;
  /** Files left out, by reason code. */
  exclusions?: Record<string, number>;
  exclusion_samples?: Array<{ reason: string; path: string; torrent?: string }>;
  /** Torrent filter applied; empty means all completed torrents. */
  filter?: { category?: string; tag?: string };
}

export interface AiBatchState {
  source_mode?: AiBatchSource | string;
  source_report?: AiBatchSourceReport;
  /** Set when the source could not be verified; nothing was queued. */
  source_error?: { code: string; message: string };
  folders_source_missing?: number;
  evidence_capabilities?: AiBatchEvidenceCapabilities;
  /** Batch-level warnings, as full sentences. */
  warnings?: string[];
  batch_job_id: string;
  job_id?: string;
  source_path: string;
  status: string;
  current_step?: string;
  total_folders_found: number;
  folders_processed: number;
  folders_queued: number;
  folders_running: number;
  folders_completed: number;
  folders_review?: number;
  folders_warning?: number;
  folders_replacement_queued?: number;
  folders_replacement_unavailable?: number;
  folders_failed: number;
  folders_skipped: number;
  folders_unfinished?: number;
  folders_retryable?: number;
  folders_attention?: number;
  folder_status_counts?: Record<string, number>;
  batch_summary?: string;
  recovery_state?: string;
  heartbeat_at?: number | null;
  started_at?: number | null;
  updated_at?: number | null;
  completed_at?: number | null;
  current_folder_names?: string[];
  last_completed_folder?: string;
  last_failed_folder?: string;
  last_failed_reason?: string;
  last_error?: string;
  retry_count?: number;
  ai_max_parallel?: number;
  ai_timeout_seconds?: number;
  heartbeat_age_seconds?: number | null;
  worker_alive?: boolean;
  folders?: AiBatchFolderState[];
}

export interface AiBatchStatusResponse extends ApiOkResponse {
  /** null when no id was given and no batch exists (200 since WB-01). */
  state: AiBatchState | null;
}

export type { JobStatus };

export interface JobResponse extends ApiOkResponse {
  job_id?: string;
  status: JobStatus;
  log?: string[];
  finished_at?: number | null;
  // PythonJob return value — present only when status === 'success'
  result?: Record<string, unknown>;
  /** Structured progress a Python job publishes (job_engine update_state). */
  state?: { progress?: { done?: number; total?: number } } & Record<string, unknown>;
}

export type ArtRepairIssue = 'missing' | 'broken' | 'unresolved';

export interface ArtRepairItem {
  album_id: number;
  albumartist: string;
  album: string;
  year?: number;
  mb_albumid?: string;
  mb_releasegroupid?: string;
  album_dir?: string;
  artpath?: string;
  local_art_path?: string;
  has_local_art?: boolean;
  has_removable_art?: boolean;
  broken_art_count?: number;
  candidate_count?: number;
  track_count?: number;
  outside_library_count?: number;
  missing_file_count?: number;
  first_track_path?: string;
  path_issue?: string;
  can_move_to_library?: boolean;
  repair_action?: string;
  issue: ArtRepairIssue;
  reason?: string;
  actionable?: boolean;
  status?: string;
  source?: string;
  error?: string;
  saved_path?: string;
  last_status?: string;
  last_error?: string;
  last_source?: string;
}

export interface ArtRepairLastRun {
  ok?: boolean;
  started_at?: number;
  finished_at?: number;
  missing?: number;
  saved?: number;
  fetchart_saved?: number;
  fallback_saved?: number;
  failed?: number;
  skipped?: number;
  unresolved?: number;
  saved_items?: ArtRepairItem[];
  failed_items?: ArtRepairItem[];
  unresolved_items?: ArtRepairItem[];
  remaining_items?: ArtRepairItem[];
  counts?: Record<string, number>;
}

export interface ArtRepairReportResponse extends ApiOkResponse {
  generated_at: number;
  total_albums: number;
  counts: {
    total: number;
    missing: number;
    broken: number;
    unresolved: number;
  };
  items: ArtRepairItem[];
  last_run?: ArtRepairLastRun;
}

// ── Clean — Dedup ─────────────────────────────────────────────────────────────

export interface DedupDuplicate {
  source_path: string;
  source_filename: string;
  source_artist: string;
  source_title: string;
  lib_path: string;
  lib_artist: string;
  lib_title: string;
  confidence: 'high' | 'medium';
  reason: string;
}

export interface DedupScanState {
  status: 'running' | 'done';
  job_id?: string;
  job_status?: JobStatus;
  kind?: 'scan' | 'ai_review' | string;
  scan_path?: string;
  log: string[];
  scanned: number;
  total: number;
  found: number;
  duplicates: DedupDuplicate[];
  folders: unknown[];
}

export interface DedupStartResponse extends ApiOkResponse {
  job_id: string;
}

export interface DedupCleanupResponse extends ApiOkResponse {
  deleted?: number;
  skipped?: number;
  dry_run?: boolean;
}

// ── Clean — Album Tracks ──────────────────────────────────────────────────────

export interface AlbumTrackCandidate {
  id: number;
  title: string;
  path: string;
  decision: 'remove' | 'review' | 'keep';
  confidence: string;
  reason: string;
}

export interface AlbumTrackProblem {
  album_id: number;
  artist: string;
  album: string;
  mb_albumid: string;
  expected_count?: number;
  actual_count?: number;
  keep_count?: number;
  local_match_ratio?: number;
  low_album_match?: boolean;
  remove_candidates: AlbumTrackCandidate[];
  review_candidates: AlbumTrackCandidate[];
}

export interface AlbumTrackScanResult {
  ok: boolean;
  albums_scanned: number;
  problem_count: number;
  remove_count: number;
  review_count: number;
  problem_albums: AlbumTrackProblem[];
}

// ── Clean — Artist Folders ────────────────────────────────────────────────────

export interface ArtistFolderEntry {
  name: string;
  path: string;
  audio_files: number;
  subfolders: number;
  db_albums: number;
  db_tracks: number;
  mb_artistid?: string;
  musicbrainz_synthetic?: boolean;
}

export interface ArtistFolderGroup {
  key: string;
  canonical: ArtistFolderEntry;
  sources: ArtistFolderEntry[];
  variants: ArtistFolderEntry[];
  musicbrainz?: {
    id: string;
    name: string;
    score: number;
    matched_entries: string[];
    disambiguation: string;
  };
  rename_to_musicbrainz: boolean;
  source_audio_files: number;
  source_folders: number;
  match_type?: 'name' | 'mb_artist_id';
  /** @deprecated use canonical.name */
  album_count?: number;
}

export interface ArtistFolderScanResponse extends ApiOkResponse {
  root: string;
  count: number;
  name_group_count?: number;
  mbid_group_count?: number;
  groups: ArtistFolderGroup[];
  /** Backend says whether folder changes can be applied; absent means no. */
  apply_supported?: boolean;
  apply_unsupported_reason?: string;
}

// ── Playlists ─────────────────────────────────────────────────────────────────

export interface PlaylistEntry {
  name: string;
  tracks: number;
  available?: number;
  missing?: number;
  quality_bad?: number;
  quality_review?: number;
  m3u_tracks?: number;
  desired_source?: string;
  has_m3u?: boolean;
  has_manifest?: boolean;
  has_checkpoint?: boolean;
  playlist_id?: string;
  manifest_path?: string;
  m3u_path?: string;
  checkpoint_job_id?: string;
  checkpoint_status?: string;
  checkpoint_phase?: string;
  checkpoint_current?: string;
  checkpoint_interrupted?: boolean;
  checkpoint_tracks?: number;
  checkpoint_missing?: number;
  checkpoint_waiting_for_import?: number;
  checkpoint_updated_at?: number;
  plex_tracks?: number;
  plex_tracks_matched?: number;
  plex_tracks_unmatched?: number;
  plex_pending_count?: number;
  plex_synced?: boolean | null;
  plex_synced_count?: number;
  last_plex?: PlaylistPlexResult;
  downloaded?: number;
  imported?: number;
  failed?: number;
  review_required?: number;
  removed?: number;
  excluded?: number;
  source?: string;
  last_sync_status?: string;
  last_sync_error?: string;
  last_pipeline?: PlaylistPipelineSummary;
  sync_status?: string;
}

export interface PlaylistsResponse {
  playlists: PlaylistEntry[];
  supported_sources?: PlaylistSource[];
  download_sources?: string[];
  diagnostics?: string[];
  duration_ms?: number;
}

export type PlaylistSource = 'local_m3u' | 'url' | 'text';

export type PlaylistTrackPipelineStatus =
  | 'pending'
  | 'available'
  | 'searching'
  | 'downloaded'
  | 'waiting_import'
  | 'importing'
  | 'imported'
  | 'plex_synced'
  | 'plex_pending'
  | 'failed'
  | 'missing'
  | 'review_required'
  | 'removed'
  | 'excluded';

export interface PlaylistPipelineSummary {
  action?: string;
  status?: string;
  jobs_job_id?: string;
  playlist_job_id?: string;
  error?: string;
  updated_at?: number;
}

export interface PlaylistTrack {
  artist: string;
  title: string;
  album?: string;
  path?: string;
  local_track_id?: string;
  local_path?: string;
  translated_plex_path?: string;
  source_artist?: string;
  source_title?: string;
  canonicalized?: boolean;
  canonical_source?: string;
  source?: string;
  mb_trackid?: string;
  mb_albumid?: string;
  mb_releasegroupid?: string;
  identity_status?: string;
  identity_reason?: string;
  identity_mb_trackid?: string;
  identity_mb_releasegroupid?: string;
  fingerprint_status?: string;
  acoustid_status?: string;
  acoustid_score?: number;
  pipeline_status?: PlaylistTrackPipelineStatus | string;
  pipeline_source?: string;
  pipeline_message?: string;
  failure_reason?: string;
  reason?: string;
  staged_path?: string;
  plex_issue?: string;
  retry_action?: string;
  acoustid?: string;
  pipeline_updated_at?: number;
}

export interface PlaylistMatchedTrack extends PlaylistTrack {
  id: number;
  query_artist?: string;
  query_title?: string;
  album?: string;
  path?: string;
  score?: number;
  quality?: 'ok' | 'review' | 'bad' | string;
  quality_flags?: string[];
  length?: number;
  format?: string;
  bitrate?: number;
  albumartist?: string;
  source?: string;
  year?: number;
  track?: number;
  disc?: number;
}

export interface PlaylistParseResponse extends ApiOkResponse {
  tracks: PlaylistTrack[];
  matched: PlaylistMatchedTrack[];
  missing: PlaylistTrack[];
  total: number;
}

/** Exact per-tab totals from the rows endpoint; these four tabs partition the playlist. */
export type PlaylistGroupTotals = Partial<Record<'available' | 'missing' | 'waiting' | 'failed', number>>;
export interface PlaylistDetailResponse extends PlaylistParseResponse {
  name: string;
  group_totals?: PlaylistGroupTotals;
  m3u?: string;
  manifest?: string;
  manifest_tracks?: number;
  m3u_tracks?: number;
  desired_source?: string;
  has_m3u?: boolean;
  has_manifest?: boolean;
  has_checkpoint?: boolean;
  playlist_id?: string;
  manifest_path?: string;
  m3u_path?: string;
  checkpoint_job_id?: string;
  checkpoint_status?: string;
  checkpoint_phase?: string;
  checkpoint_current?: string;
  checkpoint_interrupted?: boolean;
  checkpoint_tracks?: number;
  checkpoint_missing?: number;
  checkpoint_waiting_for_import?: number;
  checkpoint_updated_at?: number;
  available?: number;
  missing_count?: number;
  detail_mode?: 'summary' | 'full' | 'rows' | string;
  tracks_loaded?: boolean;
  partial_tracks_loaded?: boolean;
  duration_ms?: number;
  removed_excluded?: PlaylistTrack[];
  counts?: Partial<Record<PlaylistTrackPipelineStatus, number>>;
  source?: string;
  source_content?: string;
  last_sync_status?: string;
  last_plex?: PlaylistPlexResult & {
    status?: string;
    verified_count?: number;
    existing_playlist_count?: number;
    tracks_added?: number;
    tracks_matched?: number;
    tracks_unmatched?: number;
    pending_plex_count?: number;
    pending_tracks?: PlaylistTrack[];
    matched_track_ids?: string[];
    summary_message?: string;
    synced_at?: number;
  };
  last_pipeline?: PlaylistPipelineSummary;
}

export interface PlaylistResolveTrackResponse extends PlaylistDetailResponse {
  updated: boolean;
  resolved?: PlaylistTrack | PlaylistTrack[];
  resolved_count?: number;
  not_found?: PlaylistTrack[];
  errors?: Array<{ track?: PlaylistTrack; error?: string }>;
}

export interface PlaylistTrackSuggestion {
  artist: string;
  title: string;
  source: 'beets' | 'beets-title' | 'musicbrainz' | string;
  confidence: number;
  safe: boolean;
  reason: string;
  item_id?: number;
  mb_trackid?: string;
  mb_url?: string;
  album?: string;
  year?: string;
  title_score?: number;
  artist_score?: number;
}

export interface PlaylistSuggestionRow {
  track: PlaylistTrack;
  suggestions: PlaylistTrackSuggestion[];
  best?: PlaylistTrackSuggestion | null;
}

export interface PlaylistSuggestionsResponse extends ApiOkResponse {
  name: string;
  total_missing: number;
  safe_count: number;
  rows: PlaylistSuggestionRow[];
  musicbrainz_unavailable?: boolean;
  /** "not_attempted": suggestions are for missing tracks, so no audio exists to fingerprint. */
  acoustid_status?: string;
}

export interface PlaylistApplySuggestionsResponse extends PlaylistResolveTrackResponse {
  suggested?: Array<{ track: PlaylistTrack; best?: PlaylistTrackSuggestion | null }>;
  safe_count?: number;
  musicbrainz_unavailable?: boolean;
  acoustid_status?: string;
}

export interface PlaylistPlexResult {
  created?: boolean;
  tracks_added?: number;
  tracks_matched?: number;
  tracks_unmatched?: number;
  tracks_requested?: number;
  pending_plex_count?: number;
  pending_tracks?: PlaylistTrack[];
  matched_track_ids?: string[];
  summary_message?: string;
  complete?: boolean;
  status?: 'success' | 'partial_success' | 'synced' | 'partial' | 'failed' | 'matching' | 'not_configured' | string;
  error?: string | null;
  issue_reason?: string;
  action_needed?: string;
  path_mapping_used?: string;
  path_mapping_verified?: boolean;
  plex_library_locations?: string[];
  sample_beets_path?: string;
  sample_mapped_plex_path?: string;
  sample_mapped_exists?: boolean;
  verified_count?: number;
  existing_playlist_count?: number;
  replaced?: number;
}

export interface PlaylistCreateResponse extends ApiOkResponse {
  m3u?: string;
  manifest?: string;
  plex?: PlaylistPlexResult;
  tracks_in_m3u?: number;
  desired_tracks?: number;
  missing_tracks?: number;
}

export interface PlaylistDeleteResponse extends ApiOkResponse {
  name: string;
  m3u: string;
  deleted_m3u: boolean;
  deleted_manifest?: boolean;
  plex_deleted: number;
  plex_error?: string;
  library_tracks_deleted: number;
}

export interface PlaylistDownloadStartResponse extends ApiOkResponse {
  job_id: string;
  jobs_job_id?: string;
  resumed?: boolean;
}

export interface PlaylistTrackStatus {
  id: string;
  artist: string;
  title: string;
  status: string;
  method?: string;
  message?: string;
  path?: string;
  updated_at?: number;
  source_artist?: string;
  source_title?: string;
  canonicalized?: boolean;
  canonical_source?: string;
}

export interface PlaylistDownloadStatusResponse extends ApiOkResponse {
  status: 'running' | 'done' | 'error' | 'paused' | 'stopped';
  log?: string[];
  done?: number;
  failed?: number;
  total?: number;
  round?: number;
  max_rounds?: number;
  current?: string;
  phase?: string;
  /** The playlist this job downloads for (set by start_playlist_download). */
  playlist_name?: string;
  playlist_id?: string;
  playlist?: PlaylistCreateResponse | null;
  tracks?: PlaylistTrack[];
  matched?: PlaylistMatchedTrack[];
  matched_initial?: number;
  missing_initial?: number;
  matched_after_import?: number;
  missing_after_import?: number;
  missing?: PlaylistTrack[];
  download_methods?: string[];
  track_status_list?: PlaylistTrackStatus[];
  resumed?: boolean;
  interrupted?: boolean;
}

export interface PlaylistPipelineStartResponse extends ApiOkResponse {
  action: string;
  job_id?: string;
  jobs_job_id?: string;
  resumed?: boolean;
}

export interface PlaylistRowsResponse extends ApiOkResponse {
  name: string;
  detail_mode: 'rows' | string;
  tracks_loaded?: boolean;
  partial_tracks_loaded?: boolean;
  group: 'available' | 'missing' | 'waiting' | 'failed' | 'removed' | string;
  rows: Array<PlaylistTrack | PlaylistMatchedTrack>;
  offset: number;
  limit: number;
  row_count: number;
  known_total?: number;
  group_totals?: PlaylistGroupTotals;
  has_more?: boolean;
  duration_ms?: number;
  summary?: PlaylistDetailResponse;
}
export interface PlaylistTrackActionResponse extends ApiOkResponse {
  action: string;
  track: PlaylistTrack;
  deleted?: boolean;
  path?: string;
  playlist: PlaylistDetailResponse;
  job?: PlaylistPipelineStartResponse;
  retry_error?: string;
}

export interface PlaylistQualityCleanupCandidate extends PlaylistMatchedTrack {
  albumartist?: string;
  recommended_action?: 'repair' | 'delete_preview' | 'keep' | string;
  repairable?: boolean;
}

export interface PlaylistQualityCleanupResponse extends ApiOkResponse {
  dry_run: boolean;
  action?: string;
  filter?: string;
  queued?: boolean;
  summary: {
    candidates: number;
    bad: number;
    review: number;
    repair?: number;
    delete_preview?: number;
    move_singletons?: number;
  };
  candidates?: PlaylistQualityCleanupCandidate[];
  job_id?: string;
  backup?: string;
  rows_deleted?: number;
  files_deleted?: number;
  rows_repaired?: number;
  rows_moved?: number;
  repaired?: Array<{
    id: number;
    repaired: boolean;
    reason?: string;
    old_path?: string;
    new_path?: string;
    artist?: string;
    title?: string;
    album?: string;
  }>;
  deleted?: Array<{ id: number; path: string; file_deleted: boolean }>;
  moved?: Array<{ id: number; old_path?: string; new_path?: string; moved?: boolean; reason?: string }>;
}

export interface PlaylistQualityPlacePayload {
  item_id: number;
  playlist?: string;
  placement: {
    artist: string;
    title: string;
    albumartist: string;
    album: string;
    year?: number;
    track?: number;
    disc?: number;
    tracktotal?: number;
    disctotal?: number;
    mb_trackid?: string;
    mb_albumid?: string;
    mb_releasegroupid?: string;
  };
}

export interface PlaylistQualityPlaceResponse extends ApiOkResponse {
  queued: boolean;
  job_id: string;
  candidate?: PlaylistQualityCleanupCandidate;
  placement?: PlaylistQualityPlacePayload['placement'] & { ok?: boolean };
}

export interface PlaylistSyncStatusResponse extends ApiOkResponse {
  enabled: boolean;
  interval: number;
  running: boolean;
  last_run?: number;
  last_error?: string;
  last_log?: string[];
  /** Job id of the most recent sync job (manual or automatic). */
  last_job_id?: string;
  /** Epoch seconds of the next automatic sync, when auto-sync runs. */
  next_run_at?: number;
  last_result?: PlaylistSyncResult | null;
}

export interface PlaylistSyncPendingTrack {
  artist: string;
  title: string;
  reason: string;
}

export interface PlaylistSyncDetail {
  name: string;
  updated?: boolean;
  pending?: PlaylistSyncPendingTrack[];
  pending_count?: number;
  plex_mode?: 'in_place' | 'created' | string;
  plex_writes?: number;
  plex_rating_key?: string;
  plex_error?: string;
  plex_note?: string;
  external_added?: number;
  error?: string;
  error_type?: string;
  skipped_reason?: 'pipeline_running' | string;
}

export interface PlaylistSyncResult {
  playlists_seen?: number;
  playlists_updated?: number;
  playlists_failed?: number;
  playlists_skipped_busy?: number;
  /** Names of older playlist files imported read-only on this run. */
  legacy_imported?: string[];
  tracks_written?: number;
  local_added?: number;
  plex_added?: number;
  plex_writes?: number;
  pending?: number;
  skipped?: number;
  details?: PlaylistSyncDetail[];
}

export interface PlaylistSyncStartResponse extends ApiOkResponse {
  job_id: string;
  already_running?: boolean;
}

// ── Lidarr Wanted ─────────────────────────────────────────────────────────────

export interface LidarrWantedAlbum {
  artist: string;
  album: string;
  year: string;
  type: string;
  lidarr_id: number;
  /** Empty: Lidarr reports a release group, not a Release (IA-07). */
  mb_albumid: string;
  /** Canonical album identity: Lidarr foreignAlbumId (MusicBrainz release group). */
  mb_releasegroupid?: string;
  mb_url: string;
  monitored: boolean;
}

export type AcquisitionQueueSource = 'beets' | 'lidarr';

export interface AcquisitionQueueHealth {
  imported: number;
  missing: number;
  not_imported: number;
  expected: number;
  percent: number;
  label: string;
  color: 'success' | 'warning' | 'error' | 'secondary' | 'info';
  release_mb_missing: boolean;
  track_mb_missing: number;
  track_mb_mismatch: number;
  duplicate_recording_ids: number;
  mb_repairable: number;
  /** Disc numbers Beets' disctotal says exist but have no local tracks. */
  absent_discs?: number[];
}

export interface AcquisitionQueueLocal {
  album_id: number;
  aldir: string;
  track_count: number;
  expected_track_count: number;
  albumtype: string;
  mb_albumid: string;
  health: AcquisitionQueueHealth;
}

export interface AcquisitionQueueActions {
  can_download: boolean;
  can_ytdlp: boolean;
  can_import_disk: boolean;
  can_search_lidarr: boolean;
  recommended: 'import_disk' | 'slskd' | 'review';
}

export interface AcquisitionQueueItem {
  key: string;
  sort_key: string;
  artist: string;
  album: string;
  year: string;
  mbid: string;
  issue: string;
  local: AcquisitionQueueLocal | null;
  wanted: LidarrWantedAlbum | null;
  sources: AcquisitionQueueSource[];
  actions: AcquisitionQueueActions;
  /** From Lidarr's last good list (Lidarr unavailable): Download All skips it; one Get still works. */
  lidarr_cached?: boolean;
}

export type AcquisitionQueueSourceFilter = 'all' | 'beets' | 'lidarr' | 'merged' | 'unmonitored';
export type AcquisitionQueueSort = 'sort_key' | 'year_desc';

export interface AcquisitionQueueParams {
  offset?: number;
  limit?: number;
  search?: string;
  source?: AcquisitionQueueSourceFilter;
  album_type?: string[];
  sort?: AcquisitionQueueSort;
  include_unmonitored?: boolean;
}

/** State of the server-side Find Music snapshot (GET /api/acquisition/queue `cache`). */
export interface AcquisitionQueueCache {
  state: 'ready' | 'stale' | 'building' | 'empty' | 'failed';
  built_at: number | null;
  age_seconds: number | null;
  build_seconds: number | null;
  max_age_seconds: number;
  job_id: string | null;
  refreshing: boolean;
  last_error: string;
  last_error_at: number | null;
  include_unmonitored: boolean;
}

export interface AcquisitionDownloadSources {
  slskd_configured: boolean;
  slskd_error: string;
  fallback_chain: string[];
  fallbacks: Record<string, { available: boolean; reason: string }>;
}

export interface AcquisitionQueueResponse extends ApiOkResponse {
  items: AcquisitionQueueItem[];
  /** Rows matching the filters (the whole filtered list, not this page). */
  total: number;
  offset?: number;
  limit?: number | null;
  /** Whole-snapshot counts, independent of the filters. */
  counts: {
    all?: number;
    beets: number;
    /** null while Lidarr is unavailable: unknown, not zero (WB-01 T1.2). */
    lidarr: number | null;
    merged: number | null;
    unmonitored?: number | null;
  };
  album_types?: Record<string, number>;
  cache?: AcquisitionQueueCache;
  download_sources?: AcquisitionDownloadSources;
  library_error?: string;
  wanted_error?: string;
  /** The Lidarr side of the list (WB-01 T1.2); absent on older servers. */
  lidarr?: LidarrWantedStatus;
  /** Lidarr wanted albums not on the list, by reason; absent on older servers. */
  wanted_hidden?: AcquisitionWantedHidden | null;
  library_version?: number;
}

export interface AcquisitionWantedHidden {
  /** A complete album in the library already covers it. */
  in_library: number;
  /** Its files are on disk but not imported: Review imports them. */
  awaiting_import: number;
  /** Folded into another wanted row for the same library album. */
  combined: number;
  /** Lidarr sent no release group ID, so it cannot be downloaded. */
  no_release_group: number;
}

export type LidarrWantedState = 'available' | 'stale' | 'unavailable' | 'not_configured';

export interface LidarrWantedStatus {
  state: LidarrWantedState;
  /** Exact when available/stale (0 is a real 0); null when unavailable or not configured. */
  wanted_count: number | null;
  error: string | null;
  fetched_at?: number | null;
  age_seconds: number | null;
  retryable: boolean;
  last_good: { wanted_count: number; fetched_at: number; age_seconds: number } | null;
  /** Unavailable, but the list still holds Lidarr's rows from its last good fetch (the backend's
   * flag, never re-derived here): those rows, and every total that counts them, are not fresh. */
  rows_from_last_good?: boolean;
  /** The latest fetch stopped part-way and the next one resumes it: rows read so far and Lidarr's
   * count (null when unknown). The list shows those rows, plus any last good rows they do not replace. */
  partial?: { rows: number; total: number | null } | null;
}

export interface LidarrRetryResponse extends ApiOkResponse {
  job_id: string;
  already_running: boolean;
}

// ── Download All batch state, schema 1 (WB-01 T1.1, backend/acquisition_batch.py) ──

export type DownloadBatchStage =
  | 'pending' | 'searching' | 'queued_at_peer' | 'transferring' | 'stalled' | 'validating'
  | 'awaiting_import_slot' | 'matching' | 'importing' | 'awaiting_review' | 'verified_in_library' | 'finished';

export type DownloadBatchOutcome =
  | 'imported' | 'partial' | 'already_present' | 'transferred' | 'review'
  | 'skipped' | 'cancelled' | 'failed' | 'interrupted';

export interface DownloadBatchTransfer {
  files_total: number | null;
  files_done: number | null;
  /** Bytes, speed and ETA are null unless `reliable` is true. */
  bytes_total: number | null;
  bytes_done: number | null;
  speed_bps: number | null;
  eta_seconds: number | null;
  reliable: boolean;
  provider?: string;
  provider_state?: string;
  peer?: string;
  files_failed?: number | null;
}

export interface DownloadBatchItem {
  index: number;
  key: string;
  artist: string;
  album: string;
  year: string;
  mbid: string;
  release_group_id: string;
  child_job_id: string;
  import_job_id: string;
  stage: DownloadBatchStage;
  stage_at: number | null;
  outcome: DownloadBatchOutcome | null;
  reason_code: string;
  error: string;
  wait_reason: string;
  next_retry_at: number | null;
  last_progress_at: number | null;
  started_at: number | null;
  finished_at: number | null;
  library_effect?: string;
  tracks: { expected: number | null; local_before: number | null; local_after: number | null; missing: unknown[]; verified: boolean };
  transfer: DownloadBatchTransfer;
  library: { album_id: number; verified: boolean; check: string; error: string };
  review: { id?: string; path?: string; [key: string]: unknown } | null;
}

export interface DownloadBatchSummary {
  albums: Record<DownloadBatchOutcome | 'pending' | 'running' | 'total', number>;
  tracks: { expected: number; local_before: number; local_after: number; added: number; missing: number; albums_verified: number };
  files: { total: number; done: number; albums_reporting: number };
}

export interface DownloadBatch {
  schema: number;
  batch_id: string;
  job_status: string;
  method: string;
  mode: string;
  retry_of: string;
  status: string;
  seq: number;
  started_at: number;
  updated_at: number;
  finished_at: number | null;
  current_index: number | null;
  skipped_before_start: number;
  items: DownloadBatchItem[];
  summary: DownloadBatchSummary;
}

export interface DownloadBatchRetryResponse extends ApiOkResponse {
  job_id: string;
  retry_of: string;
  mode: 'retry_failed' | 'resume';
  count: number;
  items: Array<{ key: string; index: number; outcome: string; action: string; reason?: string }>;
}

export interface AcquisitionQueueRefreshResponse extends ApiOkResponse {
  /** null when the server reused a still-current list (reused: true); there is no job to follow. */
  job_id: string | null;
  already_running: boolean;
  reused: boolean;
}

export type DownloadMethod = 'slskd' | 'spotiflac' | 'ytdlp' | 'soundcloud';

export interface AcquisitionDownloadAllPayload {
  keys?: string[];
  method?: DownloadMethod;
  include_unmonitored?: boolean;
  try_ytdlp_fallback?: boolean;
  try_source_fallback?: boolean;
  prioritize?: 'queue' | 'beets_first';
  limit?: number;
}

export interface AcquisitionDownloadAllStartResponse extends JobStartResponse {
  count: number;
  skipped: number;
  /** Cached Lidarr-only rows the server left out of this batch. */
  skipped_lidarr_cached?: number;
  /** Set when rows were left out; shown until the next batch starts. */
  notice?: string;
}

export interface AcquisitionDownloadAllFailure {
  key: string;
  artist: string;
  album: string;
  error: string;
}

export interface AcquisitionDownloadAllResult {
  total?: number;
  success?: number;
  failed?: number;
  skipped?: number;
  failures?: AcquisitionDownloadAllFailure[];
  ytdlp_fallback_disabled?: boolean;
  aborted?: boolean;
}

export interface AcquisitionDownloadAllLastJob {
  job_id?: string;
  label?: string;
  status: JobStatus;
  created_at?: number;
  finished_at?: number;
  log?: string[];
  log_lines?: number;
  result?: AcquisitionDownloadAllResult;
  error?: string;
}

export interface AcquisitionDownloadAllActiveResponse extends ApiOkResponse {
  active: boolean;
  job: JobResponse | null;
  /** The structured state of `job` only (WB-01 T1.1); null for a batch that predates it. */
  batch?: DownloadBatch | null;
  /** The batch before `job`, separately; never a source for `job`'s numbers. */
  previous_batch?: DownloadBatch | null;
  /** The persisted record, returned only when it is the same batch as `job`. */
  last_job?: AcquisitionDownloadAllLastJob | null;
}

export interface YtdlpCookieRejection {
  cookie_file?: string;
  size?: number;
  mtime_ns?: number;
  rejected_at?: number;
  reason?: string;
}

export interface YtdlpAuthSmoke {
  key: string;
  label: string;
  mode: string;
  ok: boolean;
  cached?: boolean;
  rejected?: boolean;
  checked_at?: number;
  cookie_count?: number;
  smoke_client?: string;
  smoke_title?: string;
  smoke_url?: string;
  smoke_warning?: string;
  error?: string;
  rejection?: YtdlpCookieRejection | null;
}

export interface YtdlpInstallStatus {
  python?: string;
  pip_cmd?: string[];
  package?: string;
  fallback_package?: string;
  pre?: boolean;
  version?: string;
  ejs_version?: string;
  curl_cffi_version?: string;
}

export interface BinaryStatus {
  available: boolean;
  path: string;
  version?: string;
  returncode?: number;
  error?: string;
}

export interface YtdlpNetrcStatus {
  enabled: boolean;
  file?: string;
  machines?: string[];
}

export interface SpotiflacStatus {
  available: boolean;
  enabled: boolean;
  command?: string;
  auto_install?: boolean;
  package?: string;
  version?: string;
  input_sources?: string[];
  services?: string[];
}

export interface LidarrCommandResponse extends ApiOkResponse {
  command_id?: number;
  status?: string;
  /** Album ids sent to Lidarr, and those not sent with a plain reason (#889 round 11). */
  searched?: number[];
  skipped?: Array<{ album_id: number; reason_code: string; reason: string }>;
  reason_code?: string;
  reason?: string;
}

export interface DownloadAlbumPayload {
  artist: string;
  album: string;
  year?: string;
  track_count?: number;
  mb_albumid?: string;
  mb_releasegroupid?: string;
  existing_album_id?: number;
  album_id?: number;
  method?: DownloadMethod;
  auto_import?: boolean;
  albumartist?: string;
  fallback_method?: Exclude<DownloadMethod, 'slskd'>;
  try_ytdlp_fallback?: boolean;
  try_source_fallback?: boolean;
  ytdlp_fallback?: boolean;
}

export interface YtdlpStatusResponse extends ApiOkResponse {
  ready: boolean;
  enabled: boolean;
  cookie_file: string;
  cookies_from_browser?: string;
  browser_cookies_enabled?: boolean;
  cookie_auth_mode?: string;
  cookie_auth_label?: string;
  cookie_auth_candidates?: string[];
  cookie_auth_rejections?: Array<{
    key: string;
    label?: string;
    rejection?: YtdlpCookieRejection | null;
  }>;
  cookie_auth_smoke?: YtdlpAuthSmoke[];
  cookie_candidates: string[];
  install?: YtdlpInstallStatus;
  ffmpeg?: {
    ffmpeg?: BinaryStatus;
    ffprobe?: BinaryStatus;
  };
  netrc?: YtdlpNetrcStatus;
  spotiflac?: SpotiflacStatus;
  youtube?: Record<string, unknown>;
  js_runtime?: Record<string, unknown>;
  js_runtimes?: string[];
  remote_components?: string[];
  cookie_rejected?: boolean;
  cookie_rejection?: YtdlpCookieRejection | null;
  message: string;
}

// ── Plex ─────────────────────────────────────────────────────────────────────

export interface PlexStatusResponse extends ApiOkResponse {
  configured: boolean;
  connected: boolean;
  url: string;
  section_preference: string;
  machine_id: string;
  section_key: number | null;
  section_title: string | null;
  error: string | null;
  reason?: string | null;
  hint?: string;
}

// ── Plugin controls ──────────────────────────────────────────────────────────

export type PluginCommandName = 'ytimport' | 'ytupdate' | 'wlg' | 'aisauce';

export interface PluginCommandStatus {
  installed: boolean;
  enabled: boolean;
  runnable: boolean;
}

export interface PluginStatusResponse extends ApiOkResponse {
  installed: Partial<Record<PluginCommandName, boolean>>;
  enabled?: Partial<Record<PluginCommandName, boolean>>;
  status?: Partial<Record<PluginCommandName, PluginCommandStatus>>;
}

export interface PluginInstallLogResponse extends ApiOkResponse {
  log: string[];
}

/** One expected (missing) track on a missing-track recovery carrier. Canonical
 * album identity is the carrier's Release Group; each entry carries the
 * recording-level identity the verifier needs. See
 * backend/recovery_carrier.py `_normalise_expected_tracks`. Read-only. */
export interface RecoveryExpectedTrack {
  recording_id?: string;
  track?: number | string | null;
  disc?: number | string | null;
  duration?: number | string | null;
  title?: string;
}

/** The user-facing Download-Missing workflow stage of a recovery carrier.
 * Mirrors backend/recovery_carrier.py `workflow_stage` exactly (field names
 * unchanged). `stage_index` runs 0..6 along the 7-stage linear path
 * (missing→searching→downloading→verifying→importing→plex_sync→complete) and is
 * -1 for an off-path terminal (`needs_review`/`failed`). `terminal` marks a
 * stage the workflow rests at; `note` is an optional qualifier (e.g. why Plex
 * was skipped) and may be "". A best-effort Plex failure stays at `plex_sync`
 * with `terminal=false` (the import is already durable) — NOT a workflow
 * failure. Read-only; the frontend never constructs it. */
export interface RecoveryStage {
  stage: string;
  stage_index: number;
  label: string;
  terminal: boolean;
  note: string;
}

/** Structured missing-track recovery identity handed to the Review queue in
 * place of the old `allow_existing` boolean. Mirrors
 * backend/recovery_carrier.py `review_identity`. Surfaced both flattened on the
 * suggestion (`recovery_*`) and whole under `evidence.recovery_carrier`.
 * Read-only API shape; the frontend never constructs it. */
export interface RecoveryCarrierIdentity {
  /** User-facing Download-Missing workflow stage (ARCH-030 Phase-6). */
  recovery_stage?: RecoveryStage;
  recovery?: boolean;
  recovery_carrier_id?: string;
  /** Stable recovery identity key (schema v2); groups one-to-many staged folders. */
  recovery_identity_key?: string;
  /** The existing library album this download is being recovered into. */
  existing_album_id?: number;
  /** Canonical album identity (ADR-0002). */
  mb_releasegroupid?: string;
  /** Supporting edition-level Release ID (may be empty). */
  release_id?: string;
  destination_album_path?: string;
  wanted_tracks?: unknown[];
  expected_tracks?: RecoveryExpectedTrack[];
  /** Per expected-track download/verification status (status ∈ imported,
   * verified, downloaded, pending). Mirrors `_per_track_status`. */
  tracks?: RecoveryTrackStatus[];
  /** Acquisition provenance (carrier `source`): how/where the files came from. */
  provenance?: Record<string, unknown>;
  /** Canonical album matching decision contract v3 for this carrier. */
  matching_decision?: MatchingDecision;
  /** SINGLE review-row confidence derived from the contract
   * (contract_confidence). Empty when no decision has been computed yet. */
  confidence?: 'high' | 'medium' | 'review_required' | '' | string;
  /** Why the carrier is at review (verification_evidence.rejection_reason). */
  review_reason?: string;
  /** Equivalent-recording rule evidence per downloaded file: wanted vs the
   * recording the fingerprint matched, and why the rule accepted it or not.
   * Absent on backends that predate the rule. */
  identity_equivalence?: RecoveryIdentityEquivalence[];
}

/** One `_equivalence` evidence entry (backend/matching/recording.py). */
export interface RecoveryIdentityEquivalence {
  rule?: string;
  accepted?: boolean;
  failed?: string[];
  file?: string;
  wanted_recording_id?: string;
  matched_recording_id?: string;
  wanted_title?: string;
  matched_title?: string;
  wanted_artist?: string;
  matched_artist?: string;
  wanted_duration_s?: number | null;
  matched_duration_s?: number | null;
  file_duration_s?: number | null;
  duration_delta_s?: number | null;
  duration_tolerance_s?: number | null;
  /** AcoustID score, 0..1. */
  score?: number | null;
  /** Equivalence score threshold, 0..1 (backend key `min_score`). */
  min_score?: number | null;
  score_threshold?: number | null;
  version_markers?: string[];
  embedded_recording_id?: string;
  /** Failures on the wanted recording or the file itself. */
  wanted_failed?: string[];
  wanted_version_markers?: string[];
  /** MusicBrainz disambiguation of the wanted recording; null = not checked. */
  wanted_disambiguation?: string | null;
  /** One per top-tier matched recording, each with its own `failed`. Absent
   * on the first evidence shape, where only the top match is described. */
  members?: RecoveryEquivalenceMember[];
}

export interface RecoveryEquivalenceMember {
  recording_id?: string;
  title?: string;
  artist?: string;
  duration_s?: number | null;
  duration_delta_s?: number | null;
  score?: number | null;
  /** May include `release_group:<word>` from the album title. */
  version_markers?: string[];
  disambiguation?: string | null;
  failed?: string[];
}

export interface AiSuggestion {
  candidate_index?: number;
  candidate_type?: 'recording' | 'release' | 'release_group';
  /** Missing-track recovery (ARCH-030): the suggestion carries the structured
   * recovery identity flattened as `recovery_*`. `evidence.recovery_carrier`
   * holds the same identity whole. Read-only. */
  recovery?: boolean;
  recovery_carrier_id?: string;
  recovery_existing_album_id?: number;
  recovery_mb_releasegroupid?: string;
  recovery_release_id?: string;
  recovery_destination_path?: string;
  recovery_wanted_tracks?: unknown[];
  recovery_expected_tracks?: RecoveryExpectedTrack[];
  mb_trackid?: string;
  match_method?: string;
  candidate_evidence?: ReviewRecordingCandidate;
  selected_recording_candidate?: ReviewRecordingCandidate;
  recording_candidates?: ReviewRecordingCandidate[];
  selected_release?: RecordingLinkedRelease;
  linked_releases?: RecordingLinkedRelease[];
  conflicts?: string[];
  recommended_action?: string;
  requires_confirmation?: boolean;
  safety_result?: string;
  confidence_score?: number | null;
  missing_id_type?: string;
  mb_albumid?: string;
  representative_mb_albumid?: string;
  mb_releasegroupid?: string;
  mb_releasegroupurl?: string;
  release_group_primary_type?: string;
  album?: string;
  albumartist?: string;
  year?: number | null;
  label?: string;
  country?: string;
  confidence?: 'high' | 'medium' | 'low';
  reason?: string;
  mb_valid?: boolean;
  mb_url?: string;
  preflight?: ReviewPreflight | null;
  preflight_note?: string;
  track_mapping?: ImportWithIdPayload['track_mapping'];
  track_match_count?: number | null;
  mb_track_count?: number | null;
  local_track_count?: number | null;
  identity_validated?: boolean | null;
  candidate_identity_error?: string;
  representative_release_group_id?: string;
  rejected_representative_release_id?: string;
  review_evidence?: ReviewEvidence;
  origin_type?: ReviewOriginType;
  origin_label?: string;
  origin_id?: string;
  source_playlist_id?: string;
  source_playlist_name?: string;
  source_batch_id?: string;
  source_folder?: string;
  created_by_workflow?: string;
  /** Fallback Discogs match, set only when MusicBrainz search found nothing. */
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
  discogs_candidate?: {
    discogs_id?: number | string;
    discogs_url?: string;
    artist?: string;
    album?: string;
    year?: string;
    country?: string;
    format?: string;
    genre?: string;
  } | null;
  /** Structured AI-provider status (routes_library.py). Present on the
   * ai-suggest `suggestions` payload. The UI reads this (not a coarse
   * confidence string) to render a provider chip and to suppress AI
   * confidence when `contributed` is false. */
  ai_status?: AiStatus;
  /** Where the confidence came from: "ai", "musicbrainz" or "none". */
  confidence_source?: string;
}

export interface AiSuggestResponse extends ApiOkResponse {
  suggestion?: AiSuggestion;
  /** Structured AI-provider status + confidence provenance. routes_library.py
   * attaches these to the `suggestions` object; typed here too so top-level
   * callers can read them without narrowing. */
  ai_status?: AiStatus;
  confidence_source?: string;
  /** /api/items/<iid>/ai-suggest uses this key (plural) instead of
   * `suggestion` -- a pre-existing backend inconsistency, not replicated
   * here on purpose, just typed as-is so item-level callers can read it. */
  suggestions?: AiSuggestion & { mb_trackid?: string };
  mb_candidates?: ReviewCandidate[];
  selected_candidate?: ReviewCandidate | ReviewRecordingCandidate;
  selected_match?: ImportReviewSelectedMatch;
  recording_candidates?: ReviewRecordingCandidate[];
  acoustid_candidates?: unknown[];
  evidence?: ReviewEvidence;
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
  /** True when MusicBrainz was unreachable; results are local/fingerprint only. */
  musicbrainz_unavailable?: boolean;
  /** Set when AcoustID did not check fingerprints: not_configured,
   * auth_failed or lookup_failed. Empty when it ran. */
  acoustid_status?: string;
  acoustid_unavailable?: boolean;
}

export interface ImportReviewSelectedMatch {
  release_group_id: string;
  representative_release_id: string;
  artist: string;
  album: string;
  year: string;
  track_match_count: number | null;
  total_tracks: number | null;
  local_track_count: number | null;
  track_mapping: ImportWithIdPayload['track_mapping'];
  preflight_status: 'passed' | 'failed' | 'stale' | 'not_run';
  preflight_reason: string;
  is_release_group_usable: boolean;
  is_importable: boolean;
  is_partial_import: boolean;
  confidence_score: number | null;
  confidence_level: 'high' | 'medium' | 'low' | 'unverified' | 'blocked' | 'not_importable';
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
}

export interface ImportReviewManualIdPayload {
  review_item_id: string;
  musicbrainz_id: string;
  target_kind?: string;
  path?: string;
  album_id?: number;
  existing_album_id?: number;
  item_id?: number;
}

export interface ImportReviewManualIdResponse extends ApiOkResponse {
  entity_type: 'release' | 'release-group' | 'recording' | 'unknown';
  input_mbid?: string;
  release_group_id?: string;
  representative_release_id?: string;
  mb_trackid?: string;
  musicbrainz_url?: string;
  selected_match?: ImportReviewSelectedMatch;
  selected_recording_candidate?: ReviewRecordingCandidate;
  recording_candidates?: ReviewRecordingCandidate[];
  release_group_candidates?: Array<{
    mb_albumid: string;
    title: string;
    date: string;
    country: string;
    status: string;
    track_count: number;
  }>;
  status_lines?: string[];
  message?: string;
  error?: string;
}

export interface ReimportDiskPayload {
  aldir: string;
  mb_albumid: string;
  existing_album_id?: number;
  albumartist?: string;
}

export interface ImportWithIdPayload {
  path: string;
  mb_albumid: string;
  mb_releasegroupid?: string;
  existing_album_id?: number;
  selected_source_files?: string[];
  track_mapping?: Array<{
    num: number;
    local_title: string;
    mb_title: string;
    mb_trackid: string;
    status: string;
    source_path?: string;
  }>;
  ai_suggestion?: AiSuggestion;
  // #813: when true (default on the backend), an uncertain import is queued to
  // Review rather than failing outright. The human-confirmed "Confirm match &
  // import" path sends it explicitly.
  queue_review?: boolean;
}

export interface AutoEnqueueImportPayload extends ImportWithIdPayload {
  review_item_id?: string;
  confidence_score?: number | null;
  selected_match?: Record<string, unknown>;
  trigger_plex?: boolean;
}

export interface AutoEnqueueImportResponse extends JobStartResponse {
  queued: boolean;
  handled?: boolean;
  existing_job?: boolean;
  reconciled?: boolean;
  retryable?: boolean;
  status?: string;
  job_status?: string;
  pending_review_exists?: boolean;
  note?: string;
  eligibility?: {
    eligible: boolean;
    selected_track_count?: number;
    unmatched_file_count?: number;
    missing_release_track_count?: number;
    blocking_reasons?: string[];
  };
}

export interface ImportReviewRevalidatePayload {
  review_item_id?: string;
  review_item_ids?: string[];
  auto_enqueue?: boolean;
  limit?: number;
}

export interface ImportReviewRevalidatedMatch {
  release_group_id: string;
  representative_release_id: string;
  artist: string;
  album: string;
  year: string;
  track_match_count: number | null;
  total_tracks: number | null;
  local_track_count: number | null;
  track_mapping: ImportWithIdPayload['track_mapping'];
  preflight_status: 'passed' | 'failed' | 'stale' | 'not_run';
  preflight_reason: string;
  is_release_group_usable: boolean;
  is_importable: boolean;
  is_partial_import: boolean;
  confidence_score: number | null;
  confidence_level: 'high' | 'medium' | 'low' | 'unverified' | 'blocked' | 'not_importable';
  auto_fix_eligible: boolean;
  auto_fix_requires_review: boolean;
  auto_fix_reason: string;
  missing_track_count: number;
  match_count: number | null;
  preflight_ok: boolean | null;
  source: 'candidate';
}

export interface ImportReviewRevalidateItem {
  ok: boolean;
  review_item_id: string;
  path: string;
  selected_match?: ImportReviewRevalidatedMatch;
  eligibility?: AutoEnqueueImportResponse['eligibility'];
  queued?: boolean;
  job_id?: string;
  existing_job?: boolean;
  error?: string;
}

/** Counts and rows of a finished revalidation: the synchronous answer for up
 * to 25 items, and the job result of a larger one (#396). */
export interface ImportReviewRevalidateResult extends ApiOkResponse {
  reviewed_count: number;
  updated_count: number;
  queued_count: number;
  failed_count: number;
  items: ImportReviewRevalidateItem[];
}

/** More than 25 items (or all): 202 {ok, job_id, mode: 'job'} with no counts.
 * A second start while it runs is a 409 job_already_running that apiJson
 * turns into {ok, job_id, already_running}. */
export interface ImportReviewRevalidateJobStart extends ApiOkResponse {
  job_id: string;
  mode?: 'job';
  already_running?: boolean;
  replay?: boolean;
  job_status?: string;
}

export type ImportReviewRevalidateResponse = ImportReviewRevalidateResult | ImportReviewRevalidateJobStart;
export interface ImportTargetPreviewTrack {
  track: number;
  status: string;
  source_path: string;
  target_filename: string;
  target_path: string;
  target_exists: boolean;
  target_conflict: boolean;
  already_imported: boolean;
  same_as_source: boolean;
  unresolved_placeholder: boolean;
  uses_release_id_in_path: boolean;
}

/** One authoritative Import Review decision (backend/import_review_decision.py). */
export interface ImportReviewDecisionPayload {
  match_bucket: string;
  blocked: boolean;
  ready: boolean;
  can_apply: boolean;
  apply_block_reason: string;
  block_reason: string;
  next_action: string;
  action_label: string;
  selected_source_files: string[];
}

export interface ImportReviewDecisionResponse extends ApiOkResponse {
  decisions: ImportReviewDecisionPayload[];
}

export interface ImportTargetPreviewResponse extends ApiOkResponse {
  safe: boolean;
  status: 'safe' | 'blocked' | 'existing_folder';
  next_action?: 'import' | 'verify_or_cleanup_unmatched' | 'resolve_conflict' | 'blocked';
  cleanup_required_count?: number;
  blocked_reasons: string[];
  warnings: string[];
  /** Beets' selected path format; "" when no destination was computed. */
  path_template: string;
  /** "beets": album_path and track target paths are where Beets will write.
   * "unavailable": Beets could not say ahead of import (destination_reasons). */
  destination_source?: 'beets' | 'unavailable';
  destination_reasons?: string[];
  release_group_id: string;
  representative_release_id: string;
  artist_folder: string;
  album_folder: string;
  album_path: string;
  album_folder_uses_release_group_id: boolean;
  target_folder_exists: boolean;
  target_folder_conflict: boolean;
  existing_folder_reuse: boolean;
  already_imported_count: number;
  conflict_count: number;
  real_conflict_count?: number;
  placeholder_warning_count: number;
  release_id_path_warning_count: number;
  source_file_count: number;
  track_count: number;
  tracks_to_import_count?: number;
  unmatched_extra_count?: number;
  rejected_cleanup_count?: number;
  missing_album_track_count?: number;
  tracks: ImportTargetPreviewTrack[];
}

export interface ImportTargetPreviewPayload {
  path: string;
  release_group_id: string;
  representative_release_id?: string;
  artist?: string;
  album?: string;
  year?: string | number;
  existing_album_id?: number;
  track_mapping: Array<{
    num: number;
    local_title: string;
    mb_title: string;
    mb_trackid: string;
    status: string;
    source_path?: string;
  }>;
  selected_source_files?: string[];
  identity_validated?: boolean | null;
  candidate_identity_error?: string;
}

// Matches POST /api/import/review-folder/delete (routes_import.py ->
// library_service._delete_review_source_folder). Library files are quarantined
// (rollbackable), never deleted; everything else is deleted.
export interface DeleteReviewFolderResponse extends ApiOkResponse {
  operation_id?: string;
  deleted?: string[];
  quarantined?: Array<{ source: string; quarantined: string }>;
  files_removed?: number;
  status?: string;
}

export type ImportReviewFileCleanupAction =
  | 'quarantine_rejected'
  | 'quarantine_duplicate'
  | 'delete_rejected'
  | 'delete_duplicate';

export interface ImportReviewFileCleanupPayload {
  path: string;
  review_item_id?: string;
  files: string[];
  action: ImportReviewFileCleanupAction;
  allow_delete?: boolean;
}

export interface ImportReviewFileCleanupResponse extends ApiOkResponse {
  /** What ran. A delete_* request is downgraded to quarantine_* (#392). */
  action: ImportReviewFileCleanupAction;
  requested_action?: ImportReviewFileCleanupAction;
  downgraded_to_quarantine?: boolean;
  operation_id?: string;
  quarantined: Array<{ source: string; quarantined: string }>;
  deleted: string[];
  skipped: Array<{ path: string; reason: string }>;
  quarantined_count: number;
  deleted_count: number;
  skipped_count: number;
  remaining_audio_count: number;
  pending_review_removed: boolean;
  pending_review_updated: boolean;
  log?: string[];
}
export interface FolderStatsResponse extends ApiOkResponse {
  path: string;
  exists: boolean;
  audio_count: number;
  art_count: number;
  other_count: number;
  total_count: number;
}

// ── Config / health ───────────────────────────────────────────────────────────

export interface HealthChecks {
  app: boolean;
  beets_web: boolean;
  beets_webmanager_plugin: boolean;
  lidarr_key: boolean;
  discogs_token: boolean;
  slskd_key: boolean;
  openai_key: boolean;
}

export interface HealthResponse extends ApiOkResponse {
  checks: HealthChecks;
  /** Per-provider VALIDITY signal (last classified outcome), distinct from
   * `checks` which reports env-var PRESENCE only. Keyed by provider name
   * (e.g. "ai", "acoustid", "lidarr"). From provider_boundary.provider_health. */
  provider_health?: Record<string, ProviderHealthRow>;
}

export interface StatsResponse {
  tracks: number;
  albums: number;
  artists: number;
}

export interface ConfigFileResponse extends ApiOkResponse {
  content: string;
  revision: string;
  has_backup: boolean;
  backup_ts: number | null;
}

export interface ConfigSaveResponse extends ApiOkResponse {
  revision?: string;
  backed_up?: boolean;
  restart_required?: boolean;
  message?: string;
}
export type MusicFormatLayout = 'mono' | 'stereo' | '2.1' | '5.1' | '7.1' | 'atmos';
export type MusicFormatKey = 'flac' | 'mp3' | 'aac' | 'alac' | 'opus' | 'wav' | 'eac3' | 'truehd';

export interface MusicFormatPreferences {
  allowed_layouts: Record<MusicFormatLayout, boolean>;
  allow_atmos: boolean;
  custom_max_channels: number | null;
  preferred_formats: MusicFormatKey[];
  rejected_download_handling: 'quarantine' | 'delete';
  replacement_fallback: {
    keep_current: boolean;
    mark_needs_replacement: boolean;
    queue_retry: boolean;
    try_lower_ranked: boolean;
    try_alternate_source: boolean;
    allow_temporary_exception: boolean;
  };
}

export interface MusicFormatPreferencesResponse extends ApiOkResponse {
  preferences: MusicFormatPreferences;
  /** Optimistic-concurrency token; send it back as expected_revision on save. */
  revision: string;
}

export interface MusicFormatReplacementTrack {
  item_id?: number;
  path: string;
  artist?: string;
  album?: string;
  title?: string;
  status: string;
  replacement_status?: string;
  reason?: string;
  attempt_count?: number;
  failure_stage?: string;
  failure_reason?: string;
  retryable?: boolean;
  next_retry_at?: number;
  replacement_identity_key?: string;
  mb_trackid?: string;
  mb_releasegroupid?: string;
  queued_retry?: boolean;
  updated_at?: number;
}

export interface MusicFormatReplacementStatusResponse extends ApiOkResponse {
  tracks: MusicFormatReplacementTrack[];
  updated_at?: number;
}


// ── Import Intake ─────────────────────────────────────────────────────────────

export interface PreflightFolder {
  path: string;
  name: string;
  audio_files: number;
  already_in_library: boolean;
}

export interface PreflightResponse extends ApiOkResponse {
  path: string;
  audio_files: number;
  audio_folders: number;
  already_in_library_folders: number;
  pending_review: number;
  unsupported_files: number;
  empty_dirs: number;
  artist_folder_groups: number;
  folders: PreflightFolder[];
}

// ── Import history ────────────────────────────────────────────────────────────

export interface RecentImport {
  matched_at?: number | string;
  imported_at?: number | string;
  original_path?: string;
  original_folder?: string;
  aldir?: string;
  artist: string;
  album: string;
  year: string | number;
  mb_albumid: string;
  /** The library album and its canonical release group (WB-01; absent on older entries). */
  album_id?: number;
  mb_releasegroupid?: string;
  /** Older entries without album_id: the one library album holding mb_albumid. Cover art only, never identity. */
  art_album_id?: number;
  /** When the albums holding mb_albumid have differing art: the row folder's own cover file, for /api/disk-art. */
  art_disk_path?: string;
  mb_url?: string;
  confidence?: string;
  reason?: string;
  tracks?: number;
}

export interface RecentImportsResponse {
  imports: RecentImport[];
}

export interface AiMatchHistoryResponse extends ApiOkResponse {
  history: RecentImport[];
}

// ── Artist alias review ───────────────────────────────────────────────────────

export interface ArtistIdGroupName {
  name: string;
  album_count: number;
  track_count: number;
  credits: Array<{ name: string; count: number }>;
}

export interface ArtistIdGroup {
  mb_artistid: string;
  reject_key?: string;
  canonical: string;
  album_count: number;
  names: ArtistIdGroupName[];
}

export interface ArtistIdGroupsResponse extends ApiOkResponse {
  groups: ArtistIdGroup[];
  hidden_count?: number;
}

export interface MbidStatusExample {
  album_id: number;
  item_id?: number;
  artist: string;
  album: string;
  title?: string;
  tracks?: number;
  year?: number;
  track?: number;
  disc?: number;
  path?: string;
  album_mb_albumid?: string;
  item_mb_albumid?: string;
}

export interface MbidStatusResponse extends ApiOkResponse {
  root: string;
  total_albums: number;
  missing_album_mb: number;
  total_tracks: number;
  missing_track_mb: number;
  item_release_gap_rows?: number;
  albums_with_item_release_gaps?: number;
  track_recording_gap_rows?: number;
  albums_with_track_recording_gaps?: number;
  inferred_album_mbid_rows?: number;
  template_token_rows?: number;
  albums_with_template_tokens?: number;
  examples: MbidStatusExample[];
  release_gap_examples?: MbidStatusExample[];
  track_gap_examples?: MbidStatusExample[];
  template_token_examples?: MbidStatusExample[];
}

export interface MbidUnresolvedAlbum {
  album_id: number;
  label: string;
  reason: string;
}

export interface MbidStickingRepairResult {
  albums_checked?: number;
  albums_changed?: number;
  release_item_rows?: number;
  track_rows?: number;
  inferred_album_rows?: number;
  unlinked_track_gap_albums?: number;
  resolved_album_rows?: number;
  unresolved_albums?: MbidUnresolvedAlbum[];
  unresolved_count?: number;
  skipped_already_fixed?: number;
  failed_count?: number;
  dry_run?: boolean;
}

export interface RgidGroupAlbum {
  album_id: number;
  albumartist: string;
  album: string;
  year: number;
  track_count: number;
  mb_albumid: string;
  aldir: string;
}

export interface RgidCandidateRelease {
  mb_albumid: string;
  title: string;
  date: string;
  country: string;
  status: string;
  track_count: number;
}

export interface RgidResolution {
  decision: string;
  reason: string;
  album_ids: number[];
  updated_at: number;
}

export interface RgidGroupDetailResponse {
  ok: boolean;
  error?: string;
  mb_releasegroupid: string;
  albums: RgidGroupAlbum[];
  merge_safe?: boolean;
  merge_target_album_id?: number;
  merge_source_album_ids?: number[];
  merge_reason?: string;
  merge_blockers?: string[];
  resolution?: RgidResolution | null;
  candidate_releases: RgidCandidateRelease[];
}

export interface LeakedDbPathRow {
  item_id: number;
  album_id: number;
  db_path: string;
  abs_path: string;
  resolved_path: string | null;
  file_exists_at_db_path: boolean;
  file_exists_at_resolved: boolean;
  safe: boolean;
  skip_reason: string;
  error?: string;
}

export interface LeakedDbPathsResponse extends ApiOkResponse {
  total: number;
  safe_count: number;
  unsafe_count: number;
  rows: LeakedDbPathRow[];
}

export interface LeakedDbPathsFixResult {
  fixed: number;
  skipped: number;
  errors: number;
  dry_run: boolean;
  total_scanned: number;
  safe_found: number;
  rows: LeakedDbPathRow[];
}

export interface FolderPlaceholderRow {
  folder: string;
  artist: string;
  name: string;
  clean_name: string | null;
  proposed_folder: string | null;
  placeholder_type: 'literal_placeholder' | 'template_token';
  placeholder_desc: string;
  is_empty: boolean;
  file_count: number;
  audio_count: number;
  db_album_ids: number[];
  db_item_count: number;
  target_exists: boolean;
  missing_rgid?: boolean;
  safe: boolean;
  skip_reason: string;
}

export interface FolderPlaceholderScanResult extends ApiOkResponse {
  total: number;
  safe_count: number;
  unsafe_count: number;
  rows: FolderPlaceholderRow[];
}

export interface FolderPlaceholderReview {
  ok?: boolean;
  source_path: string;
  target_path?: string | null;
  proposed_path: string | null;
  source_exists: boolean;
  target_exists: boolean;
  source_empty?: boolean;
  source_is_empty: boolean;
  target_is_empty: boolean;
  source_file_count: number;
  source_audio_count: number;
  target_file_count: number;
  target_audio_count: number;
  source_only_files: string[];
  target_only_files: string[];
  matching_files: string[];
  conflicting_files: string[];
  source_db_items: number;
  source_db_album_ids: number[];
  source_known_rgid: string | null;
  source_has_placeholder: boolean;
  source_has_unresolved_token: boolean;
  source_folder_rgid: string | null;
  target_folder_rgid: string | null;
  safety_status?: string;
  safe?: boolean;
  blocking_reasons?: string[];
  action: string;
  suggested_actions: string[];
  reasons_blocked: string[];
  preview_token?: string;
  error?: string | null;
}

export interface FolderPlaceholderMergeConflict {
  filename: string;
  source_path: string;
  target_path: string;
  source_size: number;
  target_size: number;
  same_size: boolean;
}

export interface FolderPlaceholderMergePreview {
  ok?: boolean;
  source_path: string;
  target_path: string;
  moves: Array<{ from: string; to: string; source?: string; target?: string; relative_path?: string; size?: number }>;
  conflicts: FolderPlaceholderMergeConflict[];
  matching_files?: Array<{ source: string; target: string; relative_path: string; size: number }>;
  db_items_in_source: number;
  db_path_updates_needed: Array<{ item_id: number; old_path: string; new_path: string }> | boolean;
  safe: boolean;
  blocking_reasons: string[];
  source_will_be_empty_after_move: boolean;
  folders_to_remove_if_empty: string[];
  preview_token?: string;
  error?: string;
}

export interface FolderPlaceholderApplyResult {
  ok: boolean;
  action?: string;
  removed?: string;
  renamed_from?: string;
  renamed_to?: string;
  moved?: Array<{ source: string; target: string }>;
  removed_folders?: string[];
  changed_count?: number;
  error?: string;
}

export interface FolderPlaceholderApplySafeRenamesResult {
  renamed: number;
  skipped: number;
  failed: number;
  total: number;
  summary: string;
}

/** One side of a contested reconciliation slot (canonical backend evidence). */
export interface ReconciliationSide {
  item_id: number;
  path: string;
  recording_id: string;
  release_id: string;
  release_group_id: string;
  identity_proof: string;
  confidence_state: string;
  acoustid: { status?: string; recording_id?: string; score?: number };
  hard_conflicts: string[];
  review_reasons: string[];
}

/** Import reconciliation decision held for review: both files were kept. */
export interface ReconciliationReview {
  review_id: string;
  kind: 'contested_slot' | 'album_identity_unproven' | string;
  status: 'open' | 'resolved' | string;
  outcome?: 'keep_both_review' | 'conflict' | string;
  existing_album_id: number;
  imported_album_id: number;
  release_group_id: string;
  release_id: string;
  disc?: number;
  track?: number;
  target_recording_id?: string;
  existing?: ReconciliationSide;
  imported?: ReconciliationSide;
  reasons: string[];
  recommended_action: string;
}

export interface ReconciliationReviewsResponse {
  ok: boolean;
  reviews: ReconciliationReview[];
  count: number;
}

export type ReconciliationChoice = 'keep_existing' | 'keep_imported' | 'keep_both';

// ── Unattended duplicate deletion (authorization + review proposal) ─────────
export interface DuplicateProposalCopy {
  path: string;
  size: number | null;
  item_id: number | null;
  album_id: number | null;
  recording_id: string;
  disc: number | null;
  track: number | null;
  format?: string;
  bitrate?: number | null;
}

export interface DuplicateProposalRow {
  delete: DuplicateProposalCopy;
  keep: DuplicateProposalCopy;
  match_type: string;
  release_relation: string;
  fingerprint: {
    verified: boolean;
    shared_recording_id: string;
    delete_copy_recording_ids: string[];
    keep_copy_recording_ids: string[];
  };
  embedded_id_contradicts_fingerprint: boolean;
  keep_reason?: string;
  action?: 'delete' | 'replacement_review';
  byte_identical?: boolean;
}

export interface UnattendedCleanupStatus extends ApiOkResponse {
  authorization: {
    unattended_delete_enabled: boolean;
    changed_at: number | null;
    changed_by: string;
    reason: string;
  };
  music_root: string;
  last_run_summary: Record<string, unknown>;
  proposal: DuplicateProposalRow[];
}

// ── Untracked files (ARCH-021) ──────────────────────────────────────────────
// The backend owns action, eligibility, safety result and reason; the UI only
// displays them.
export interface UntrackedCandidateRow {
  path: string;
  size?: number;
  category: string;
  action: 'attach' | 'track_for_replacement' | 'quarantine' | null;
  action_eligibility: 'plannable' | 'not_eligible';
  requires_review: boolean;
  safety_result: string;
  conflicts: string[];
  reason: string;
  evidence: Record<string, unknown>;
}

export interface UntrackedCandidatesResponse extends ApiOkResponse {
  total: number;
  offset: number;
  limit: number;
  rows: UntrackedCandidateRow[];
}

export interface UntrackedInventorySummaryResponse extends ApiOkResponse {
  summary: {
    untracked_audio_files: number;
    audio_files_on_disk: number;
    counts: Record<string, number>;
    stats: Record<string, unknown>;
  } | null;
}

export interface UntrackedRecoveryPlanResponse extends ApiOkResponse {
  operation_id?: string;
  status?: string;
  action?: string;
  code?: string;
  error?: string;
  evidence?: Record<string, unknown>;
  files?: Array<{ path: string; sha256: string; duplicate_of: string }>;
  refused?: Array<{ path: string; reason: string }>;
}

export interface UntrackedTransactionResponse extends ApiOkResponse {
  status?: string;
  verification_problems?: string[];
}

// ── Recover My Uploads ──────────────────────────────────────────────────────
// Re-downloading a user's OWN YouTube/SoundCloud uploads through the guarded
// yt-dlp path. The backend owns every decision (provenance_status / category);
// the UI only maps those to labels and lists/filters/confirms.

/** One of the backend provenance states, plus error categories. Kept open
 * (`| string`) so an unknown value never breaks the UI — it falls through to
 * the "Download failed" label. */
export type RecoverProvenanceStatus =
  | 'accessible'
  | 'auth-needed'
  | 'unsupported-format'
  | 'genuinely-DRM'
  | 'unavailable'
  | 'recovered'
  | 'verified'
  | 'imported'
  | 'rate-limited'
  | 'access-restricted'
  | 'expired-url'
  | 'hls-assembly'
  | 'format'
  | 'misconfig'
  | 'unknown'
  | string;

export interface RecoverFormat {
  format_id?: string;
  ext?: string;
  acodec?: string;
  vcodec?: string;
  abr?: number | null;
  tbr?: number | null;
  asr?: number | null;
  protocol?: string;
  has_drm?: boolean;
  filesize?: number | null;
  format_note?: string;
}

/** Sanitized best-audio summary from the probe's stream diagnostics. */
export interface RecoverBestAudioFormat {
  format_id?: string;
  ext?: string;
  acodec?: string;
  vcodec?: string;
  protocol?: string;
  transport?: string;
  abr?: number | null;
  asr?: number | null;
  lossless?: boolean;
  format_note?: string;
}

/** Read-only, already-sanitized stream diagnostics. The backend never puts
 * content keys, license payloads, cookies, or tokens here; the UI additionally
 * only renders the explicit fields below. */
export interface RecoverStreamDiagnostics {
  protocols?: string[];
  manifest_types?: string[];
  has_hls?: boolean;
  has_dash?: boolean;
  has_sabr?: boolean;
  has_progressive?: boolean;
  fragmented_format_count?: number;
  total_format_count?: number;
  audio_format_count?: number;
  accessible_audio_format_count?: number;
  drm_format_count?: number;
  lossless_available?: boolean;
  /** "none" | "partial" | "full" | ... — backend-owned. */
  drm_status?: string;
  eme_detected?: boolean;
  /** DRM scheme names (e.g. "widevine"), never content keys. */
  key_systems?: string[];
  best_audio_format?: RecoverBestAudioFormat | null;
}

/** User-asserted legal basis for recovering an upload. The backend validates it;
 * an asserted basis is a claim, never independently confirmed by this value. */
export type RecoverAuthorizationBasis =
  | 'original_creation'
  | 'own_account'
  | 'licensed_permission'
  | 'open_license';

/** What the UI sends with a fetch/import request. */
export interface RecoverAuthorizationInput {
  basis: RecoverAuthorizationBasis;
  note?: string;
}

/** The recorded authorization carried on a sanitized diagnostic/run/item.
 * asserted_* is the user's claim; verified_* is independent evidence ONLY.
 * Never fabricate `verified` client-side — render only what the backend sends. */
export interface RecoverAuthorization {
  asserted_basis?: RecoverAuthorizationBasis | string;
  asserted_note?: string;
  verified?: boolean;
  verified_basis?: string | null;
  verified_evidence?: string | null;
  platform?: string | null;
  recorded_at?: string | null;
}

export interface RecoverAuthDiagnostics {
  cookie_state?: 'none' | 'invalid' | 'rejected' | 'ok' | string;
  configured?: boolean;
  signature?: string | null;
  authenticated_session_likely?: boolean;
  auth_required_by_target?: boolean;
  availability?: string;
  session_status?: string;
  message?: string;
  remediation?: string;
}

export interface RecoverProbeResponse extends ApiOkResponse {
  platform?: string;
  title?: string;
  uploader?: string;
  duration?: number | null;
  webpage_url?: string;
  provenance_status?: RecoverProvenanceStatus;
  category?: string;
  is_collection?: boolean;
  entry_count?: number;
  formats?: RecoverFormat[];
  selected_format?: string;
  recommended_format?: string;
  quality?: string;
  lossless?: boolean;
  authorized_access?: boolean;
  stream_diagnostics?: RecoverStreamDiagnostics;
  auth_diagnostics?: RecoverAuthDiagnostics;
  authorization?: RecoverAuthorization;
}

/** A single URL's outcome inside a persisted run (recovered/failed/imported/…). */
export interface RecoverRunItem {
  url?: string;
  title?: string;
  uploader?: string;
  status?: string;
  recovered?: boolean;
  provenance_status?: RecoverProvenanceStatus;
  category?: string;
  message?: string;
  action?: string;
  authorization?: RecoverAuthorization;
}

export interface RecoverRun {
  run_id: string;
  job_id?: string;
  status?: string;
  cookie_state?: string;
  urls?: string[];
  recovered_count?: number;
  failed_count?: number;
  imported_count?: number;
  skipped_existing_count?: number;
  import_failed_count?: number;
  recovered?: RecoverRunItem[];
  failed?: RecoverRunItem[];
  imported?: RecoverRunItem[];
  skipped_existing?: RecoverRunItem[];
  import_failed?: RecoverRunItem[];
  playlist_coverage?: Record<string, unknown>;
  retry_of?: string;
  retry_count?: number;
  created_at?: string;
  updated_at?: string;
  authorization?: RecoverAuthorization;
}

export interface RecoverRunsResponse extends ApiOkResponse {
  total?: number;
  runs?: RecoverRun[];
}

export interface RecoverFetchResponse extends ApiOkResponse {
  run_id?: string;
  job_id?: string;
  retry_of?: string;
  retry_count?: number;
}

export interface RecoverRetryResponse extends ApiOkResponse {
  run_id?: string;
  job_id?: string;
  retry_of?: string;
}

export interface RecoverImportResponse extends ApiOkResponse {
  run_id?: string;
  job_id?: string;
  status?: string;
}

/** GET /api/library/snapshot/status (System > Maintenance). Times are epoch seconds. */
export interface LibrarySnapshotRun {
  scope: 'full' | 'targeted';
  trigger: string;
  status: 'running' | 'success' | 'failed' | 'interrupted';
  started_at?: number | null;
  finished_at?: number | null;
  duration_seconds?: number | null;
  folders_examined?: number;
  entries_read?: number;
  top_folders_rescanned?: number;
  discrepancies?: { missing_files?: number; disk_only_albums?: number; path_unavailable?: number };
  changes?: { items_added?: number; items_removed?: number; items_moved?: number; folders_changed?: number; paths_reported?: number };
  snapshot_bytes?: number;
  error?: string;
}

export interface LibrarySnapshotStatusResponse extends ApiOkResponse {
  status: 'initializing' | 'updating' | 'ready';
  snapshot: { exists: boolean; built_at: number | null; full_built_at: number | null; size_bytes: number; top_level_folders: number };
  settings: {
    auto_enabled: boolean;
    full_time: string;
    defer_max_hours: number;
    folder_check_minutes: number;
    lidarr_poll_minutes: number;
    lidarr_configured: boolean;
  };
  running: { job_id: string; scope: string; trigger: string; started_at: number | null } | null;
  pending_changes: boolean;
  next_full_at: number | null;
  manual_requested_at: number | null;
  deferred: { since: number; reason: string; until: number } | null;
  retry: { at: number | null; attempts: number; error: string } | null;
  last_success_at: number | null;
  last_full_success_at: number | null;
  last_run: LibrarySnapshotRun | null;
  last_folder_check: { at: number; changed: number; ok: boolean } | null;
  lidarr: { enabled: boolean; last_poll_at: number | null; last_success_at: number | null; next_poll_at: number | null; last_error: string };
}

export interface LibrarySnapshotRescanResponse extends ApiOkResponse {
  status: 'started' | 'queued' | 'deferred' | 'busy' | 'already_running';
  job_id?: string;
}
