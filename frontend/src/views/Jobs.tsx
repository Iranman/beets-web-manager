import { formatShortDateTime } from '../lib/dates';
import {
  Dialog,
  DialogBackdrop,
  DialogPanel,
  DialogTitle,
  Switch,
} from '@headlessui/react';
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import LinearProgress from '@mui/material/LinearProgress';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { Link, useSearchParams } from 'react-router';
import {
  applyAlbumFolderCleanupIssue,
  applySafeAlbumFolderCleanup,
  fetchMissingArt,
  rebuildAlbumArt,
  fixGenres,
  getAlbumFolderCleanupReport,
  getJobResult,
  scanAlbumFolders,
  startCleanAll,
  startMbFullSync,
  startMbidStickingRepair,
  startMbsyncAll,
  syncDeleted,
} from '../api/client';
import { apiDelete, apiGet, apiPost, formatTransportErrorMessage } from '../lib/api';
import {
  CANCELLING_LABEL,
  JOB_FEED_PHASE_ORDER,
  buildJobFeed,
  cleanJobLogLine,
  friendlyJobTitle,
  isTechnicalLogNoise,
  summarizeJobResult,
  REVIEW_QUEUE_PATH,
  type JobFeedItem,
  type JobFeedStatus,
  type PathHit,
} from '../lib/jobFeed';
import { useGlobalJobs, useInterval, useJobPoll } from '../lib/hooks';
import { panelError } from '../lib/errors';
import { CleanEmptyState } from '../components/CleanPanel';
import { useEngineOffline, useReloadOnEngineReturn } from '../components/EngineOfflineBanner';
import type { ApiOkResponse } from '../api/types';
import type {
  Job,
  JobListResponse,
  JobLogFeedResponse,
  JobState,
  JobStatus,
} from '../types/api';
import { AlbumTracksPanel } from '../features/albumtracks/AlbumTracksPanel';
import { ArtistAliasPanel } from '../features/artistAlias/ArtistAliasPanel';
import { ArtistFoldersPanel } from '../features/artistfolders/ArtistFoldersPanel';
import { DedupPanel } from '../features/dedup/DedupPanel';
import { LibraryHealthPanel } from '../features/libraryHealth/LibraryHealthPanel';
import { LeakedPathsPanel } from '../features/leakedPaths/LeakedPathsPanel';
import { FolderPlaceholdersPanel } from '../features/leakedPaths/FolderPlaceholdersPanel';
import { PlaylistQualityPanel } from '../features/playlists/PlaylistQualityPanel';
import { RecoveryStatusPanel } from '../features/recovery/RecoveryStatusPanel';
import { SleeveArt, albumArtSources, jobArtSources } from '../components/SleeveArt';
import { RecordRing } from '../components/RecordRing';

// ─── Types ───────────────────────────────────────────────────────────────────

type StatusFilter = 'all' | JobStatus;
type JobOpenOptions = { raw?: boolean };

type LiveJobGroup = {
  job_id: string;
  label: string;
  status: JobStatus;
  lines: string[];
  entries: JobLogFeedResponse['entries'];
  created_at?: number;
  started_at?: number;
  finished_at?: number;
};
type ConfirmAction =
  | { kind: 'kill'; job: Job }
  | { kind: 'clear' }
  | null;

interface WorkflowAction {
  value: string;
  label: string;
  description: string;
  dangerous?: boolean;
  confirm?: string;
}

type MaintenanceTaskStatus = 'pending' | 'running' | 'complete' | 'failed' | 'skipped';

interface MaintenanceTaskView {
  id: string;
  label: string;
  status: MaintenanceTaskStatus;
  detail?: string;
}

interface MaintenanceRunnerResumeSummary {
  resumable?: boolean;
  previous_status?: string;
  completed_count?: number;
  remaining_count?: number;
  next_task?: string;
  next_task_label?: string;
  updated_at?: number;
}

interface MaintenanceRunnerReportResponse extends ApiOkResponse {
  exists: boolean;
  report: Record<string, unknown>;
  resumable?: boolean;
  resume?: MaintenanceRunnerResumeSummary;
}

interface AlbumFolderScanSummary {
  [key: string]: unknown;
  total_issues?: number;
  issues_found?: number;
  safe_fixes?: number;
  needs_review?: number;
  review_needed?: number;
  blocked?: number;
  completed?: number;
  empty_folders?: number;
  duplicate_tracks?: number;
  artwork_moved?: number;
  rgid_missing_stamp?: number;
  placeholder_issues?: number;
  files_moved?: number;
  folders_deleted?: number;
  duplicate_files_quarantined?: number;
  artist_folders_scanned?: number;
  album_folders_scanned?: number;
}

interface AlbumFolderIssue {
  id?: string;
  artist?: string;
  album?: string;
  release_group_id?: string;
  /** Cached cover only; empty when the release-art cache had none at scan time. */
  cover_art_url?: string;
  current_folders?: string[];
  current_folder_names?: string[];
  canonical_folder?: string;
  proposed_canonical_folder?: string;
  proposed_action?: string;
  safety?: string;
  risk_level?: string;
  risk_reason?: string;
  status?: string;
  issue_types?: string[];
  blocking_reasons?: string[];
  audio_files_to_move?: Array<Record<string, unknown>>;
  duplicate_files_to_quarantine?: Array<Record<string, unknown>>;
  artwork_files_to_move?: Array<Record<string, unknown>>;
  unknown_files?: Array<Record<string, unknown>>;
  conflicts?: Array<Record<string, unknown>>;
  final_folder_layout?: string[];
  files_to_move?: number;
  files_to_safe_delete?: number;
  folders_to_remove?: string[];
  /** false for report-only issues (e.g. only empty subfolders): no fix exists. */
  apply_available?: boolean;
}

interface AlbumFolderJobResult {
  summary?: AlbumFolderScanSummary;
  final_summary?: AlbumFolderScanSummary;
  issues?: AlbumFolderIssue[];
}

// ─── Constants ───────────────────────────────────────────────────────────────

const numberFmt = new Intl.NumberFormat();

const STATUS_OPTIONS: Array<{ value: StatusFilter; label: string }> = [
  { value: 'all', label: 'All' },
  { value: 'running', label: 'Running' },
  { value: 'failed', label: 'Failed' },
  { value: 'success', label: 'Completed' },
  { value: 'cancelled', label: 'Cancelled' },
  { value: 'recovery_required', label: 'Recovery required' },
];
const HISTORY_STATUS_OPTIONS = STATUS_OPTIONS.filter((option) => option.value !== 'running');

const MAINTENANCE_TASKS: MaintenanceTaskView[] = [
  { id: 'library_health', label: 'DB Health Check', status: 'pending' },
  { id: 'missing_files', label: 'Missing Files Scan', status: 'pending' },
  { id: 'artist_alias', label: 'Artist Alias Check', status: 'pending' },
  { id: 'artist_folder_merge', label: 'Artist Folder Merge', status: 'pending' },
  { id: 'release_group_merge', label: 'Release Group Merge', status: 'pending' },
  { id: 'duplicates', label: 'Duplicate Track Scan', status: 'pending' },
  { id: 'folder_scan', label: 'Folder Name Scan', status: 'pending' },
  { id: 'folder_safe_renames', label: 'Folder Safe Renames', status: 'pending' },
  { id: 'artwork', label: 'Artwork Fetch', status: 'pending' },
  { id: 'genres', label: 'Genre Tagging', status: 'pending' },
  { id: 'final_verification', label: 'Final Verification', status: 'pending' },
  { id: 'stale_jobs', label: 'Stale Job Cleanup', status: 'pending' },
  { id: 'playlist_refs', label: 'Playlist Reference Check', status: 'pending' },
];

// The Clean All phases that can change the library (CLEAN_ALL_MUTATING_TASKS in
// routes_maintenance.py) and whether Transactions can undo what each applies.
// Copy only; the backend owns the phases and the rollback gate.
const CLEAN_ALL_CHANGE_PHASES: { label: string; change: string; undo: boolean }[] = [
  { label: 'Missing Files Scan', change: 'removes Beets rows whose audio files are gone', undo: false },
  { label: 'Root Folder Repair', change: 'retags and moves misplaced root-level album folders into their artist folder', undo: true },
  // Artist Folder Merge is left out: the engine refuses every folder change
  // (artist_folder_mode_unsupported), so it changes nothing.
  { label: 'Release Group Merge', change: 'moves album artwork into the kept album folder and removes empty leftover album folders (moving audio between duplicate folders is not available yet)', undo: true },
  { label: 'Duplicate Track Scan', change: 'quarantines proven duplicates, only if unattended dedup is enabled', undo: true },
  { label: 'Artwork Fetch', change: 'saves cover art for albums missing it', undo: true },
  { label: 'Genre Tagging', change: 'writes genres for albums missing them', undo: true },
];

const CLEAN_ALL_PIPELINE = [
  'Scanning',
  'Fingerprinting',
  'Matching',
  'Verifying',
  'Repairing',
  'Replacing',
  'Organizing',
  'Syncing',
];

const CLEAN_ALL_COUNT_LABELS = [
  ['scanned', 'Scanned'],
  ['verified', 'Verified'],
  ['fixed', 'Fixed'],
  ['replaced', 'Replaced'],
  ['removed', 'Removed'],
  ['needs_submission', 'Needs Submission'],
  ['needs_review', 'Needs Review'],
  ['failed', 'Failed'],
] as const;

type CleanAllCountKey = typeof CLEAN_ALL_COUNT_LABELS[number][0];


const MAX_VISIBLE_ITEMS_PER_STEP = 8;


// ─── Storage helpers ──────────────────────────────────────────────────────────

// ─── Utilities ───────────────────────────────────────────────────────────────

function cx(...classes: Array<string | false | null | undefined>) {
  return classes.filter(Boolean).join(' ');
}

function formatClock(ts?: number) {
  if (!ts) return '—';
  return new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function formatEta(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)}s remaining`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return `${m}m ${s}s remaining`;
}

function formatDuration(job: Job) {
  if (!job.started_at) return '';
  const end = job.finished_at ?? Date.now() / 1000;
  const s = Math.max(0, end - job.started_at);
  if (s < 60) return `${s.toFixed(1)}s`;
  return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`;
}

function groupFeedEntries(feedEntries: JobLogFeedResponse['entries']): LiveJobGroup[] {
  const map = new Map<string, LiveJobGroup>();
  for (const entry of feedEntries) {
    const key = entry.job_id;
    if (!map.has(key)) {
      map.set(key, {
        job_id: key,
        label: entry.label || key,
        status: entry.status,
        lines: [],
        entries: [],
        created_at: entry.created_at,
        started_at: entry.started_at,
        finished_at: entry.finished_at,
      });
    }
    const group = map.get(key)!;
    group.status = entry.status;
    group.started_at = entry.started_at ?? group.started_at;
    group.finished_at = entry.finished_at ?? group.finished_at;
    group.lines.push(entry.message);
    group.entries.push(entry);
  }
  return [...map.values()].reverse();
}

function feedGroupForJob(job: Job | null, groups: LiveJobGroup[]) {
  if (!job) return null;
  return groups.find((group) => group.job_id === job.job_id || group.label === job.label) ?? null;
}

function jobMatches(job: Job, status: StatusFilter, query: string) {
  if (status !== 'all' && job.status !== status) return false;
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  const meta = job.metadata ? Object.values(job.metadata).join(' ') : '';
  return `${job.job_id} ${job.label} ${job.status} ${meta}`.toLowerCase().includes(needle);
}

function isMaintenanceRunnerJob(job: Job) {
  return job.metadata?.type === 'maintenance-runner';
}

function maintenanceStatusLabel(job: Job | null) {
  if (!job) return 'Idle';
  if (job.cancelling) return CANCELLING_LABEL;
  const state = structuredState(job);
  const raw = String(state?.maintenance_status || '').toLowerCase();
  if (raw === 'complete') return 'Complete';
  if (raw === 'cancelled' || job.status === 'cancelled') return 'Cancelled';
  if (raw === 'partial') return 'Partial';
  if (raw === 'completed_with_item_failures') return 'Completed with issues';
  if (raw === 'failed') return 'Failed';
  if (job.status === 'running' || raw === 'running') return 'Running';
  if (job.status === 'failed' || job.status === 'killed') return 'Failed';
  if (job.status === 'success') return 'Complete';
  return 'Idle';
}

function taskStatus(value: unknown): MaintenanceTaskStatus {
  return value === 'running' || value === 'complete' || value === 'failed' || value === 'skipped'
    ? value
    : 'pending';
}

function maintenanceTasksFromState(state: JobState | null | undefined): MaintenanceTaskView[] {
  const raw = state?.maintenance_tasks;
  if (!Array.isArray(raw)) return MAINTENANCE_TASKS;
  const byId = new Map<string, MaintenanceTaskView>();
  for (const item of raw) {
    if (!isRecord(item)) continue;
    const id = String(item.id || '');
    const label = String(item.label || '');
    if (!id || !label) continue;
    byId.set(id, {
      id,
      label,
      status: taskStatus(item.status),
      detail: typeof item.detail === 'string' ? item.detail : undefined,
    });
  }
  return MAINTENANCE_TASKS.map((task) => byId.get(task.id) ?? task);
}

function maintenanceProgress(job: Job | null) {
  if (!job) return 0;
  const state = structuredState(job);
  const raw = state?.progress_percent;
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    return Math.max(0, Math.min(100, raw));
  }
  if (job.status === 'success') return 100;
  if (job.status === 'failed' || job.status === 'killed') return 100;
  return job.status === 'running' ? 5 : 0;
}

function cleanAllCountsFromState(state: JobState | null | undefined): Record<CleanAllCountKey, number> {
  const counts = Object.fromEntries(CLEAN_ALL_COUNT_LABELS.map(([key]) => [key, 0])) as Record<CleanAllCountKey, number>;
  const raw = state?.clean_all_counts;
  if (!isRecord(raw)) return counts;
  for (const [key] of CLEAN_ALL_COUNT_LABELS) {
    const value = raw[key];
    counts[key] = typeof value === 'number' && Number.isFinite(value) ? value : 0;
  }
  return counts;
}

function cleanAllPipelineFromState(state: JobState | null | undefined) {
  const raw = state?.clean_all_pipeline;
  if (!Array.isArray(raw)) return CLEAN_ALL_PIPELINE;
  const steps = raw.filter((step): step is string => typeof step === 'string' && step.trim().length > 0);
  return steps.length ? steps : CLEAN_ALL_PIPELINE;
}
const START_MODE_LABELS: Record<string, string> = {
  fresh: 'fresh start',
  resume: 'resume',
  'resume-cancelled': 'resume of a cancelled run',
};

/** Who started a job and how (metadata.started_by): actor, client and start mode. Never a credential. */
export function startedByText(job: Job): string {
  const raw = (job.metadata as Record<string, unknown> | undefined)?.started_by;
  if (!raw || typeof raw !== 'object') return '';
  const by = raw as Record<string, unknown>;
  const text = (key: string) => (typeof by[key] === 'string' ? (by[key] as string) : '');
  const parts = [text('actor') || 'unknown user'];
  if (text('auth')) parts.push(`via ${text('auth')}${text('credential_sha256_8') ? ` ${text('credential_sha256_8')}` : ''}`);
  if (text('client_ip')) parts.push(`from ${text('client_ip')}`);
  if (text('user_agent')) parts.push(`(${text('user_agent')})`);
  const mode = START_MODE_LABELS[text('start_mode')] || text('start_mode');
  return mode ? `${parts.join(' ')}; ${mode}` : parts.join(' ');
}

function formatDateTime(ts?: number | null) {
  if (!ts) return 'Never';
  return formatShortDateTime(ts * 1000);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function nestedRecord(record: Record<string, unknown> | null | undefined, key: string): Record<string, unknown> | null {
  if (!record) return null;
  const value = record[key];
  return isRecord(value) ? value : null;
}

function reportNumber(record: Record<string, unknown> | null | undefined, key: string) {
  const value = record?.[key];
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

function reportBoolean(record: Record<string, unknown> | null | undefined, key: string) {
  return record?.[key] === true;
}

function structuredState(job?: Job | null): JobState | null {
  return isRecord(job?.state) ? job.state as JobState : null;
}

function stateText(state: JobState | null | undefined, ...keys: string[]) {
  if (!state) return '';
  for (const key of keys) {
    const value = state[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
    if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  }
  return '';
}

function stateNumber(state: JobState | null | undefined, ...keys: string[]) {
  if (!state) return null;
  for (const key of keys) {
    const value = state[key];
    if (typeof value === 'number' && Number.isFinite(value)) return value;
  }
  return null;
}

function structuredProgressText(job: Job) {
  const state = structuredState(job);
  const scanned = stateNumber(state, 'scanned_count', 'scanned');
  const total = stateNumber(state, 'total_count', 'total');
  if (scanned !== null && total !== null && total > 0) return `${numberFmt.format(scanned)} / ${numberFmt.format(total)} scanned`;
  if (scanned !== null) return `${numberFmt.format(scanned)} scanned`;
  return '';
}

function latestReadableLine(job: Job, max = 130) {
  const state = structuredState(job);
  const task = stateText(state, 'current_task');
  const result = stateText(state, 'current_result');
  if (task || result) {
    const line = [task, result].filter(Boolean).join(' · ');
    return line.length > max ? `${line.slice(0, max - 1)}…` : line;
  }
  const line = (job.log ?? [])
    .map(cleanJobLogLine)
    .filter((entry) => entry && !isTechnicalLogNoise(entry))
    .at(-1);
  return line ? (line.length > max ? `${line.slice(0, max - 1)}…` : line) : '';
}

function jobProgressText(job: Job) {
  const structured = structuredProgressText(job);
  if (structured) return structured;
  const result = job.result ?? {};
  const numbers = (key: string) => {
    const value = result[key];
    return typeof value === 'number' && Number.isFinite(value) ? value : null;
  };
  const scanned = numbers('scanned') ?? numbers('scanned_count') ?? numbers('total_scanned');
  const total = numbers('total') ?? numbers('total_count');
  if (scanned !== null && total !== null && total > 0) return `${numberFmt.format(scanned)} / ${numberFmt.format(total)} scanned`;
  const logLine = [...(job.log ?? []).map(cleanJobLogLine)].reverse().find((line) => /\b\d+\s*\/\s*\d+\b/.test(line));
  return logLine?.match(/\b\d+\s*\/\s*\d+\b/)?.[0] ?? '';
}

// ─── useWorkflowRunner ───────────────────────────────────────────────────────

function useWorkflowRunner(onStarted: () => Promise<void>) {
  const [busyMap, setBusyMap] = useState<Record<string, boolean>>({});
  const [errorMap, setErrorMap] = useState<Record<string, string>>({});

  const run = useCallback(async (key: string, fn: () => Promise<unknown>) => {
    setBusyMap((m) => ({ ...m, [key]: true }));
    setErrorMap((m) => ({ ...m, [key]: '' }));
    try {
      await fn();
      await onStarted();
    } catch (err) {
      setErrorMap((m) => ({ ...m, [key]: formatTransportErrorMessage(err) }));
    } finally {
      setBusyMap((m) => ({ ...m, [key]: false }));
    }
  }, [onStarted]);

  const busy = useCallback((key: string) => busyMap[key] ?? false, [busyMap]);
  const engineOffline = useEngineOffline();
  const err = useCallback((key: string) => panelError(errorMap[key] ?? '', engineOffline), [errorMap, engineOffline]);
  return { run, busy, err };
}

// ─── WorkflowCard ─────────────────────────────────────────────────────────────

function WorkflowCard({
  title,
  description,
  actions,
  busy,
  error,
  onRun,
  primaryCount,
}: {
  title: string;
  description: string;
  actions: WorkflowAction[];
  busy: boolean;
  error: string;
  onRun: (action: WorkflowAction) => void;
  primaryCount?: number;
}) {
  const [sel, setSel] = useState(0);
  const [showMore, setShowMore] = useState(false);
  const visibleCount = primaryCount && !showMore ? primaryCount : actions.length;
  const visibleActions = actions.slice(0, visibleCount);
  const action = actions[sel] ?? actions[0];

  useEffect(() => {
    if (primaryCount && !showMore && sel >= primaryCount) setSel(0);
  }, [primaryCount, showMore, sel]);

  const handleRun = () => {
    if (action.dangerous && action.confirm && !window.confirm(action.confirm)) return;
    onRun(action);
  };

  return (
    <div className="flex flex-col gap-3 border-l border-graphite-700 pl-4">
      <div>
        <h3 className="text-base font-semibold text-zinc-100">{title}</h3>
        <p className="mt-1 text-sm leading-relaxed text-muted">{description}</p>
      </div>
      {/* Mode selector */}
      <div className="flex flex-wrap gap-1.5">
        {visibleActions.map((a, idx) => (
          <button
            key={a.value}
            type="button"
            aria-pressed={sel === idx}
            onClick={() => setSel(idx)}
            className={cx(
              'min-h-10 rounded-md px-3 text-sm transition-colors motion-reduce:transition-none',
              sel === idx
                ? a.dangerous
                  ? 'bg-red-800/60 text-red-100 ring-1 ring-red-700'
                  : 'bg-brass-500/15 text-brass-200 ring-1 ring-brass-400'
                : 'bg-graphite-800 text-zinc-300 hover:bg-graphite-700 hover:text-zinc-50',
            )}
          >
            {a.label}
          </button>
        ))}
        {primaryCount && actions.length > primaryCount ? (
          <button
            type="button"
            className="min-h-10 rounded-md px-3 text-sm text-muted underline hover:text-zinc-100"
            onClick={() => setShowMore((value) => !value)}
          >
            {showMore ? 'Fewer options' : 'More options'}
          </button>
        ) : null}
      </div>
      {/* Selected action description */}
      <p className="min-h-[2.75rem] text-sm leading-relaxed text-zinc-300">{action.description}</p>
      {error ? <p className="text-sm text-danger-text">{error}</p> : null}
      <div className="flex items-center gap-2">
        <Button color={action.dangerous ? 'error' : 'primary'} disabled={busy} size="small" variant="contained" onClick={handleRun}>
          {busy ? 'Starting…' : 'Run'}
        </Button>
        {action.dangerous && <span className="text-sm font-semibold text-danger-text">Destructive: asks you to confirm</span>}
      </div>
    </div>
  );
}

// ─── Selector bar ─────────────────────────────────────────────────────────────

function SelectorBar({
  options,
  selected,
  onChange,
}: {
  options: string[];
  selected: number;
  onChange: (idx: number) => void;
}) {
  return (
    <div className="mb-4 flex flex-wrap gap-1">
      {options.map((label, idx) => (
        <button
          key={label}
          type="button"
          aria-pressed={selected === idx}
          onClick={() => onChange(idx)}
          className={cx(
            'ops-filter',
            selected === idx ? 'is-on' : '',
          )}
        >
          {label}
        </button>
      ))}
    </div>
  );
}

// ─── Tab panel: MusicBrainz ───────────────────────────────────────────────────

function MusicBrainzPanel({ onStarted }: { onStarted: () => Promise<void> }) {
  const { run, busy, err } = useWorkflowRunner(onStarted);

  const actions: WorkflowAction[] = [
    { value: 'sync', label: 'Sync metadata', description: "Beets runs its own mbsync on every album and single that has a MusicBrainz ID. Tags are written only if Beets' import write setting says so; files are never moved.", dangerous: true, confirm: "Sync the whole library from MusicBrainz with Beets' mbsync? Beets updates its database and, if its import write setting says so, writes tags. Files are never moved. This cannot be rolled back; the transaction lists what changed. Cancelling stops after the current album." },
    { value: 'audit', label: 'Audit IDs only', description: 'Scan for stale or mismatched MusicBrainz IDs and report findings without making any changes.' },
    { value: 'repair', label: 'Repair IDs', description: 'Fix stale or mismatched MusicBrainz IDs in the Beets DB and write corrected tags to files.', dangerous: true, confirm: 'Repair stale/mismatched MusicBrainz IDs and rewrite tags? This modifies the Beets DB and audio file tags.' },
    { value: 'rebuild', label: 'Full rebuild', description: 'Run beet mbsync across the full library, repair all track IDs, and rewrite every tag.', dangerous: true, confirm: 'Run a full MusicBrainz rebuild across the entire library? This will rewrite tags on all albums.' },
  ];

  const apiMap: Record<string, () => Promise<unknown>> = {
    sync: startMbsyncAll,
    audit: () => startMbidStickingRepair({ dryRun: true, repairTracks: true, writeTags: false, limit: 100 }),
    repair: () => startMbidStickingRepair({ dryRun: false, repairTracks: true, writeTags: true, limit: 100 }),
    rebuild: () => startMbFullSync({ repairTracks: true, writeTags: true }),
  };

  return (
    <div className="max-w-xl">
      <WorkflowCard
        title="Repair Metadata"
        description="Sync MusicBrainz metadata first. Audits, ID repair, and full rebuild stay under More options."
        actions={actions}
        busy={busy('mb')}
        error={err('mb')}
        onRun={(a) => void run('mb', apiMap[a.value] ?? (() => Promise.resolve()))}
        primaryCount={1}
      />
    </div>
  );
}

// ─── Tab panel: Duplicates ────────────────────────────────────────────────────

function DuplicatesPanel() {
  const [view, setView] = useState(0);
  const views = ['Tracks & Albums', 'Artist Folders & MBID Variants'];

  return (
    <div>
      <div className="mb-1 text-sm text-muted">Duplicate type</div>
      <SelectorBar options={views} selected={view} onChange={setView} />
      {view === 0 && <DedupPanel />}
      {view === 1 && <ArtistFoldersPanel />}
    </div>
  );
}

// ─── Tab panel: Genres ────────────────────────────────────────────────────────

function GenresPanel({ onStarted }: { onStarted: () => Promise<void> }) {
  const { run, busy, err } = useWorkflowRunner(onStarted);

  const actions: WorkflowAction[] = [
    { value: 'missing', label: 'Tag missing genres', description: 'Run lastgenre on all albums that currently have no genre tag.' },
    { value: 'missing-ai', label: 'Tag missing + AI fallback', description: 'Run lastgenre for missing genres, then use AI for albums still without a tag.' },
    { value: 'force', label: 'Force re-tag all', description: 'Overwrite all existing genre tags across the entire library using lastgenre.', dangerous: true, confirm: 'Overwrite all existing genre tags across the library using lastgenre? This will modify tags on all albums.' },
  ];

  const apiMap: Record<string, () => Promise<unknown>> = {
    missing: () => fixGenres({ force: false, useAi: false }),
    'missing-ai': () => fixGenres({ force: false, useAi: true }),
    force: () => fixGenres({ force: true, useAi: false }),
  };

  return (
    <div className="max-w-xl">
      <WorkflowCard
        title="Tag missing genres"
        description="Fill missing genre tags. AI fallback and force re-tag all stay under More options."
        actions={actions}
        busy={busy('genres')}
        error={err('genres')}
        onRun={(a) => void run('genres', apiMap[a.value] ?? (() => Promise.resolve()))}
        primaryCount={1}
      />
    </div>
  );
}

// ─── Tab panel: Artwork ───────────────────────────────────────────────────────

function ArtworkPanel({ onStarted }: { onStarted: () => Promise<void> }) {
  const { run, busy, err } = useWorkflowRunner(onStarted);

  const actions: WorkflowAction[] = [
    { value: 'fetch-missing', label: 'Fetch missing art', description: 'Run fetchart for albums without a local cover image, with Discogs as fallback.' },
    {
      value: 'full-rebuild',
      label: 'Full rebuild',
      description: 'Quarantine existing album art, fetch fresh covers for every album, and restore the old art if no replacement is confirmed.',
      dangerous: true,
      confirm: 'Rebuild album art for the entire library? Existing cover files will be quarantined and replaced when fresh art is confirmed.',
    },
  ];

  const apiMap: Record<string, () => Promise<unknown>> = {
    'fetch-missing': fetchMissingArt,
    'full-rebuild': rebuildAlbumArt,
  };

  return (
    <div className="max-w-xl">
      <WorkflowCard
        title="Repair Artwork"
        description="Fetch missing covers or rebuild all album art with a restore safety net. Per-album upload and replace actions stay in Library."
        actions={actions}
        busy={busy('art')}
        error={err('art')}
        onRun={(a) => void run('art', apiMap[a.value] ?? fetchMissingArt)}
      />
    </div>
  );
}

function MissingFilesSyncPanel({ onStarted }: { onStarted: () => Promise<void> }) {
  const { run, busy, err } = useWorkflowRunner(onStarted);
  const actions: WorkflowAction[] = [
    {
      value: 'preview',
      label: 'Preview sync',
      description: 'Scan Beets DB rows whose audio files no longer exist. This is read-only and does not change the database.',
    },
    {
      value: 'apply',
      label: 'Apply confirmed sync',
      description: 'Remove DB rows only for files that are still missing when the backend rescans. This does not delete files.',
      dangerous: true,
      confirm: 'Remove Beets DB rows for files that are still missing on disk? Run preview first and confirm the result before applying.',
    },
  ];
  const apiMap: Record<string, () => Promise<unknown>> = {
    preview: () => syncDeleted({ dryRun: true }),
    apply: () => syncDeleted({ dryRun: false, confirmed: true }),
  };
  return (
    <div className="max-w-xl">
      <WorkflowCard
        title="Check Database Health"
        description="Preview missing files first, then apply confirmed sync only after the backend rescans."
        actions={actions}
        busy={busy('missing-files-sync')}
        error={err('missing-files-sync')}
        onRun={(a) => void run('missing-files-sync', apiMap[a.value] ?? (() => Promise.resolve()))}
      />
    </div>
  );
}

// ─── AlbumFolderCleanupPanel ──────────────────────────────────────────────────

type AlbumIssueFilter = 'active' | 'safe' | 'review' | 'blocked' | 'completed';

function asCount(value: unknown) {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

function countSummary(summary: AlbumFolderScanSummary | null, key: keyof AlbumFolderScanSummary) {
  return asCount(summary?.[key]);
}

function issueKind(issue: AlbumFolderIssue) {
  const labels = (issue.issue_types ?? []).map((value) => value.replace(/_/g, ' '));
  const text = labels.join(', ');
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : 'Album folder cleanup';
}

function issueRisk(issue: AlbumFolderIssue) {
  return issue.risk_level || issue.safety || 'Needs review';
}

function issueStatus(issue: AlbumFolderIssue) {
  return issue.status || (issue.safety === 'Completed' ? 'Completed' : 'Active');
}

function issueReason(issue: AlbumFolderIssue) {
  if (issue.risk_reason) return issue.risk_reason;
  const blocker = issue.blocking_reasons?.[0];
  if (blocker) return `${issueRisk(issue)}: ${blocker}.`;
  if (issueRisk(issue) === 'Safe') return 'Safe merge: same Release Group ID, no file conflicts.';
  return `${issueRisk(issue)}.`;
}

function opText(row: Record<string, unknown>, key: 'source' | 'target') {
  return typeof row[key] === 'string' ? row[key] as string : '';
}

function AlbumFolderIssueDialog({
  issue,
  busy,
  onClose,
  onApply,
  onSkip,
  onIgnore,
}: {
  issue: AlbumFolderIssue | null;
  busy: boolean;
  onClose: () => void;
  onApply: (issue: AlbumFolderIssue) => void;
  onSkip: (issue: AlbumFolderIssue) => void;
  onIgnore: (issue: AlbumFolderIssue) => void;
}) {
  const current = issue?.current_folders ?? [];
  const canonical = issue?.canonical_folder || issue?.proposed_canonical_folder || '';
  const audioMoves = issue?.audio_files_to_move ?? [];
  const duplicateFiles = issue?.duplicate_files_to_quarantine ?? [];
  const artworkMoves = issue?.artwork_files_to_move ?? [];
  const unknownFiles = issue?.unknown_files ?? [];
  const conflicts = issue?.conflicts ?? [];
  const layout = issue?.final_folder_layout ?? [];
  const blocked = issue ? issueRisk(issue) === 'Blocked' || issue.apply_available === false : false;

  const ListBlock = ({ title, rows, empty }: { title: string; rows: Array<Record<string, unknown>>; empty: string }) => (
    <div className="border-t border-graphite-700 pt-3">
      <div className="mb-1 text-sm font-semibold text-zinc-200">{title}</div>
      {rows.length ? (
        <div className="space-y-1">
          {rows.slice(0, 12).map((row, idx) => (
            <div key={`${title}-${idx}`} className="grid gap-1 text-sm text-muted md:grid-cols-2">
              <div className="truncate" title={opText(row, 'source')}>{opText(row, 'source') || String(row.relative_path ?? '')}</div>
              <div className="truncate text-zinc-300" title={opText(row, 'target')}>{opText(row, 'target') || String(row.reason ?? '')}</div>
            </div>
          ))}
          {rows.length > 12 ? <div className="text-sm text-muted">+ {rows.length - 12} more</div> : null}
        </div>
      ) : (
        <div className="text-sm text-muted">{empty}</div>
      )}
    </div>
  );

  return (
    <Dialog className="relative z-50" open={Boolean(issue)} onClose={onClose}>
      <DialogBackdrop className="fixed inset-0 bg-graphite-950/70" />
      <div className="fixed inset-0 flex items-center justify-center p-4">
        <DialogPanel className="max-h-[88vh] w-full max-w-4xl overflow-y-auto rounded-lg border border-graphite-700 bg-graphite-900 p-6 shadow-2xl">
          <DialogTitle className="font-display text-xl font-semibold text-zinc-100">Cleanup Preview</DialogTitle>
          {issue ? (
            <div className="mt-4 space-y-4">
              <div className="grid gap-x-6 gap-y-2 text-sm text-zinc-300 md:grid-cols-2">
                <div><span className="text-muted">Issue:</span> <span className="text-zinc-200">{issueKind(issue)}</span></div>
                <div><span className="text-muted">Risk:</span> <span className="text-zinc-200">{issueRisk(issue)}</span></div>
                <div><span className="text-muted">Artist:</span> <span className="text-zinc-200">{issue.artist || 'Unknown artist'}</span></div>
                <div><span className="text-muted">Album:</span> <span className="text-zinc-200">{issue.album || 'Unknown album'}</span></div>
                <div className="md:col-span-2"><span className="text-muted">Release Group ID:</span> <span className="font-mono text-zinc-200">{issue.release_group_id || 'Missing'}</span></div>
                <div className="md:col-span-2"><span className="text-muted">Reason:</span> <span className="text-zinc-200">{issueReason(issue)}</span></div>
              </div>
              <div className="grid gap-x-6 gap-y-4 md:grid-cols-2">
                <div className="border-t border-graphite-700 pt-3">
                  <div className="mb-1 text-sm font-semibold text-zinc-200">Current/source folder</div>
                  {current.map((path) => <div key={path} className="truncate text-sm text-muted" title={path}>{path}</div>)}
                </div>
                <div className="border-t border-graphite-700 pt-3">
                  <div className="mb-1 text-sm font-semibold text-zinc-200">Canonical target folder</div>
                  <div className="truncate text-sm text-muted" title={canonical}>{canonical || 'Missing target'}</div>
                </div>
              </div>
              <div className="grid gap-x-6 gap-y-4 md:grid-cols-2">
                <ListBlock title="Audio files to move" rows={audioMoves} empty="No audio moves planned." />
                <ListBlock title="Duplicate files to quarantine" rows={duplicateFiles} empty="No duplicate file quarantine planned." />
                <ListBlock title="Artwork files to move" rows={artworkMoves} empty="No artwork moves planned." />
                <ListBlock title="Unknown files / blockers" rows={[...unknownFiles, ...conflicts]} empty="No blockers found." />
              </div>
              <div className="border-t border-graphite-700 pt-3">
                <div className="mb-1 text-sm font-semibold text-zinc-200">Final expected folder layout</div>
                {layout.length ? (
                  <div className="grid gap-1 text-sm text-muted md:grid-cols-2">
                    {layout.slice(0, 20).map((path) => <div key={path} className="truncate">{path}</div>)}
                  </div>
                ) : (
                  <div className="text-sm text-muted">Layout will be verified after apply.</div>
                )}
              </div>
              <div className="flex flex-wrap justify-end gap-2">
                <Button size="small" variant="outlined" onClick={() => onSkip(issue)}>Skip issue</Button>
                <Button size="small" variant="outlined" onClick={() => onIgnore(issue)}>Ignore issue</Button>
                <Button disabled={busy || blocked} size="small" variant="contained" onClick={() => onApply(issue)}>
                  {busy ? 'Applying…' : 'Apply fix'}
                </Button>
                <Button size="small" variant="text" onClick={onClose}>Close</Button>
              </div>
            </div>
          ) : null}
        </DialogPanel>
      </div>
    </Dialog>
  );
}

function AlbumFolderCleanupPanel({
  onStarted,
  failedCount,
  onReviewFailed,
}: {
  onStarted: () => Promise<void>;
  failedCount: number;
  onReviewFailed: () => void;
}) {
  const [scanJobId, setScanJobId] = useState<string | null>(null);
  const [applyJobId, setApplyJobId] = useState<string | null>(null);
  const [issueApplyJobId, setIssueApplyJobId] = useState<string | null>(null);
  const [summary, setSummary] = useState<AlbumFolderScanSummary | null>(null);
  const [issues, setIssues] = useState<AlbumFolderIssue[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [showDetails, setShowDetails] = useState(false);
  const [filter, setFilter] = useState<AlbumIssueFilter>('active');
  const [selectedIssue, setSelectedIssue] = useState<AlbumFolderIssue | null>(null);
  const shownError = panelError(error, useEngineOffline());
  const [lastScanAt, setLastScanAt] = useState<number | null>(null);
  const prevScanStatus = useRef<string | null>(null);
  const prevApplyStatus = useRef<string | null>(null);
  const prevIssueApplyStatus = useRef<string | null>(null);

  const { job: scanJob } = useJobPoll(scanJobId);
  const { job: applyJob } = useJobPoll(applyJobId);
  const { job: issueApplyJob } = useJobPoll(issueApplyJobId);

  const doScan = useCallback(async () => {
    setError('');
    setBusy(true);
    setSummary(null);
    setIssues([]);
    prevScanStatus.current = null;
    try {
      const res = await scanAlbumFolders();
      setScanJobId(res.job_id);
    } catch (err) {
      setError(formatTransportErrorMessage(err));
      setBusy(false);
    }
  }, []);

  const doApply = useCallback(async () => {
    setError('');
    setBusy(true);
    prevApplyStatus.current = null;
    try {
      const selectedSafeIssues = issues.filter((issue) => issueRisk(issue) === 'Safe' && issueStatus(issue) !== 'Completed');
      const folders = selectedSafeIssues.reduce((total, issue) => total + (issue.folders_to_remove?.length ?? 0), 0);
      const filesToMove = selectedSafeIssues.reduce((total, issue) => total + asCount(issue.files_to_move), 0);
      const duplicates = selectedSafeIssues.reduce((total, issue) => total + asCount(issue.files_to_safe_delete), 0);
      const art = selectedSafeIssues.reduce((total, issue) => total + (issue.artwork_files_to_move?.length ?? 0), 0);
      const count = selectedSafeIssues.length || countSummary(summary, 'safe_fixes');
      const ok = window.confirm(
        `Auto-fix ${numberFmt.format(count)} safe issue(s)?\n\n` +
        `${numberFmt.format(folders)} folder(s) to merge/remove\n` +
        `${numberFmt.format(filesToMove)} file(s) to move\n` +
        `${numberFmt.format(duplicates)} duplicate file(s) to quarantine\n` +
        `${numberFmt.format(art)} artwork file(s) to move\n\n` +
        'Needs Review and Blocked items will not be applied.'
      );
      if (!ok) {
        setBusy(false);
        return;
      }
      const res = await applySafeAlbumFolderCleanup();
      setApplyJobId(res.job_id);
    } catch (err) {
      setError(formatTransportErrorMessage(err));
      setBusy(false);
    }
  }, [issues, summary]);

  const applyIssue = useCallback(async (issue: AlbumFolderIssue) => {
    if (!issue.id) return;
    if (issueRisk(issue) === 'Needs review') {
      const ok = window.confirm('Apply this reviewed cleanup issue? The backend will re-check conflicts before moving anything.');
      if (!ok) return;
    }
    setError('');
    setBusy(true);
    prevIssueApplyStatus.current = null;
    try {
      const res = await applyAlbumFolderCleanupIssue(issue.id);
      setIssueApplyJobId(res.job_id);
    } catch (err) {
      setError(formatTransportErrorMessage(err));
      setBusy(false);
    }
  }, []);

  useEffect(() => {
    if (!scanJob || scanJob.status === prevScanStatus.current) return;
    prevScanStatus.current = scanJob.status;
    if (scanJob.status === 'success') {
      const result = getJobResult<AlbumFolderJobResult>(scanJob);
      const nextSummary = result?.summary ?? result?.final_summary ?? null;
      if (nextSummary) setSummary(nextSummary);
      setIssues(result?.issues ?? []);
      setLastScanAt(Date.now());
      setBusy(false);
      void onStarted();
    } else if (scanJob.status === 'failed' || scanJob.status === 'killed') {
      setBusy(false);
    }
  }, [scanJob?.status, onStarted]);

  useEffect(() => {
    if (!applyJob || applyJob.status === prevApplyStatus.current) return;
    prevApplyStatus.current = applyJob.status;
    if (applyJob.status === 'success' || applyJob.status === 'failed' || applyJob.status === 'killed') {
      setBusy(false);
      if (applyJob.status === 'success') {
        const result = getJobResult<AlbumFolderJobResult>(applyJob);
        const nextSummary = result?.summary ?? result?.final_summary ?? null;
        if (nextSummary) setSummary(nextSummary);
        if (result?.issues) setIssues(result.issues);
        void doScan();
      }
    }
  }, [applyJob?.status, doScan]);

  useEffect(() => {
    if (!issueApplyJob || issueApplyJob.status === prevIssueApplyStatus.current) return;
    prevIssueApplyStatus.current = issueApplyJob.status;
    if (issueApplyJob.status === 'success' || issueApplyJob.status === 'failed' || issueApplyJob.status === 'killed') {
      setBusy(false);
      if (issueApplyJob.status === 'success') {
        const result = getJobResult<AlbumFolderJobResult>(issueApplyJob);
        const nextSummary = result?.summary ?? result?.final_summary ?? null;
        if (nextSummary) setSummary(nextSummary);
        if (result?.issues) setIssues(result.issues);
        setSelectedIssue(null);
        void doScan();
      }
    }
  }, [issueApplyJob?.status, doScan]);

  const openReport = useCallback(async () => {
    setError('');
    try {
      const res = await getAlbumFolderCleanupReport();
      const report = (res.report ?? {}) as AlbumFolderJobResult;
      const nextSummary = report.summary ?? report.final_summary ?? null;
      if (nextSummary) setSummary(nextSummary);
      setIssues(report.issues ?? []);
      setShowDetails(true);
      if (!res.exists) setError('No album-folder cleanup report has been saved yet. Run a scan first.');
    } catch (err) {
      setError(formatTransportErrorMessage(err));
    }
  }, []);

  function count(key: keyof AlbumFolderScanSummary) {
    return countSummary(summary, key);
  }
  const totalIssues = count('total_issues') || count('issues_found');
  const safeCount = count('safe_fixes');
  const reviewCount = count('needs_review') || count('review_needed');
  const blockedCount = count('blocked');
  const completedCount = count('completed') || issues.filter((issue) => issueStatus(issue) === 'Completed').length;
  const running = scanJob?.status === 'running' || applyJob?.status === 'running' || issueApplyJob?.status === 'running';
  const currentTaskLine = running
    ? (applyJob?.status === 'running'
      ? 'Applying safe album-folder fixes…'
      : issueApplyJob?.status === 'running'
        ? 'Applying selected cleanup issue…'
        : latestReadableLine(scanJob!) || 'Scanning album folders…')
    : null;
  const stats = [
    { label: 'Safe fixes', value: safeCount, tone: safeCount ? 'text-success' : 'text-muted' },
    { label: 'Needs review', value: reviewCount, tone: reviewCount ? 'text-warning' : 'text-muted' },
    { label: 'Blocked', value: blockedCount, tone: blockedCount ? 'text-danger-text' : 'text-muted' },
    { label: 'Completed', value: completedCount, tone: completedCount ? 'text-info' : 'text-muted' },
  ];
  const detailStats = [
    { label: 'Empty folders', value: count('empty_folders'), tone: 'text-zinc-100' },
    { label: 'Duplicate tracks', value: count('duplicate_tracks'), tone: 'text-zinc-100' },
    { label: 'Artwork to move', value: count('artwork_moved'), tone: 'text-zinc-100' },
    { label: 'Files to move', value: count('files_moved'), tone: 'text-zinc-100' },
    { label: 'Folders removed', value: count('folders_deleted'), tone: 'text-zinc-100' },
  ].filter((stat) => stat.value > 0);
  const visibleIssues = issues.filter((issue) => {
    const risk = issueRisk(issue);
    const status = issueStatus(issue);
    if (filter === 'active') return status !== 'Completed' && status !== 'Ignored' && status !== 'Skipped';
    if (filter === 'safe') return risk === 'Safe';
    if (filter === 'review') return risk === 'Needs review';
    if (filter === 'blocked') return risk === 'Blocked';
    return status === 'Completed';
  });
  const markLocal = useCallback((issue: AlbumFolderIssue, status: 'Skipped' | 'Ignored') => {
    setIssues((current) => current.map((row) => row.id === issue.id ? { ...row, status, risk_reason: `${status}.` } : row));
    setSelectedIssue(null);
  }, []);

  return (
    <div id="library-cleanup" className="space-y-4 border-t border-graphite-700 pt-6">
      <div>
        <h3 className="text-lg font-semibold text-zinc-100">Folder Cleanup</h3>
        <p className="mt-1 max-w-prose text-sm leading-relaxed text-muted">
          Review the latest folder cleanup report and apply safe folder fixes when a report exists.
        </p>
      </div>

      {shownError ? <Alert severity="error">{shownError}</Alert> : null}

      <div className="flex flex-wrap items-center gap-2">
        <Button size="small" variant="outlined" disabled={busy} onClick={() => void doScan()}>
          Refresh Folder Report
        </Button>
        {summary && safeCount > 0 && (
          <Button
            size="small"
            variant="outlined"
            color="success"
            disabled={busy}
            onClick={() => void doApply()}
          >
            Auto-Fix Safe Issues
          </Button>
        )}
        {issues.length > 0 ? (
          <Button size="small" variant="outlined" onClick={() => setShowDetails((v) => !v)}>
            Review Issues
          </Button>
        ) : null}
        <Button disabled={!failedCount} size="small" variant="outlined" onClick={onReviewFailed}>
          Retry Failed Jobs
        </Button>
        <Button size="small" variant="text" onClick={() => void openReport()}>
          Open saved folder report
        </Button>
        {lastScanAt && (
          <span className="text-sm text-muted">
            Scanned {new Date(lastScanAt).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
          </span>
        )}
      </div>

      {busy && <LinearProgress sx={{ borderRadius: 1 }} />}
      {currentTaskLine && <div className="truncate text-sm text-zinc-300">{currentTaskLine}</div>}

      {summary && (
        <div className="space-y-3">
          <p className={cx('text-base font-semibold', totalIssues > 0 ? 'text-warning' : 'text-success')}>
            {numberFmt.format(totalIssues)} issue{totalIssues === 1 ? '' : 's'} found
          </p>
          <FigureRow items={stats.map((stat) => ({ label: stat.label, value: numberFmt.format(stat.value), tone: stat.tone }))} />
          {detailStats.length ? (
            <details>
              <summary className="inline-flex min-h-10 cursor-pointer items-center text-sm font-semibold text-zinc-300 hover:text-zinc-100">Cleanup details</summary>
              <FigureRow className="mt-2" items={detailStats.map((stat) => ({ label: stat.label, value: numberFmt.format(stat.value), tone: stat.tone }))} />
            </details>
          ) : null}
        </div>
      )}

      {showDetails && (
        <div className="mt-2">
          <div className="flex flex-wrap items-center gap-2 border-b border-graphite-700 pb-2">
            <div className="mr-2 text-sm font-semibold text-zinc-200">Library Cleanup report</div>
            {(['active', 'safe', 'review', 'blocked', 'completed'] as AlbumIssueFilter[]).map((value) => (
              <button
                key={value}
                type="button"
                className={cx(
                  'min-h-10 rounded-md px-3 text-sm',
                  filter === value ? 'bg-brass-500/15 text-brass-200 ring-1 ring-brass-400' : 'bg-graphite-800 text-zinc-300 hover:bg-graphite-700 hover:text-zinc-50',
                )}
                aria-pressed={filter === value}
                onClick={() => setFilter(value)}
              >
                {value === 'review' ? 'Needs review' : value[0].toUpperCase() + value.slice(1)}
              </button>
            ))}
          </div>
          {visibleIssues.length ? (
            <div className="max-h-80 overflow-y-auto">
              {visibleIssues.slice(0, 80).map((issue) => {
                const canonical = issue.canonical_folder || issue.proposed_canonical_folder || '';
                const current = issue.current_folder_names?.length ? issue.current_folder_names : issue.current_folders;
                return (
                  <div key={issue.id ?? `${issue.artist}-${issue.album}-${canonical}`} className="grid grid-cols-[2.5rem_minmax(0,1fr)] gap-x-3 gap-y-2 border-b border-graphite-800 py-3 text-sm last:border-b-0 xl:grid-cols-[2.5rem_1fr_1fr_1.1fr_1.1fr_0.8fr_0.9fr]">
                    <SleeveArt size={40} sources={albumArtSources({ coverArtUrl: issue.cover_art_url })} />
                    <div className="min-w-0">
                      <div className="truncate text-xs text-muted">{issueKind(issue)}</div>
                      <div className="truncate font-semibold text-zinc-100">{issue.artist || 'Unknown artist'}</div>
                      <div className="truncate text-muted">{issue.album || 'Unknown album'}</div>
                    </div>
                    <div className="col-start-2 min-w-0 text-muted xl:col-start-auto">
                      {(current ?? []).slice(0, 3).map((folder) => <div key={folder} className="truncate">{folder}</div>)}
                    </div>
                    <div className="col-start-2 min-w-0 xl:col-start-auto">
                      {canonical ? <div className="truncate text-muted">{canonical}</div> : null}
                      <div className="truncate font-mono text-xs text-muted">{issue.release_group_id || 'No RGID'}</div>
                    </div>
                    <div className="col-start-2 min-w-0 xl:col-start-auto">
                      <div className="truncate text-zinc-200">{issue.proposed_action || 'Review issue'}</div>
                      <div className="truncate text-muted">
                        {numberFmt.format(asCount(issue.files_to_move))} move / {numberFmt.format(asCount(issue.files_to_safe_delete))} quarantine
                      </div>
                      <div className="truncate text-muted" title={issueReason(issue)}>{issueReason(issue)}</div>
                    </div>
                    <div className="col-start-2 space-y-1 xl:col-start-auto">
                      <Chip
                        color={issueRisk(issue) === 'Safe' ? 'success' : issueRisk(issue) === 'Blocked' ? 'error' : issueRisk(issue) === 'Completed' ? 'info' : 'warning'}
                        label={issueRisk(issue)}
                        size="small"
                        variant="outlined"
                      />
                      <div className="text-xs text-muted">{issueStatus(issue)}</div>
                    </div>
                    <div className="col-start-2 flex flex-wrap gap-1 xl:col-start-auto">
                      <Button size="small" variant="outlined" onClick={() => setSelectedIssue(issue)}>Preview</Button>
                      <Button
                        disabled={busy || issueRisk(issue) === 'Blocked' || issue.apply_available === false || issueStatus(issue) === 'Completed'}
                        size="small"
                        variant="contained"
                        onClick={() => void applyIssue(issue)}
                      >
                        Fix
                      </Button>
                      <Button disabled={busy || issueStatus(issue) === 'Completed'} size="small" variant="text" onClick={() => markLocal(issue, 'Skipped')}>
                        Skip
                      </Button>
                      <Button disabled={busy || issueStatus(issue) === 'Completed'} size="small" variant="text" onClick={() => markLocal(issue, 'Ignored')}>
                        Ignore
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          ) : (
            <div className="py-6 text-sm text-muted">No matching issue rows. Run a scan or open the latest cleanup report.</div>
          )}
        </div>
      )}
      <AlbumFolderIssueDialog
        busy={busy}
        issue={selectedIssue}
        onApply={(issue) => void applyIssue(issue)}
        onClose={() => setSelectedIssue(null)}
        onIgnore={(issue) => markLocal(issue, 'Ignored')}
        onSkip={(issue) => markLocal(issue, 'Skipped')}
      />
    </div>
  );
}

function AdvancedLibraryMovePanel() {
  return (
    <div className="max-w-xl border-l-2 border-amber-500/70 pl-4">
      <h3 className="text-base font-semibold text-amber-100">Move entire library to current path template</h3>
      <p className="mt-1 text-sm leading-relaxed text-amber-100/85">
        This is a library-wide beets move operation. It is intentionally not exposed as a one-click cleanup action here
        because this workflow needs a dedicated preview showing every source path, target path, conflict, and skipped item.
      </p>
      <p className="mt-2 text-sm leading-relaxed text-amber-100/85">
        Use Folder Names and Leaked DB Paths for targeted cleanup. Add a full preview/confirmation flow before enabling
        this advanced move action.
      </p>
    </div>
  );
}

function MaintenanceCard({
  title,
  description,
  children,
}: {
  title: string;
  description: string;
  children: ReactNode;
}) {
  return (
    <section className="space-y-3 border-t border-graphite-700 pt-5">
      <div>
        <h3 className="text-base font-semibold text-zinc-100">{title}</h3>
        <p className="mt-1 max-w-prose text-sm leading-relaxed text-muted">{description}</p>
      </div>
      {children}
    </section>
  );
}

function MaintenanceRunnerBar({
  jobs,
  onStarted,
  onSelectJob,
}: {
  jobs: Job[];
  onStarted: () => Promise<void>;
  onSelectJob: (job: Job, options?: JobOpenOptions) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [showTasks, setShowTasks] = useState(false);
  const [reportOpen, setReportOpen] = useState(false);
  const [reportLoading, setReportLoading] = useState(false);
  const [reportError, setReportError] = useState('');
  const [report, setReport] = useState<MaintenanceRunnerReportResponse | null>(null);
  const maintenanceJobs = useMemo(() => jobs.filter(isMaintenanceRunnerJob), [jobs]);
  const currentJob = maintenanceJobs.find((job) => job.status === 'running') ?? maintenanceJobs[0] ?? null;
  const state = structuredState(currentJob);
  const status = maintenanceStatusLabel(currentJob);
  const running = currentJob?.status === 'running';
  const progress = maintenanceProgress(currentJob);
  const tasks = maintenanceTasksFromState(state);
  const currentTask = String(state?.current_task || (running ? 'Clean All' : 'No Clean All run active'));
  const currentPhase = String(state?.current_phase || (running ? 'Scanning' : 'Idle'));
  const lastHeartbeat = stateNumber(state, 'last_heartbeat_at');
  const cleanAllCounts = cleanAllCountsFromState(state);
  const cleanAllPipeline = cleanAllPipelineFromState(state);
  const lastRun = maintenanceJobs.find((job) => job.status !== 'running');
  const completedTaskCount = tasks.filter((task) => task.status === 'complete' || task.status === 'skipped').length;
  const nextIncompleteTask = tasks.find((task) => task.status !== 'complete' && task.status !== 'skipped');
  const hasStateCheckpoint = !running && ['Failed', 'Partial', 'Completed with issues', 'Cancelled'].includes(status) && completedTaskCount > 0 && Boolean(nextIncompleteTask);
  const reportResume = report?.resume;
  const checkpointResumable = !running && (Boolean(report?.resumable || reportResume?.resumable) || hasStateCheckpoint);
  const checkpointNextLabel = String(reportResume?.next_task_label || nextIncompleteTask?.label || 'next pending phase');
  // The operator cancelled the last run: starting again must be a choice, never a silent resume.
  const cancelledCheckpoint = checkpointResumable
    && (reportResume?.previous_status === 'cancelled' || (!reportResume && status === 'Cancelled'));
  const cancelledAt = reportResume?.updated_at ?? lastRun?.finished_at;
  const artistFolderSkip = tasks.find((task) => task.id === 'artist_folder_merge' && task.status === 'skipped' && task.detail);
  // Starting Clean All needs the engine; while it is down the button is disabled
  // (the backend still refuses the start on its own).
  const engineOffline = useEngineOffline();
  const shownError = panelError(error, engineOffline);

  useEffect(() => {
    let cancelled = false;
    void apiGet<MaintenanceRunnerReportResponse>('/api/jobs/maintenance-runner/report?summary=1')
      .then((data) => {
        if (!cancelled) setReport(data);
      })
      .catch((err) => {
        if (!cancelled) {
          setReport(null);
          setError(formatTransportErrorMessage(err));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [currentJob?.job_id, currentJob?.status]);

  // Every start (fresh, resume, discard checkpoint) applies changes, so it asks first.
  const [confirmStart, setConfirmStart] = useState<{ forceFresh?: boolean; resume?: boolean } | null>(null);

  const runNow = async (options?: { forceFresh?: boolean; resume?: boolean }) => {
    setConfirmStart(null);
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const started = await startCleanAll(options);
      if (started.already_running) {
        setNotice('Clean All is already running, so no second run was started. Showing the run in progress.');
      }
      setReport(null);
      await onStarted();
    } catch (err) {
      setError(formatTransportErrorMessage(err));
      setReport(null); // re-read the checkpoint: it may have changed (409 cancelled_checkpoint)
      void apiGet<MaintenanceRunnerReportResponse>('/api/jobs/maintenance-runner/report?summary=1').then(setReport).catch(() => undefined);
    } finally {
      setBusy(false);
    }
  };

  const stop = async () => {
    if (!currentJob || !running) return;
    setBusy(true);
    setError('');
    try {
      await apiPost<ApiOkResponse>(`/api/jobs/${currentJob.job_id}/kill`);
      setNotice('Cancel requested. Clean All stops at the next safe point; work already applied stays applied.');
      await onStarted();
    } catch (err) {
      setError(formatTransportErrorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const openReport = async () => {
    setReportOpen(true);
    setReportLoading(true);
    setReportError('');
    try {
      const data = await apiGet<MaintenanceRunnerReportResponse>('/api/jobs/maintenance-runner/report');
      setReport(data);
    } catch (err) {
      setReportError(formatTransportErrorMessage(err));
    } finally {
      setReportLoading(false);
    }
  };

  const statusColor = status === 'Running'
    ? 'info'
    : status === 'Failed'
      ? 'error'
      : status === 'Partial' || status === 'Completed with issues'
        ? 'warning'
        : status === 'Complete'
          ? 'success'
          : 'default';
  const taskColor = (task: MaintenanceTaskView): 'default' | 'success' | 'warning' | 'error' | 'info' => {
    if (task.status === 'running') return 'info';
    if (task.status === 'complete') return 'success';
    if (task.status === 'failed') return 'error';
    if (task.status === 'skipped') return 'warning';
    return 'default';
  };

  return (
    <>
      <section className="space-y-5">
        <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
              <h3 className="font-display text-2xl font-semibold text-zinc-50">Clean All</h3>
              <Chip color={statusColor} label={status} size="small" variant="outlined" />
              <span className="text-sm text-muted">{currentTask}</span>
            </div>
            <p className="mt-1 max-w-prose text-sm leading-relaxed text-zinc-300">
              Scan, identify, verify, repair, replace, and organize the entire music library.
            </p>
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            {cancelledCheckpoint ? (
              <Button disabled={busy || running || engineOffline} size="small" variant="contained" onClick={() => setConfirmStart({ forceFresh: true })}>
                {busy && !running ? 'Starting…' : 'Start fresh'}
              </Button>
            ) : (
              <Button disabled={busy || running || engineOffline} size="small" variant="contained" onClick={() => setConfirmStart({})}>
                {busy && !running ? (checkpointResumable ? 'Resuming…' : 'Starting…') : checkpointResumable ? 'Resume Clean All' : 'Clean All'}
              </Button>
            )}
            {running ? (
              <Button color="error" disabled={busy || Boolean(currentJob?.cancelling)} size="small" variant="outlined" onClick={() => void stop()}>
                {currentJob?.cancelling ? CANCELLING_LABEL : 'Stop'}
              </Button>
            ) : null}
            <Button href="/import?tab=review" size="small" variant="outlined">
              Submission Queue
            </Button>
            <Button size="small" variant="outlined" onClick={() => void openReport()}>
              Cleanup Report
            </Button>
            <Button disabled={!currentJob} size="small" variant="outlined" onClick={() => currentJob && onSelectJob(currentJob)}>
              View Progress
            </Button>
          </div>
        </div>
        <div className="flex items-center gap-3">
          <LinearProgress
            className="min-w-0 flex-1"
            value={progress}
            variant="determinate"
            sx={{ borderRadius: 1, height: 6 }}
          />
          <span className="jobs-clean-pct shrink-0 text-right tabular-nums">{Math.round(progress)}%</span>
        </div>
        {/* The run as a side of a record: eight numbered tracks on one rule, the playing one in brass. */}
        <ol className="ops-pipeline" aria-label="Clean All phases">
          {cleanAllPipeline.map((step, index) => (
            <li key={step} aria-current={step === currentPhase ? 'step' : undefined} className={step === currentPhase ? 'is-current' : undefined}>
              <span className="ops-pipeline-no">{index + 1}</span>
              <span>{step}</span>
            </li>
          ))}
        </ol>
        {/* No run to read counts from: unknown, not zero. */}
        <FigureRow items={CLEAN_ALL_COUNT_LABELS.map(([key, label]) => ({ label, value: currentJob ? numberFmt.format(cleanAllCounts[key]) : '—' }))} />
        <div className="space-y-2">
          <div className="flex flex-wrap gap-x-6 gap-y-1 text-sm text-muted">
              <span>Last run: {formatDateTime(lastRun?.finished_at ?? lastRun?.started_at)}</span>
              <span>Last heartbeat: {formatDateTime(lastHeartbeat)}</span>
              <span>Next scheduled run: Manual only</span>
          </div>
            {cancelledCheckpoint ? (
              <div className="text-sm text-warning">
                The last run was cancelled{cancelledAt ? ` ${formatDateTime(cancelledAt)}` : ''}.{' '}
                <Button
                  disabled={busy || running || engineOffline}
                  size="small"
                  variant="text"
                  sx={{ p: 0, minWidth: 0, verticalAlign: 'baseline', fontSize: 'inherit', textTransform: 'none' }}
                  onClick={() => setConfirmStart({ resume: true })}
                >
                  Resume from {checkpointNextLabel}
                </Button>
              </div>
            ) : checkpointResumable ? (
              <div className="text-sm text-warning">
                Resume checkpoint ready. Next phase: {checkpointNextLabel}.{' '}
                <Button
                  disabled={busy || running || engineOffline}
                  size="small"
                  variant="text"
                  sx={{ p: 0, minWidth: 0, verticalAlign: 'baseline', fontSize: 'inherit', textTransform: 'none' }}
                  onClick={() => setConfirmStart({ forceFresh: true })}
                >
                  Discard checkpoint and start fresh instead.
                </Button>
              </div>
          ) : null}
          {artistFolderSkip ? (
            <div className="text-sm text-warning">
              {/* A "Not applied: …" reason already says it was skipped. */}
              Artist Folder Merge{artistFolderSkip.detail?.startsWith('Not applied') ? ':' : ' skipped:'} {artistFolderSkip.detail}
            </div>
          ) : null}
        </div>
        <div>
          <button
            type="button"
            className="inline-flex min-h-10 items-center text-sm text-muted underline hover:text-zinc-100"
            onClick={() => setShowTasks((v) => !v)}
          >
            {showTasks ? 'Hide technical checks' : `Show technical checks (${tasks.length})`}
          </button>
          {showTasks && (
            <div className="mt-1 flex flex-wrap gap-1.5">
              {tasks.map((task) => (
                <Chip
                  key={task.id}
                  color={taskColor(task)}
                  label={`${task.label}: ${task.status}`}
                  size="small"
                  title={task.detail || task.label}
                  variant={task.status === 'pending' ? 'outlined' : 'filled'}
                />
              ))}
            </div>
          )}
        </div>
        {notice ? <Alert role="status" severity="info" onClose={() => setNotice('')}>{notice}</Alert> : null}
        {shownError ? <Alert severity="error">{shownError}</Alert> : null}
      </section>
      <MaintenanceRunnerReportDialog
        error={reportError}
        loading={reportLoading}
        open={reportOpen}
        report={report}
        onClose={() => setReportOpen(false)}
      />
      <CleanAllConfirmDialog
        cancelledAt={cancelledCheckpoint ? cancelledAt : undefined}
        forceFresh={Boolean(confirmStart?.forceFresh)}
        nextStep={checkpointNextLabel}
        open={confirmStart !== null}
        resume={checkpointResumable && !confirmStart?.forceFresh}
        onClose={() => setConfirmStart(null)}
        onConfirm={() => void runNow(confirmStart ?? undefined)}
      />
    </>
  );
}

function CleanAllConfirmDialog({
  cancelledAt,
  forceFresh,
  nextStep,
  open,
  resume,
  onClose,
  onConfirm,
}: {
  cancelledAt?: number;
  forceFresh: boolean;
  nextStep: string;
  open: boolean;
  resume: boolean;
  onClose: () => void;
  onConfirm: () => void;
}) {
  const cancelled = cancelledAt !== undefined;
  const title = forceFresh
    ? (cancelled ? 'Start Clean All fresh?' : 'Discard checkpoint and start Clean All fresh?')
    : resume ? (cancelled ? `Resume the cancelled Clean All from ${nextStep}?` : 'Resume Clean All?') : 'Start Clean All?';
  return (
    <Dialog className="relative z-50" open={open} onClose={onClose}>
      <DialogBackdrop className="fixed inset-0 bg-graphite-950/70" />
      <div className="fixed inset-0 flex items-center justify-center p-4">
        <DialogPanel className="max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-lg border border-graphite-700 bg-graphite-900 p-6 shadow-2xl">
          <DialogTitle className="font-display text-xl font-semibold text-zinc-100">{title}</DialogTitle>
          {cancelled ? (
            <p className="mt-2 text-sm leading-6 text-warning">
              You cancelled the last run {formatDateTime(cancelledAt)}.{' '}
              {forceFresh ? 'Starting fresh runs every phase again from the beginning.' : `Resuming continues with ${nextStep} and skips the phases it already finished.`}
            </p>
          ) : null}
          <p className="mt-2 text-sm leading-6 text-zinc-300">
            Clean All applies changes to your library without a per-change preview. These phases can change it:
          </p>
          <ul className="mt-3 space-y-1.5 text-sm leading-6 text-zinc-300">
            {CLEAN_ALL_CHANGE_PHASES.map((phase) => (
              <li key={phase.label}>
                <span className="font-medium text-zinc-100">{phase.label}</span>: {phase.change}.{' '}
                <span className={phase.undo ? 'text-muted' : 'font-medium text-warning'}>
                  {phase.undo ? 'Can be undone from Transactions.' : 'Cannot be undone.'}
                </span>
              </li>
            ))}
          </ul>
          <p className="mt-3 text-sm leading-6 text-zinc-300">
            Each change is recorded as its own transaction. The other phases do not change the library.
            {forceFresh ? ' Progress from the incomplete run will not be reused.' : ''}
          </p>
          <div className="mt-5 flex justify-end gap-2">
            <Button variant="outlined" onClick={onClose}>Cancel</Button>
            <Button variant="contained" onClick={onConfirm}>
              {forceFresh ? 'Start fresh' : resume ? (cancelled ? `Resume from ${nextStep}` : 'Resume Clean All') : 'Start Clean All'}
            </Button>
          </div>
        </DialogPanel>
      </div>
    </Dialog>
  );
}

function MaintenanceRunnerReportDialog({
  open,
  loading,
  error,
  report,
  onClose,
}: {
  open: boolean;
  loading: boolean;
  error: string;
  report: MaintenanceRunnerReportResponse | null;
  onClose: () => void;
}) {
  const body = report?.report ?? {};
  const duplicates = nestedRecord(body, 'duplicates');
  const duplicateSummary = nestedRecord(duplicates, 'final_summary') ?? duplicates;
  const lastRun = nestedRecord(body, 'last_run');
  const duplicateCandidates = reportNumber(duplicateSummary, 'duplicate_candidates');
  const duplicateAlbumGroups = reportNumber(duplicateSummary, 'duplicate_album_groups');
  const releaseGroupGroups = reportNumber(duplicateSummary, 'same_release_group_id_groups');
  const fileScanStarted = reportBoolean(duplicateSummary, 'file_duplicate_scan_started');
  const deletedFiles = reportNumber(duplicateSummary, 'deleted_files');
  const updatedAt = typeof body.updated_at === 'number' ? body.updated_at : null;
  const completedAt = typeof lastRun?.completed_at === 'number' ? lastRun.completed_at : null;

  return (
    <Dialog className="relative z-50" open={open} onClose={onClose}>
      <DialogBackdrop className="fixed inset-0 bg-graphite-950/70" />
      <div className="fixed inset-0 flex items-center justify-center p-4">
        <DialogPanel className="max-h-[85vh] w-full max-w-2xl overflow-y-auto rounded-lg border border-graphite-700 bg-graphite-900 p-6 shadow-2xl">
          <DialogTitle className="font-display text-xl font-semibold text-zinc-100">Cleanup Report</DialogTitle>
          {loading ? <LinearProgress sx={{ mt: 2, borderRadius: 1 }} /> : null}
          {error ? <Alert severity="error" sx={{ mt: 2 }}>{error}</Alert> : null}
          {!loading && !error && !report?.exists ? (
            <p className="mt-3 text-sm text-zinc-300">No cleanup report has been saved yet.</p>
          ) : null}
          {!loading && !error && report?.exists ? (
            <div className="mt-4 space-y-4">
              <FigureRow
                items={[
                  { label: 'Candidates', value: duplicateCandidates.toLocaleString(), tone: 'text-info' },
                  { label: 'Album groups', value: duplicateAlbumGroups.toLocaleString() },
                  { label: 'RGID groups', value: releaseGroupGroups.toLocaleString() },
                  { label: 'Deleted files', value: deletedFiles.toLocaleString(), tone: deletedFiles ? 'text-danger-text' : 'text-success' },
                ]}
              />
              <FigureRow
                items={[
                  { label: 'Updated', value: formatDateTime(updatedAt) },
                  { label: 'Last complete run', value: formatDateTime(completedAt) },
                  { label: 'Full file scan', value: fileScanStarted ? 'Started' : 'Not started' },
                ]}
              />
              <pre className="max-h-72 overflow-auto rounded-md border border-graphite-800 bg-graphite-950/70 p-3 text-xs leading-relaxed text-zinc-300">
                {JSON.stringify(body, null, 2)}
              </pre>
            </div>
          ) : null}
          <div className="mt-5 flex justify-end">
            <Button size="small" variant="outlined" onClick={onClose}>Close</Button>
          </div>
        </DialogPanel>
      </div>
    </Dialog>
  );
}

/** Brings a ?tab= panel into view. Panels above it load after this runs and push
 * it down, so it follows layout changes until the user takes over. Give the
 * target `scroll-mt-16` to clear the sticky header. */
function useLinkedPanelScroll<T extends HTMLElement>(linked: boolean) {
  const ref = useRef<T>(null);
  const finished = useRef(false);
  useEffect(() => {
    if (!linked || finished.current) return undefined;
    const scroll = () => ref.current?.scrollIntoView?.({ block: 'start' });
    scroll();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(scroll);
    observer?.observe(document.body);
    const userEvents = ['wheel', 'touchstart', 'pointerdown', 'keydown'];
    const release = () => {
      observer?.disconnect();
      window.clearTimeout(timer);
      userEvents.forEach((name) => window.removeEventListener(name, finish));
    };
    const finish = () => {
      finished.current = true;
      release();
    };
    // ponytail: panels that finish loading after 5s are not followed; scroll anchoring covers most of those.
    const timer = window.setTimeout(finish, 5000);
    userEvents.forEach((name) => window.addEventListener(name, finish, { passive: true }));
    return release;
  }, [linked]);
  return ref;
}

function CommonActionsSection({
  jobs,
  onStarted,
  failedCount,
  onReviewFailed,
  onSelectJob,
  linked = false,
  linkedPlaylistRepair = false,
  linkedPlaylist = '',
}: {
  jobs: Job[];
  onStarted: () => Promise<void>;
  failedCount: number;
  onReviewFailed: () => void;
  onSelectJob: (job: Job, options?: JobOpenOptions) => void;
  /** A ?tab=library-db link: open Database Health and bring it into view. */
  linked?: boolean;
  /** A ?tab=playlist-repair link from Playlists: open Playlist Review Rows. */
  linkedPlaylistRepair?: boolean;
  linkedPlaylist?: string;
}) {
  const databaseHealthRef = useLinkedPanelScroll<HTMLDetailsElement>(linked);
  const playlistRepairRef = useLinkedPanelScroll<HTMLDetailsElement>(linkedPlaylistRepair);
  const [playlistRepairOpen, setPlaylistRepairOpen] = useState(linkedPlaylistRepair);
  return (
    <section className="ops-split">
      <div className="ops-split-aside">
        <h2 className="ops-section-title">Library Cleanup</h2>
        <p className="mt-2 text-sm leading-relaxed text-muted">One coordinated cleanup workflow for library scans, verification, safe repairs, cleanup reports, and submission review.</p>
      </div>

      <div className="min-w-0 space-y-8">
      <MaintenanceRunnerBar jobs={jobs} onStarted={onStarted} onSelectJob={onSelectJob} />
      <AlbumFolderCleanupPanel failedCount={failedCount} onReviewFailed={onReviewFailed} onStarted={onStarted} />

      <section className="ops-drawers" aria-label="Manual Actions">
        <details className="ops-drawer">
          <summary>
            Metadata & Artwork
          </summary>
          <div className="grid gap-6 pb-6 pt-2 xl:grid-cols-3">
            <MusicBrainzPanel onStarted={onStarted} />
            <GenresPanel onStarted={onStarted} />
            <ArtworkPanel onStarted={onStarted} />
          </div>
        </details>

        <details className="ops-drawer">
          <summary>
            Duplicate Checks
          </summary>
          <div className="pb-6 pt-2">
            <MaintenanceCard
              title="Duplicate Tracks & Albums"
              description="Scan duplicate tracks, duplicate album rows, and artist-folder MusicBrainz variants. Detailed candidates stay hidden until review."
            >
              <DuplicatesPanel />
            </MaintenanceCard>
          </div>
        </details>

        <details
          ref={playlistRepairRef}
          open={playlistRepairOpen}
          onToggle={(event) => setPlaylistRepairOpen(event.currentTarget.open)}
          className="ops-drawer scroll-mt-16"
        >
          <summary>
            Playlist Review Rows
          </summary>
          {/* Loads only when opened: the playlist reads are not needed for the rest of the page. */}
          {playlistRepairOpen ? (
            <div className="pb-6 pt-2">
              <PlaylistQualityPanel initialPlaylist={linkedPlaylist} onStarted={onStarted} />
            </div>
          ) : null}
        </details>

        <details ref={databaseHealthRef} open={linked} className="ops-drawer scroll-mt-16">
          <summary>
            Database Health
          </summary>
          <div className="grid gap-6 pb-6 pt-2 xl:grid-cols-2">
            <MissingFilesSyncPanel onStarted={onStarted} />
            <MaintenanceCard
              title="Database health summary"
              description="Preview duplicate albums, orphaned rows, empty albums, and MusicBrainz ID coverage."
            >
              <LibraryHealthPanel active autoLoad={false} />
            </MaintenanceCard>
          </div>
        </details>
      </section>
      </div>
    </section>
  );
}

function JobHistorySection({
  jobs,
  selectedJobId,
  onSelectJob,
  initialStatus = 'all',
  jobTypes = [],
}: {
  jobs: Job[];
  selectedJobId: string | null;
  onSelectJob: (job: Job, options?: JobOpenOptions) => void;
  /** From a /jobs?status=<s> link: start filtered, over the whole history (not the recent 12). */
  initialStatus?: StatusFilter;
  /** From a /jobs?type=a,b link: only jobs whose metadata.type is one of these. */
  jobTypes?: string[];
}) {
  const [expanded, setExpanded] = useState(initialStatus !== 'all' || jobTypes.length > 0);
  const typeKey = jobTypes.join(',');
  const historyJobs = useMemo(() => {
    const types = new Set(typeKey ? typeKey.split(',') : []);
    return jobs.filter((job) => job.status !== 'running' && (!types.size || types.has(String(job.metadata?.type ?? ''))));
  }, [jobs, typeKey]);
  const visibleJobs = expanded ? historyJobs : historyJobs.slice(0, 12);
  const runningCount = jobs.filter((job) => job.status === 'running').length;
  return (
    <section className="ops-split">
      <div className="ops-split-aside">
        <div>
          <h2 className="ops-section-title">Job History</h2>
          <p className="mt-2 text-sm leading-relaxed text-muted">
            Finished, failed, and cancelled jobs stay here. {runningCount ? `${numberFmt.format(runningCount)} running job${runningCount === 1 ? '' : 's'} shown in Current activity.` : 'No running jobs are repeated here.'}
          </p>
          {typeKey ? (
            <p className="mt-2 text-sm text-zinc-300">
              Showing only these job types: {jobTypes.join(', ')}.{' '}
              <Link className="text-brass-300 underline underline-offset-4 hover:text-brass-200" to="/jobs">Show all jobs</Link>
            </p>
          ) : null}
        </div>
        {historyJobs.length > 12 ? (
          <div className="mt-3">
            <Button size="small" variant="outlined" onClick={() => setExpanded((value) => !value)}>
              {expanded ? 'Show recent' : 'Show more history'}
            </Button>
          </div>
        ) : null}
      </div>
      <div className={cx(expanded ? 'max-h-[36rem]' : 'max-h-[26rem]', 'flex min-w-0 flex-col overflow-hidden')}>
        {/* Keyed by the whole linked filter: any new link (e.g. Show all jobs) resets the status buttons. */}
        <ConsoleHistory key={`${initialStatus}|${typeKey}`} initialStatus={initialStatus} jobs={visibleJobs} selectedJobId={selectedJobId} onSelectJob={onSelectJob} />
      </div>
    </section>
  );
}

function AdvancedMaintenanceSection({ linked = false }: { linked?: boolean }) {
  const [open, setOpen] = useState(false);
  const albumTracksRef = useLinkedPanelScroll<HTMLDivElement>(linked && open);
  useEffect(() => {
    if (linked) setOpen(true);
  }, [linked]);
  return (
    <details
      className="ops-drawer ops-drawer-caution"
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>
        Advanced Maintenance
      </summary>
      {open ? (
        <div className="space-y-6 pb-6 pt-2">
          <Alert severity="warning">
            Advanced repair tools for rare library/database issues. Most users should not need these.
          </Alert>
          <div className="grid gap-8">
            <MaintenanceCard
              title="Folder Name Issues"
              description="Preview and repair placeholder folders, target conflicts, and folder names that can be safely normalized."
            >
              <FolderPlaceholdersPanel />
            </MaintenanceCard>
            <MaintenanceCard
              title="Leaked DB Paths"
              description="Preview and repair Beets DB paths that still contain leaked path-template fragments."
            >
              <LeakedPathsPanel />
            </MaintenanceCard>
            <MaintenanceCard
              title="Artist Alias Repair"
              description="Merge or reject duplicate artist identities after reviewing MusicBrainz artist ID groups."
            >
              <ArtistAliasPanel active autoLoad />
            </MaintenanceCard>
            <div ref={albumTracksRef} className="scroll-mt-16">
              <MaintenanceCard
                title="Album Track Repair"
                description="Compare existing album rows to MusicBrainz tracklists and repair clear album-track mismatches."
              >
                <AlbumTracksPanel />
              </MaintenanceCard>
            </div>
            <MaintenanceCard
              title="Advanced Library Move"
              description="Keep the library-wide move operation locked until a full source/target preview can be reviewed."
            >
              <AdvancedLibraryMovePanel />
            </MaintenanceCard>
          </div>
        </div>
      ) : null}
    </details>
  );
}

// ─── ConfirmDialog ────────────────────────────────────────────────────────────

function ConfirmDialog({
  action,
  busy,
  onClose,
  onConfirm,
}: {
  action: ConfirmAction;
  busy: boolean;
  onClose: () => void;
  onConfirm: () => void;
}) {
  const title = action?.kind === 'kill' ? 'Cancel running job?' : 'Clear finished jobs?';
  const body = action?.kind === 'kill'
    ? `Cancel "${action.job.label}". This asks the backend job to stop safely.`
    : 'Remove completed, failed, cancelled, and killed jobs from the in-memory job list.';

  return (
    <Dialog className="relative z-50" open={Boolean(action)} onClose={busy ? () => undefined : onClose}>
      <DialogBackdrop className="fixed inset-0 bg-graphite-950/70" />
      <div className="fixed inset-0 flex items-center justify-center p-4">
        <DialogPanel className="w-full max-w-md rounded-lg border border-graphite-700 bg-graphite-900 p-6 shadow-2xl">
          <DialogTitle className="font-display text-xl font-semibold text-zinc-100">{title}</DialogTitle>
          <p className="mt-2 text-sm leading-6 text-zinc-300">{body}</p>
          <div className="mt-5 flex justify-end gap-2">
            <Button disabled={busy} variant="outlined" onClick={onClose}>Cancel</Button>
            <Button
              color={action?.kind === 'kill' || action?.kind === 'clear' ? 'error' : 'primary'}
              disabled={busy}
              variant="contained"
              onClick={onConfirm}
            >
              {busy ? 'Working…' : action?.kind === 'kill' ? 'Cancel job' : 'Clear'}
            </Button>
          </div>
        </DialogPanel>
      </div>
    </Dialog>
  );
}

// ─── Job details ───────────────────────────────────────────────────────

function PathReference({ path }: { path: PathHit }) {
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState(false);

  async function copyPath() {
    try {
      await navigator.clipboard?.writeText(path.full);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1200);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div className="mt-1 border-l border-graphite-700 pl-3 text-sm">
      <div className="flex items-center gap-1">
        <span className="min-w-0 flex-1 truncate font-mono text-xs text-zinc-300">{expanded ? path.full : path.short}</span>
        <button className="min-h-10 shrink-0 px-2 text-brass-300 hover:text-brass-200" type="button" onClick={() => setExpanded((value) => !value)}>
          {expanded ? 'Hide' : 'Full path'}
        </button>
        <button className="min-h-10 shrink-0 px-2 text-muted hover:text-zinc-100" type="button" onClick={() => void copyPath()}>
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
    </div>
  );
}

function copyTextWithFallback(text: string): boolean {
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', 'true');
  textarea.style.position = 'fixed';
  textarea.style.left = '-9999px';
  textarea.style.top = '0';
  document.body.appendChild(textarea);
  textarea.focus();
  textarea.select();
  try {
    return document.execCommand('copy');
  } finally {
    document.body.removeChild(textarea);
  }
}

async function writeClipboardText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall back below for non-secure origins or denied clipboard access.
  }
  return copyTextWithFallback(text);
}

function RawLogDetails({
  rawLines,
  technicalDetails,
  forceRawOpen = false,
}: {
  rawLines: string[];
  technicalDetails?: Record<string, unknown>;
  forceRawOpen?: boolean;
}) {
  const [showRaw, setShowRaw] = useState(false);
  const [showTechnical, setShowTechnical] = useState(false);
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const rawText = rawLines.length ? rawLines.join('\n') : '(no raw log output)';

  useEffect(() => { setShowRaw(forceRawOpen); }, [forceRawOpen]);

  async function copyRawLog() {
    const ok = await writeClipboardText(rawText);
    setCopied(ok);
    setCopyFailed(!ok);
    window.setTimeout(() => {
      setCopied(false);
      setCopyFailed(false);
    }, 1200);
  }

  function downloadRawLog() {
    const blob = new Blob([rawText], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'job-log.txt';
    a.click();
    URL.revokeObjectURL(url);
  }

  return (
    <div className="border-t border-graphite-800 px-4 py-2">
      <div className="flex flex-wrap gap-2">
        <Button size="small" variant="text" onClick={() => setShowRaw((value) => !value)}>
          {showRaw ? 'Hide raw log' : 'Show raw log'}
        </Button>
        <Button size="small" variant="text" onClick={() => void copyRawLog()}>
          {copied ? 'Copied raw log' : copyFailed ? 'Copy failed' : 'Copy raw log'}
        </Button>
        <Button size="small" variant="text" onClick={downloadRawLog}>
          Download raw log
        </Button>
        {technicalDetails ? (
          <Button size="small" variant="text" onClick={() => setShowTechnical((value) => !value)}>
            {showTechnical ? 'Hide technical fields' : 'Show technical fields'}
          </Button>
        ) : null}
      </div>
      {showRaw ? (
        <pre className="mt-2 max-h-56 overflow-y-auto whitespace-pre-wrap rounded border border-graphite-800 bg-graphite-950 p-3 font-mono text-xs leading-5 text-zinc-300">
          {rawText}
        </pre>
      ) : null}
      {showTechnical && technicalDetails ? (
        <pre className="mt-2 max-h-56 overflow-y-auto whitespace-pre-wrap rounded border border-graphite-800 bg-graphite-950 p-3 font-mono text-xs leading-5 text-zinc-300">
          {JSON.stringify(technicalDetails, null, 2)}
        </pre>
      ) : null}
    </div>
  );
}

function toneText(tone: JobFeedStatus) {
  if (tone === 'success') return 'text-success';
  if (tone === 'warning') return 'text-warning';
  if (tone === 'error') return 'text-danger-text';
  if (tone === 'cancelled') return 'text-muted';
  return 'text-info';
}

function toneRule(tone: JobFeedStatus) {
  if (tone === 'success') return 'border-emerald-500/60';
  if (tone === 'warning') return 'border-amber-500/70';
  if (tone === 'error') return 'border-rose-500/70';
  if (tone === 'cancelled') return 'border-graphite-600';
  return 'border-sky-500/60';
}

/** A small drawn mark beside a status word; the word always carries the meaning. */
function StatusGlyph({ status, className = '' }: { status: JobFeedStatus; className?: string }) {
  const mark = status === 'success'
    ? <path d="M4.5 8.5l2.5 2.5 4.5-5.5" />
    : status === 'error'
      ? <path d="M5 5l6 6M11 5l-6 6" />
      : status === 'warning'
        ? <path d="M8 4v5M8 11.5v.5" />
        : status === 'cancelled'
          ? <path d="M5 8h6" />
          : status === 'running'
            ? <><circle cx="8" cy="8" r="3.5" /><circle cx="8" cy="8" r="0.6" /></>
            : <path d="M8 7v4M8 5v.5" />;
  return (
    <svg aria-hidden="true" viewBox="0 0 16 16" className={cx('size-4 shrink-0', toneText(status), className)} fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
      <circle cx="8" cy="8" r="7" strokeOpacity="0.45" strokeWidth="1" />
      {mark}
    </svg>
  );
}

/** The album a job works on, when its metadata names one: it drives the sleeve and platter art. */
/**
 * The listening station's platter: a record on the turntable, its centre label the job's album
 * cover when there is one, a brass arc for progress and the tonearm down while the job plays.
 * Decorative; the title, status word and progress bar beside it carry the meaning.
 */
// Concentric grooves, outer lead-in to the label edge (the label covers the inner 19%).
const GROOVE_RADII = Array.from({ length: 20 }, (_, i) => 20 + i * 1.5);

function Platter({
  sources,
  pct,
  playing,
  size = 'lg',
}: {
  sources: string[];
  pct: number | null;
  playing: boolean;
  size?: 'lg' | 'sm';
}) {
  const r = 48;
  const circumference = 2 * Math.PI * r;
  const arc = pct !== null ? Math.max(0, Math.min(100, pct)) : 0;
  return (
    <div className={cx('ops-platter', size === 'sm' && 'ops-platter-sm')} data-playing={playing ? 'true' : 'false'} aria-hidden="true">
      <div className="ops-record">
        <svg aria-hidden="true" className="ops-grooves" viewBox="0 0 100 100">
          {GROOVE_RADII.map((radius) => <circle key={radius} cx="50" cy="50" r={radius} />)}
        </svg>
        <SleeveArt className="ops-record-label" size={size === 'sm' ? 52 : 120} sources={sources} />
        <span className="ops-spindle" />
      </div>
      <svg aria-hidden="true" className="ops-platter-ring" viewBox="0 0 100 100">
        <circle cx="50" cy="50" r={r} className="ops-ring-track" />
        {pct !== null && arc > 0 ? (
          <circle
            cx="50"
            cy="50"
            r={r}
            className="ops-ring-progress"
            strokeDasharray={`${(arc / 100) * circumference} ${circumference}`}
            transform="rotate(-90 50 50)"
          />
        ) : null}
      </svg>
      <svg aria-hidden="true" className="ops-tonearm" viewBox="0 0 100 100" data-down={playing ? 'true' : 'false'}>
        <circle cx="94" cy="8" r="4" className="ops-tonearm-pivot" />
        <path d="M94 8 L80 54 L72 60" className="ops-tonearm-arm" />
      </svg>
    </div>
  );
}

function statusChipColor(status: JobFeedStatus): 'default' | 'success' | 'warning' | 'error' | 'info' {
  if (status === 'success') return 'success';
  if (status === 'warning') return 'warning';
  if (status === 'error') return 'error';
  if (status === 'running' || status === 'info') return 'info';
  return 'default';
}

function retryablePlaylistAction(job: Job) {
  if (job.metadata?.type !== 'playlist-pipeline') return '';
  const action = String(job.metadata.action || '').replace(/_/g, '-');
  const name = String(job.metadata.name || '').trim();
  return action && name ? action : '';
}

/** Figures set on a rule: label over value, hairline dividers between them, no boxes. */
function FigureRow({ items, className = '' }: { items: Array<{ label: string; value: ReactNode; tone?: string }>; className?: string }) {
  return (
    <dl className={cx('ops-figures', className)}>
      {items.map((item) => (
        <div key={item.label}>
          <dt>{item.label}</dt>
          <dd className={item.tone}>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

function JobSummaryHeader({
  job,
  model,
  loading,
  onCancel,
  onRetry,
}: {
  job: Job;
  model: ReturnType<typeof buildJobFeed>;
  loading?: boolean;
  onCancel?: () => void;
  onRetry?: () => void;
}) {
  const { summary } = model;
  const canCancel = job.status === 'running' && Boolean(onCancel);
  const canRetry = job.status === 'failed' && Boolean(retryablePlaylistAction(job)) && Boolean(onRetry);
  const showResult = job.status !== 'running' || summary.needsAttention;

  const state = structuredState(job);
  const scanned = stateNumber(state, 'scanned_count', 'scanned');
  const total = stateNumber(state, 'total_count', 'total');
  const found = stateNumber(state, 'found_count', 'found');
  const rawPath = stateText(state, 'current_path');
  const currentFile = stateText(state, 'current_file') || (rawPath ? rawPath.split(/[/\\]/).filter(Boolean).pop() : '');
  const hasCount = scanned !== null && total !== null && total > 0;
  const pct = hasCount
    ? Math.max(0, Math.min(100, Math.round(((scanned ?? 0) / (total ?? 1)) * 100)))
    : (stateNumber(state, 'progress_percent') ?? null);

  const startTs = job.started_at ?? job.created_at;
  const endTs = job.finished_at ?? (Date.now() / 1000);
  const elapsedSec = startTs ? Math.max(0, endTs - startTs) : 0;
  const filesPerMin = scanned && scanned > 0 && elapsedSec > 2 ? Math.round((scanned / elapsedSec) * 60) : null;
  const remaining = total && scanned !== null ? Math.max(0, total - scanned) : null;
  const etaSec = filesPerMin && filesPerMin > 0 && remaining && remaining > 0 && (scanned ?? 0) >= 5 && elapsedSec >= 3
    ? Math.round(remaining / (filesPerMin / 60))
    : null;

  return (
    <div className="shrink-0 border-b border-graphite-800 px-4 py-4">
      <div className="flex flex-wrap items-start gap-3">
        <SleeveArt className="hidden sm:inline-flex" size={56} sources={jobArtSources(job)} />
        <div className="min-w-0 flex-1">
          <h3 className="truncate font-display text-lg font-semibold text-zinc-100">{summary.title}</h3>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-muted">
            <Chip color={statusChipColor(summary.status)} label={summary.statusLabel} size="small" variant="outlined" />
            <span>Current phase: <span className="text-zinc-200">{summary.currentPhase}</span></span>
          </div>
        </div>
        {canCancel ? (
          <Button color="warning" disabled={Boolean(job.cancelling)} size="small" variant="outlined" onClick={onCancel}>
            {job.cancelling ? CANCELLING_LABEL : 'Cancel job'}
          </Button>
        ) : null}
        {canRetry ? (
          <Button color="primary" size="small" variant="contained" onClick={onRetry}>Retry</Button>
        ) : null}
      </div>

      <FigureRow
        className="mt-4"
        items={[
          { label: 'Started', value: formatDateTime(job.started_at ?? job.created_at) },
          { label: 'Elapsed', value: formatDuration(job) || 'Working…' },
          {
            label: 'Progress',
            value: hasCount
              ? `${numberFmt.format(scanned!)} / ${numberFmt.format(total!)} (${pct}%)`
              : summary.progressText || (job.status === 'running' ? 'Working…' : 'No count reported'),
          },
          {
            label: 'Speed / ETA',
            value: filesPerMin !== null ? `${filesPerMin} files/min${etaSec !== null ? `, ${formatEta(etaSec)}` : ''}` : 'Not reported',
          },
        ]}
      />

      {startedByText(job) ? (
        <p className="mt-3 text-sm text-muted" data-testid="job-started-by">Started by: <span className="text-zinc-200">{startedByText(job)}</span></p>
      ) : null}

      {currentFile || (found !== null && found >= 0) ? (
        <div className="mt-3 flex flex-wrap items-center gap-x-6 gap-y-1 text-sm text-zinc-300">
          {currentFile ? (
            <div className="min-w-0 max-w-md truncate">
              <span className="mr-1.5 text-muted">Current file:</span>
              <span className="font-mono text-zinc-200">{currentFile}</span>
            </div>
          ) : null}
          {found !== null && found >= 0 ? (
            <div>
              <span className="mr-1.5 text-muted">Duplicates/candidates:</span>
              <span className="font-semibold text-warning">{found} found</span>
            </div>
          ) : null}
        </div>
      ) : null}

      {job.status === 'running' && (pct !== null && pct > 0 ? (
        <LinearProgress variant="determinate" value={pct} sx={{ borderRadius: 1, mt: 2 }} />
      ) : !summary.progressText ? (
        <LinearProgress sx={{ borderRadius: 1, mt: 2 }} />
      ) : null)}
      {loading ? <LinearProgress sx={{ borderRadius: 1, mt: 2 }} /> : null}

      {showResult && summary.resultTitle ? (
        <div className={cx('mt-4 border-l-2 pl-3 text-sm', toneRule(summary.status))}>
          <div className="font-semibold text-zinc-100">{summary.resultTitle}</div>
          {summary.friendlyReason ? <div className="mt-1 text-zinc-300">{summary.friendlyReason}</div> : null}
          {summary.inReview ? (
            <Link className="mt-1 inline-block text-brass-300 underline underline-offset-4 hover:text-brass-200" to={REVIEW_QUEUE_PATH}>Open Review queue</Link>
          ) : null}
          {summary.resultBullets.length ? (
            <ul className="mt-2 flex flex-wrap gap-x-5 gap-y-1 text-zinc-300">
              {summary.resultBullets.map((bullet) => (
                <li key={bullet}>{bullet}</li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function FeedTimeline({ items, groups, emptyText }: { items: JobFeedItem[]; groups: ReturnType<typeof buildJobFeed>['groups']; emptyText: string }) {
  if (!items.length) {
    return <p className="py-6 text-sm text-muted">{emptyText}</p>;
  }

  return (
    <div className="space-y-6">
      {JOB_FEED_PHASE_ORDER.map((phase) => groups.find((group) => group.phase === phase)).filter((group): group is NonNullable<typeof group> => Boolean(group)).map((group) => {
        const shownItems = group.items.slice(0, MAX_VISIBLE_ITEMS_PER_STEP);
        const hiddenCount = group.items.length - shownItems.length;
        return (
          <section key={group.phase}>
            <div className="mb-2 flex items-center gap-2">
              <StatusGlyph status={group.status} />
              <h4 className="text-sm font-semibold text-zinc-200">{group.phase}</h4>
            </div>
            <ol className="ops-track-list ml-2 border-l border-graphite-700 pl-5">
              {shownItems.map((item, index) => (
                <li key={`${index}-${item.id}`} className="py-2">
                  <div className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
                    {item.time ? <span className="text-xs tabular-nums text-muted">{formatClock(item.time)}</span> : null}
                    <span className="sr-only">{item.status}</span>
                    <div className={cx('min-w-0 flex-1 text-sm', item.status === 'error' ? 'text-danger-text' : item.status === 'warning' ? 'text-warning' : 'text-zinc-100')}>{item.title}</div>
                  </div>
                  {item.message ? <div className="mt-1 text-sm text-zinc-300">{item.message}</div> : null}
                  {item.detail ? <div className="mt-1 text-sm text-zinc-300">{item.detail}</div> : null}
                  {item.paths.map((path) => <PathReference key={`${item.id}-${path.full}`} path={path} />)}
                  {item.technical && Object.keys(item.technical).length ? (
                    <details className="mt-2 text-xs text-muted">
                      <summary className="inline-flex min-h-10 cursor-pointer items-center text-zinc-300">Technical details</summary>
                      <pre className="mt-1 overflow-x-auto whitespace-pre-wrap border-l border-graphite-700 pl-3 font-mono">{JSON.stringify(item.technical, null, 2)}</pre>
                    </details>
                  ) : null}
                </li>
              ))}
              {hiddenCount > 0 ? (
                <li className="py-2 text-sm text-muted">
                  {numberFmt.format(hiddenCount)} more update{hiddenCount === 1 ? '' : 's'} hidden. Show raw log for the full output.
                </li>
              ) : null}
            </ol>
          </section>
        );
      })}
    </div>
  );
}

function HumanJobFeedPanel({
  job,
  rawLines,
  loading,
  forceRawOpen = false,
  onCancel,
  onRetry,
}: {
  job: Job;
  rawLines: string[];
  loading?: boolean;
  forceRawOpen?: boolean;
  onCancel?: () => void;
  onRetry?: () => void;
}) {
  const model = useMemo(() => buildJobFeed(job, rawLines), [job, rawLines]);
  const emptyText = job.status === 'running'
    ? (rawLines.length <= 1 ? 'Waiting for the next update…' : 'Still working. No new update yet.')
    : 'No readable feed activity was recorded for this job.';

  return (
    <div className="flex h-full flex-col overflow-hidden">
      <JobSummaryHeader job={job} loading={loading} model={model} onCancel={onCancel} onRetry={onRetry} />
      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4">
        <FeedTimeline emptyText={emptyText} groups={model.groups} items={model.items} />
      </div>
      <RawLogDetails forceRawOpen={forceRawOpen} rawLines={rawLines} technicalDetails={model.technicalDetails} />
    </div>
  );
}

function SelectedJobView({
  job,
  log,
  loading,
  forceRawOpen = false,
  onAction,
  onRetry,
}: {
  job: Job | null;
  log: string[];
  loading: boolean;
  forceRawOpen?: boolean;
  onAction: (a: ConfirmAction) => void;
  onRetry: (job: Job) => void;
}) {
  if (!job) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted">
        Select a job to view details.
      </div>
    );
  }

  return (
    <HumanJobFeedPanel
      job={job}
      loading={loading}
      forceRawOpen={forceRawOpen}
      rawLines={log}
      onCancel={() => onAction({ kind: 'kill', job })}
      onRetry={() => onRetry(job)}
    />
  );
}

function JobDetailsDialog({
  open,
  job,
  log,
  loading,
  forceRawOpen,
  onClose,
  onAction,
  onRetry,
}: {
  open: boolean;
  job: Job | null;
  log: string[];
  loading: boolean;
  forceRawOpen: boolean;
  onClose: () => void;
  onAction: (a: ConfirmAction) => void;
  onRetry: (job: Job) => void;
}) {
  return (
    <Dialog className="relative z-50" open={open} onClose={onClose}>
      <DialogBackdrop className="jobs-modal-glass fixed inset-0" />
      <div className="fixed inset-0 flex items-center justify-center p-4">
        <DialogPanel className="flex h-[min(760px,88vh)] w-[min(920px,calc(100vw-2rem))] flex-col overflow-hidden rounded-lg border border-graphite-700 bg-graphite-950 shadow-2xl shadow-black/50">
          <div className="flex shrink-0 items-center gap-3 border-b border-graphite-800 px-4 py-3">
            <DialogTitle className="min-w-0 flex-1 truncate text-sm font-semibold text-zinc-100">
              {job ? buildJobFeed(job, log).summary.title : 'Job details'}
            </DialogTitle>
            <Button size="small" variant="outlined" onClick={onClose}>Close</Button>
          </div>
          <div className="min-h-0 flex-1 overflow-hidden">
            <SelectedJobView
              forceRawOpen={forceRawOpen}
              job={job}
              loading={loading}
              log={log}
              onAction={onAction}
              onRetry={onRetry}
            />
          </div>
        </DialogPanel>
      </div>
    </Dialog>
  );
}
function ConsoleHistory({
  jobs,
  selectedJobId,
  onSelectJob,
  initialStatus = 'all',
}: {
  jobs: Job[];
  selectedJobId: string | null;
  onSelectJob: (job: Job, options?: JobOpenOptions) => void;
  initialStatus?: StatusFilter;
}) {
  const [query, setQuery] = useState('');
  const [status, setStatus] = useState<StatusFilter>(initialStatus);

  const filtered = useMemo(
    () => jobs.filter((j) => jobMatches(j, status, query)),
    [jobs, query, status],
  );

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
      {/* Filter bar: a search field with a visible edge, then the status filters as text tabs on the rule */}
      <div className="flex shrink-0 flex-wrap items-end gap-x-6 gap-y-2 border-b border-graphite-700 pb-2">
        <input
          className="ops-field h-10 min-w-0 flex-1 basis-48"
          placeholder="Search jobs…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <div className="flex flex-wrap gap-x-1">
          {HISTORY_STATUS_OPTIONS.map((opt) => (
            <button
              key={opt.value}
              type="button"
              className={cx(
                'ops-filter',
                status === opt.value ? 'is-on' : '',
              )}
              aria-pressed={status === opt.value}
              onClick={() => setStatus(opt.value)}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>
      {/* Job list: one row per record played, its sleeve when the job names an album */}
      <div className="min-h-0 flex-1 overflow-y-auto">
        {filtered.map((job) => {
          const model = buildJobFeed(job, job.log ?? []);
          const summary = model.summary;
          const result = summary.resultTitle || summarizeJobResult(job, job.log ?? []);
          return (
            <div
              key={job.job_id}
              className={cx(
                'ops-ledger-row grid grid-cols-[2.5rem_minmax(0,1fr)] gap-x-3 gap-y-2 border-b border-graphite-800 py-3 pr-1 last:border-b-0 md:grid-cols-[2.5rem_minmax(0,1fr)_auto]',
                selectedJobId === job.job_id ? 'is-selected' : '',
              )}
            >
              <SleeveArt className="mt-0.5" size={40} sources={jobArtSources(job)} />
              <button className="min-w-0 text-left" type="button" onClick={() => onSelectJob(job)}>
                <div className="flex flex-wrap items-center gap-2">
                  <Chip color={statusChipColor(summary.status)} label={summary.statusLabel} size="small" variant="outlined" />
                  <span className="min-w-0 flex-1 truncate font-semibold text-zinc-100">{summary.title}</span>
                </div>
                <div className="mt-1 flex flex-wrap gap-x-4 gap-y-0.5 text-xs tabular-nums text-muted">
                  <span>Started {formatDateTime(job.started_at ?? job.created_at)}</span>
                  {job.finished_at ? <span>Finished {formatDateTime(job.finished_at)}</span> : null}
                  {formatDuration(job) ? <span>{formatDuration(job)}</span> : null}
                </div>
                {result ? <div className="mt-1 truncate text-sm text-zinc-300">{result}</div> : null}
              </button>
              <div className="col-start-2 flex items-center gap-1.5 md:col-start-auto md:justify-end">
                <Button size="small" variant="outlined" onClick={() => onSelectJob(job, { raw: false })}>Details</Button>
                <Button size="small" variant="text" onClick={() => onSelectJob(job, { raw: true })}>View raw log</Button>
              </div>
            </div>
          );
        })}
        {!filtered.length && <CleanEmptyState title="No jobs match filter" />}
      </div>
    </div>
  );
}

// ─── Job status line ─────────────────────────────────────────────────────────

function JobStatusBar({
  counts,

  autoRefresh,
  loading,
  hasDone,
  onAutoRefresh,
  onRefresh,
  onClearDone,
}: {
  /** null when the job list could not be loaded: the counts are unknown. */
  counts: { total: number; running: number; failed: number; success: number } | null;

  autoRefresh: boolean;
  loading: boolean;
  hasDone: boolean;
  onAutoRefresh: (value: boolean) => void;
  onRefresh: () => void;
  onClearDone: () => void;
}) {
  return (
    <section aria-label="Job status" className="flex flex-wrap items-center gap-x-6 gap-y-3">
      <p className="ops-catalog">
        <span className={counts?.running ? 'text-info' : undefined}>
          {counts ? numberFmt.format(counts.running) : '—'} running
        </span>
        <span className={counts?.failed ? 'text-danger-text' : undefined}>
          {counts ? numberFmt.format(counts.failed) : '—'} failed
        </span>
        <span>
          {counts ? numberFmt.format(counts.success) : '—'} completed
        </span>
      </p>

      <div className="flex flex-wrap items-center gap-2">
        <label className="flex min-h-10 cursor-pointer items-center gap-2 pr-2">
          <Switch
            aria-label="Auto-refresh"
            checked={autoRefresh}
            className={cx('relative inline-flex h-6 w-11 items-center rounded-full transition-colors motion-reduce:transition-none', autoRefresh ? 'bg-brass-500' : 'bg-graphite-700')}
            onChange={onAutoRefresh}
          >
            <span className={cx('inline-block size-4 rounded-full transition-transform motion-reduce:transition-none', autoRefresh ? 'translate-x-6 bg-brass-950' : 'translate-x-1 bg-zinc-50')} />
          </Switch>
          <span className="text-sm text-zinc-300">Auto-refresh</span>
        </label>
        <Button disabled={loading} size="small" variant="outlined" onClick={onRefresh}>Refresh</Button>
        {hasDone ? <Button color="error" size="small" variant="outlined" onClick={onClearDone}>Clear done</Button> : null}
      </div>
    </section>
  );
}

function RunningJobCard({
  job,
  jobGroups,
  compact = false,
  onSelectJob,
  onAction,
  onRetry,
}: {
  job: Job;
  jobGroups: LiveJobGroup[];
  compact?: boolean;
  onSelectJob: (job: Job, options?: JobOpenOptions) => void;
  onAction: (a: ConfirmAction) => void;
  onRetry: (job: Job) => void;
}) {
  const group = feedGroupForJob(job, jobGroups);
  const rawLines = group?.lines.length ? group.lines : job.log ?? [];
  const model = buildJobFeed(job, rawLines, group?.entries);
  const { summary } = model;
  const latestItems = model.items.slice(-8);
  const currentStep = [...model.items].reverse().find((item) => item.status === 'running') ?? model.items.at(-1);
  const canCancel = job.status === 'running';
  const canRetry = job.status === 'failed' && Boolean(retryablePlaylistAction(job));
  const state = structuredState(job);
  const scanned = stateNumber(state, 'scanned_count', 'scanned');
  const total = stateNumber(state, 'total_count', 'total');
  const hasCount = scanned !== null && total !== null && total > 0;
  const pct = hasCount
    ? Math.max(0, Math.min(100, Math.round(((scanned ?? 0) / (total ?? 1)) * 100)))
    : (stateNumber(state, 'progress_percent') ?? null);
  const progress = summary.progressText || jobProgressText(job);

  return (
    <article className={cx('ops-deck', compact && 'ops-deck-compact')}>
      <Platter playing={job.status === 'running'} pct={pct} size={compact ? 'sm' : 'lg'} sources={jobArtSources(job)} />

      <div className="min-w-0">
        <div className="flex flex-wrap items-start gap-x-4 gap-y-3">
          <div className="min-w-0 flex-1 basis-64">
            <div className={cx('ops-now-title', compact && 'text-xl')} title={summary.title}>{summary.title}</div>
            <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-muted">
              <Chip color={statusChipColor(summary.status)} label={summary.statusLabel} size="small" variant="outlined" />
              <span>Phase: <span className="text-zinc-200">{summary.currentPhase}</span></span>
              {formatDuration(job) ? <span className="tabular-nums">Elapsed {formatDuration(job)}</span> : null}
              {progress ? <span className="tabular-nums text-zinc-200">{progress}</span> : null}
            </div>
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            {canCancel ? (
              <Button color="warning" disabled={Boolean(job.cancelling)} size="small" variant="outlined" onClick={() => onAction({ kind: 'kill', job })}>
                {job.cancelling ? CANCELLING_LABEL : 'Cancel'}
              </Button>
            ) : null}
            {canRetry ? (
              <Button size="small" variant="contained" onClick={() => onRetry(job)}>Retry</Button>
            ) : null}
            <Button size="small" variant="outlined" onClick={() => onSelectJob(job, { raw: false })}>Details</Button>
          </div>
        </div>
        {job.status === 'running' && (pct !== null && pct > 0 ? (
          <LinearProgress variant="determinate" value={pct} sx={{ mt: 2, borderRadius: 1 }} />
        ) : !progress ? (
          <LinearProgress sx={{ mt: 2, borderRadius: 1 }} />
        ) : null)}

        {currentStep ? (
          <div className="mt-5 flex items-start gap-3">
            <StatusGlyph className="mt-1" status={currentStep.status} />
            <div className="min-w-0">
              <div className="text-sm text-muted">Now</div>
              <div className="text-base font-semibold text-zinc-50">{currentStep.title}</div>
              {currentStep.detail ? <div className="mt-1 text-sm text-zinc-300">{currentStep.detail}</div> : null}
            </div>
          </div>
        ) : null}
        {latestItems.length ? (
            <ol className="ops-track-list mt-4" aria-label="Latest updates">
              {latestItems.map((item, index) => (
                <li key={`${index}-${item.id}`} className="grid grid-cols-[5.5rem_1rem_minmax(0,1fr)] items-start gap-3 py-2 text-sm">
                  <div className="tabular-nums text-muted">{formatClock(item.time)}</div>
                  <StatusGlyph className="mt-0.5" status={item.status} />
                  <div className="min-w-0">
                    <div className="truncate text-zinc-100" title={item.title}>{item.title}</div>
                    {item.message ? <div className="mt-0.5 truncate text-muted" title={item.message}>{item.message}</div> : null}
                    {item.detail ? <div className="mt-0.5 truncate text-muted" title={item.detail}>{item.detail}</div> : null}
                  </div>
                </li>
              ))}
            </ol>
          ) : (
            <p className="mt-4 text-sm text-muted">
              {job.status === 'running' ? 'Waiting for the next update…' : 'No readable feed activity was recorded.'}
            </p>
          )}
      </div>
    </article>
  );
}

function CurrentJobFeedSection({
  jobs,
  jobGroups,
  latestJob,
  loading,
  error,
  onSelectJob,
  onAction,
  onRetry,
}: {
  jobs: Job[];
  jobGroups: LiveJobGroup[];
  latestJob: Job | null;
  loading: boolean;
  error?: string;
  onSelectJob: (job: Job, options?: JobOpenOptions) => void;
  onAction: (a: ConfirmAction) => void;
  onRetry: (job: Job) => void;
}) {
  const runningJobs = jobs.filter((job) => job.status === 'running');

  if (!runningJobs.length) {
    const fallbackGroup = jobGroups[0];
    const visibleJob: Job | null = fallbackGroup ? {
      job_id: fallbackGroup.job_id,
      label: fallbackGroup.label,
      status: fallbackGroup.status,
      created_at: fallbackGroup.created_at ?? Date.now() / 1000,
      started_at: fallbackGroup.started_at,
      finished_at: fallbackGroup.finished_at,
      log_lines: fallbackGroup.lines.length,
    } : null;

    if (!visibleJob) {
      const latestSummary = latestJob ? buildJobFeed(latestJob, latestJob.log ?? []).summary : null;
      return (
        <section className="ops-station" aria-busy={loading && !error ? true : undefined}>
          <div className="ops-station-head">
            <h2 className="ops-section-title">Current activity</h2>
            {loading && !error ? <RecordRing spinning className="size-5" /> : null}
            {error ? (
              <Chip color="error" label="Error" size="small" variant="outlined" />
            ) : loading ? (
              <Chip color="info" label="Loading" size="small" variant="outlined" />
            ) : (
              <Chip label="Idle" size="small" variant="outlined" />
            )}
          </div>
          <div className="ops-deck">
            <Platter playing={false} pct={null} sources={[]} />
            <div className="min-w-0 self-center">
              <p className={cx('ops-now-title', error ? 'text-danger-text' : loading ? 'text-zinc-300' : '')}>
                {error ? error : loading ? 'Loading job activity…' : 'No job is running.'}
              </p>
              {latestJob && latestSummary ? (
                <div className="mt-5 flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-[var(--ops-wood-rule)] pt-4 text-sm text-muted">
                  <SleeveArt size={40} sources={jobArtSources(latestJob)} />
                  <span>Last finished:</span>
                  <span className="min-w-0 flex-1 truncate text-zinc-100" title={latestSummary.title}>{latestSummary.title}</span>
                  <Chip color={statusChipColor(latestSummary.status)} label={latestSummary.statusLabel} size="small" variant="outlined" />
                  <Button size="small" variant="text" onClick={() => onSelectJob(latestJob, { raw: false })}>Details</Button>
                </div>
              ) : null}
            </div>
          </div>
        </section>
      );
    }

    return (
      <section className="ops-station">
        <div className="ops-station-head">
          <h2 className="ops-section-title">Current activity</h2>
        </div>
        <RunningJobCard job={visibleJob} jobGroups={jobGroups} onAction={onAction} onRetry={onRetry} onSelectJob={onSelectJob} />
      </section>
    );
  }

  return (
    <section className="ops-station">
      <div className="ops-station-head">
        <h2 className="ops-section-title">Current activity</h2>
        <Chip color="info" label={`${runningJobs.length} running`} size="small" variant="outlined" />
      </div>
      <div className="ops-deck-stack">
        {runningJobs.map((job, index) => (
          <RunningJobCard key={job.job_id} compact={index > 0} job={job} jobGroups={jobGroups} onAction={onAction} onRetry={onRetry} onSelectJob={onSelectJob} />
        ))}
      </div>
    </section>
  );
}

// ─── Main Jobs page ───────────────────────────────────────────────────────────

export default function Jobs() {
  // Job data
  const [jobs, setJobs] = useState<Job[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [listFailed, setListFailed] = useState(false);
  const [notice, setNotice] = useState('');
  const engineOffline = useEngineOffline();
  const shownError = panelError(error, engineOffline);

  // Feed
  const [feed, setFeed] = useState<JobLogFeedResponse['entries']>([]);
  const [feedLoading, setFeedLoading] = useState(false);

  // Status bar
  const [autoRefresh, setAutoRefresh] = useState(true);

  // Job details
  const [selectedJobDialogOpen, setSelectedJobDialogOpen] = useState(false);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [selectedJobMeta, setSelectedJobMeta] = useState<Job | null>(null);
  const [selectedJobLog, setSelectedJobLog] = useState<string[]>([]);
  const [selectedJobLoading, setSelectedJobLoading] = useState(false);
  const [selectedJobRawOpen, setSelectedJobRawOpen] = useState(false);

  // Confirm dialog
  const [confirmAction, setConfirmAction] = useState<ConfirmAction>(null);
  const [actionBusy, setActionBusy] = useState(false);

  const { refresh: refreshBadge } = useGlobalJobs();

  // ── Data loading ───────────────────────────────────────────────────────────

  const load = useCallback(async () => {
    setError('');
    try {
      const r = await apiGet<JobListResponse>('/api/jobs');
      setJobs(r.jobs ?? []);
      setListFailed(false);
      refreshBadge();
    } catch (e) {
      setListFailed(true);
      setError(formatTransportErrorMessage(e));
    } finally {
      setLoading(false);
    }
  }, [refreshBadge]);

  const loadFeed = useCallback(async () => {
    setFeedLoading(true);
    try {
      const r = await apiGet<JobLogFeedResponse>('/api/jobs/feed?limit=300&level=all');
      setFeed(r.entries ?? []);
    } catch { /* ignore feed errors silently */ }
    finally { setFeedLoading(false); }
  }, []);

  const refreshAll = useCallback(async () => {
    await Promise.all([load(), loadFeed()]);
  }, [load, loadFeed]);

  useEffect(() => { void load(); void loadFeed(); }, [load, loadFeed]);
  useReloadOnEngineReturn(refreshAll);

  const counts = useMemo(() => {
    const n = { total: jobs.length, running: 0, failed: 0, success: 0 };
    for (const j of jobs) {
      if (j.status === 'running') n.running++;
      if (j.status === 'failed' || j.status === 'killed') n.failed++;
      if (j.status === 'success') n.success++;
    }
    return n;
  }, [jobs]);
  const runningJobs = useMemo(() => jobs.filter((job) => job.status === 'running'), [jobs]);
  const failedJobs = useMemo(() => jobs.filter((job) => job.status === 'failed' || job.status === 'killed'), [jobs]);

  useInterval(load, autoRefresh ? (counts.running > 0 ? 2000 : 10000) : null);
  useInterval(loadFeed, autoRefresh ? (counts.running > 0 ? 2000 : 10000) : null);

  // ── Job selection ──────────────────────────────────────────────────────────

  const handleSelectJob = useCallback(async (job: Job, options?: JobOpenOptions) => {
    setSelectedJobId(job.job_id);
    setSelectedJobRawOpen(Boolean(options?.raw));
    setSelectedJobMeta(job);
    setSelectedJobLog([]);
    setSelectedJobDialogOpen(true);
    setSelectedJobLoading(true);
    try {
      const detail = await apiGet<Job>(`/api/jobs/${job.job_id}`);
      setSelectedJobMeta(detail);
      setSelectedJobLog(detail.log ?? []);
    } catch {
      setSelectedJobLog(['Job log is no longer available.']);
    } finally {
      setSelectedJobLoading(false);
    }
  }, []);

  const handleReviewFailed = useCallback(() => {
    const firstFailed = failedJobs[0];
    if (firstFailed) {
      void handleSelectJob(firstFailed);
      return;
    }
  }, [failedJobs, handleSelectJob]);

  const handleRetryJob = useCallback(async (job: Job) => {
    const action = retryablePlaylistAction(job);
    const name = String(job.metadata?.name || '').trim();
    if (!action || !name) return;
    setError('');
    setNotice('');
    try {
      await apiPost<ApiOkResponse>(`/api/playlists/${encodeURIComponent(name)}/pipeline/${action}`, {});
      setNotice(`Retry started for ${friendlyJobTitle(job)}.`);
      await refreshAll();
      setSelectedJobDialogOpen(false);
    } catch (e) {
      setError(formatTransportErrorMessage(e));
    }
  }, [refreshAll]);

  const refreshSelectedJob = useCallback(async () => {
    if (!selectedJobId) return;
    try {
      const detail = await apiGet<Job>(`/api/jobs/${selectedJobId}`);
      setSelectedJobMeta(detail);
      setSelectedJobLog(detail.log ?? []);
    } catch {
      // Keep the previous selected-job context visible.
    }
  }, [selectedJobId]);

  useInterval(refreshSelectedJob, autoRefresh && selectedJobDialogOpen && selectedJobId ? (selectedJobMeta?.status === 'running' ? 2000 : 10000) : null);

  // Deep link from other pages: /jobs?job=<id> (older links use ?q=<id>)
  // opens that job once the list has loaded.
  const [searchParams] = useSearchParams();
  const linkedPanel = searchParams.get('tab');
  const linkedJobId = searchParams.get('job') || searchParams.get('q') || '';
  const linkedJobHandled = useRef('');
  useEffect(() => {
    if (!linkedJobId || loading || error || linkedJobHandled.current === linkedJobId) return;
    linkedJobHandled.current = linkedJobId;
    const job = jobs.find((j) => j.job_id === linkedJobId);
    if (job) {
      void handleSelectJob(job);
      return;
    }
    // Not in the in-memory list: the server still loads finished jobs from disk.
    apiGet<Job>(`/api/jobs/${encodeURIComponent(linkedJobId)}`)
      .then((detail) => handleSelectJob({ ...detail, job_id: detail.job_id || linkedJobId }))
      .catch(() => setNotice(`Job ${linkedJobId} could not be found. It may have been cleared; check the list below.`));
  }, [linkedJobId, loading, error, jobs, handleSelectJob]);

  useEffect(() => {
    if (!selectedJobId) return;
    const summaryJob = jobs.find((job) => job.job_id === selectedJobId);
    if (summaryJob) setSelectedJobMeta((current) => ({ ...(current ?? summaryJob), ...summaryJob }));
  }, [jobs, selectedJobId]);

  // ── Confirm actions ────────────────────────────────────────────────────────

  const runConfirmedAction = async () => {
    if (!confirmAction) return;
    setActionBusy(true);
    setError(''); setNotice('');
    try {
      if (confirmAction.kind === 'clear') {
        await apiDelete<ApiOkResponse>('/api/jobs');
        setNotice('Finished jobs cleared.');
      } else if (confirmAction.kind === 'kill') {
        await apiPost<ApiOkResponse>(`/api/jobs/${confirmAction.job.job_id}/kill`);
        setNotice(`Cancel requested for ${confirmAction.job.label}.`);
      }
      setConfirmAction(null);
      await load();
      await loadFeed();
    } catch (e) {
      setError(formatTransportErrorMessage(e));
    } finally {
      setActionBusy(false);
    }
  };

  const hasDone = jobs.some((j) => j.status !== 'running');
  const lastJob = jobs[0] ?? null;
  const liveJobGroups = useMemo(() => groupFeedEntries(feed), [feed]);
  return (
    <>
      <div className="ops-page jobs-bolder space-y-10 pb-10">
        <header className="ops-masthead">
        <h1 className="ops-title">Jobs &amp; Cleanup</h1>
        <JobStatusBar
          autoRefresh={autoRefresh}
          counts={listFailed ? null : counts}
          hasDone={hasDone}
          loading={loading}
          onAutoRefresh={setAutoRefresh}
          onClearDone={() => setConfirmAction({ kind: 'clear' })}
          onRefresh={() => void refreshAll()}
        />
        </header>

        {/* Alerts */}
        {notice || shownError || loading ? (
          <div className="space-y-2">
            {notice ? <Alert severity="info" onClose={() => setNotice('')}>{notice}</Alert> : null}
            {shownError ? <Alert severity="error">{shownError}</Alert> : null}
            {loading ? <LinearProgress sx={{ borderRadius: 1 }} /> : null}
          </div>
        ) : null}

        <CurrentJobFeedSection
          jobGroups={liveJobGroups}
          jobs={runningJobs}
          latestJob={lastJob}
          loading={loading || feedLoading}
          error={listFailed ? 'Unknown: the job list could not be loaded.' : ''}
          onAction={setConfirmAction}
          onRetry={(job) => void handleRetryJob(job)}
          onSelectJob={(job, options) => void handleSelectJob(job, options)}
        />

        <CommonActionsSection jobs={jobs} failedCount={failedJobs.length} onReviewFailed={handleReviewFailed} onSelectJob={(job, options) => void handleSelectJob(job, options)} onStarted={refreshAll} linked={linkedPanel === 'library-db'} linkedPlaylistRepair={linkedPanel === 'playlist-repair'} linkedPlaylist={searchParams.get('playlist') ?? ''} />

        <AdvancedMaintenanceSection linked={linkedPanel === 'album-tracks'} />

        <RecoveryStatusPanel />

        {listFailed && !jobs.length ? null : (
          <JobHistorySection
            initialStatus={HISTORY_STATUS_OPTIONS.some((option) => option.value === searchParams.get('status')) ? (searchParams.get('status') as StatusFilter) : 'all'}
            jobTypes={(searchParams.get('type') || '').split(',').map((t) => t.trim()).filter(Boolean)}
            jobs={jobs}
            selectedJobId={selectedJobId}
            onSelectJob={(job, options) => void handleSelectJob(job, options)}
          />
        )}
      </div>

      <JobDetailsDialog
        forceRawOpen={selectedJobRawOpen}
        job={selectedJobMeta}
        loading={selectedJobLoading}
        log={selectedJobLog}
        open={selectedJobDialogOpen}
        onAction={setConfirmAction}
        onClose={() => setSelectedJobDialogOpen(false)}
        onRetry={(job) => void handleRetryJob(job)}
      />

      <ConfirmDialog
        action={confirmAction}
        busy={actionBusy}
        onClose={() => setConfirmAction(null)}
        onConfirm={() => void runConfirmedAction()}
      />
    </>
  );
}






