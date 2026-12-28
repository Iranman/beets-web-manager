// Workbench > Playlists: the saved playlists, the list the tab opens on. Each one stands in the
// walnut crate as a mixtape J-card with its state, next step and the 15 figures behind them.
import Button from '@mui/material/Button';
import TextField from '@mui/material/TextField';
import { useMemo, useState } from 'react';
import type { PlaylistEntry } from '../../api/types';
import { CleanEmptyState } from '../../components/CleanPanel';
import { RecordRing } from '../../components/RecordRing';
import { formatShortTime } from '../../lib/dates';
import { ActionMenu, MixtapeSleeve, normalizedPlaylistStatus, statusLabel, type MenuAction } from './playlistShared';

function playlistCoverageNote(playlist: PlaylistEntry): string {
  if (playlist.m3u_tracks === undefined || playlist.m3u_tracks === playlist.tracks) return '';
  const source = playlist.desired_source === 'checkpoint' ? 'checkpoint' : 'desired';
  return `M3U ${playlist.m3u_tracks.toLocaleString()} · ${source} ${playlist.tracks.toLocaleString()}`;
}

function playlistCheckpointNote(playlist: PlaylistEntry): string {
  const checkpointStatus = normalizedPlaylistStatus(playlist.checkpoint_status);
  const checkpointPhase = normalizedPlaylistStatus(playlist.checkpoint_phase);
  const pipelineStatus = normalizedPlaylistStatus(playlist.last_pipeline?.status);
  const interrupted = Boolean(playlist.checkpoint_interrupted)
    || ['interrupted', 'paused', 'stopped'].includes(checkpointStatus)
    || ['interrupted', 'paused', 'stopped'].includes(checkpointPhase)
    || ['interrupted', 'paused', 'stopped'].includes(pipelineStatus);
  if (!interrupted) return '';
  const missing = playlist.checkpoint_missing ?? playlist.missing ?? 0;
  return `Interrupted checkpoint${missing ? ` · ${missing.toLocaleString()} missing` : ''}`;
}

type SavedBadgeTone = 'ok' | 'warn' | 'danger' | 'idle' | 'info';

export type SavedPlaylistSummary = {
  totalTracks: number;
  libraryMatched: number;
  matchPercent: number;
  missing: number;
  downloadedTotal: number;
  waitingImport: number;
  importedFromDownloads: number;
  failed: number;
  pipelineReview: number;
  qualityReview: number;
  review: number;
  removed: number;
  excluded: number;
  plexKnown: boolean;
  plexSynced: number;
  plexMatched: number;
  plexEligible: number;
  plexPending: number;
  plexMissing: number;
  plexNeedsSync: boolean;
  plexIssue: string;
  sourceLabel: string;
  sourceStatus: string;
  updatedLabel: string;
  statusBadge: string;
  statusTone: SavedBadgeTone;
  nextStep: string;
  nextStepTone: SavedBadgeTone;
  nextStepKey: 'resume' | 'import-downloaded' | 'download-missing' | 'review' | 'sync-plex' | 'all-good';
  activeFailures: number;
  historicalFailures: number;
  interrupted: boolean;
  pipelineFailed: boolean;
  running: boolean;
  hasIssueAction: boolean;
  lastPipelineLabel: string;
  lastCheckpointLabel: string;
  lastError: string;
};

type SavedPlaylistFilter = 'all' | 'needs-action' | 'running' | 'missing' | 'waiting-import' | 'review' | 'plex' | 'clean';

type SavedPlaylistRow = {
  playlist: PlaylistEntry;
  summary: SavedPlaylistSummary;
};

type SavedPlaylistMetrics = {
  total: number;
  needsAction: number;
  running: number;
  missing: number;
  waitingImport: number;
  review: number;
  plex: number;
  clean: number;
  tracks: number;
  available: number;
};

const SAVED_PLAYLIST_FILTERS: Array<{ key: SavedPlaylistFilter; label: string }> = [
  { key: 'all', label: 'All' },
  { key: 'needs-action', label: 'Needs Action' },
  { key: 'running', label: 'Running' },
  { key: 'missing', label: 'Missing' },
  { key: 'waiting-import', label: 'Waiting Import' },
  { key: 'review', label: 'Review' },
  { key: 'plex', label: 'Plex' },
  { key: 'clean', label: 'Clean' },
];

function countValue(value: number | undefined | null): number {
  return Math.max(0, Number(value || 0));
}

function plural(value: number, singular: string, pluralLabel = `${singular}s`): string {
  return `${value.toLocaleString()} ${value === 1 ? singular : pluralLabel}`;
}

function formatSavedPlaylistSource(value?: string): string {
  if (value === 'url') return 'URL playlist';
  if (value === 'text') return 'Track list';
  if (value === 'local_m3u') return 'Local M3U';
  if (value === 'manifest') return 'Manifest only';
  return value ? statusLabel(value) : 'Local M3U';
}

function playlistFileBadge(playlist: PlaylistEntry): { label: string; tone: SavedBadgeTone } | null {
  if (playlist.has_m3u) return { label: 'Local M3U', tone: 'info' };
  if (playlist.has_manifest) return { label: 'Manifest only', tone: 'idle' };
  if (playlist.has_checkpoint) return { label: 'Checkpoint only', tone: 'warn' };
  return null;
}

function formatPlaylistTime(value?: number): string {
  if (!value) return 'not updated';
  const date = new Date(value * 1000);
  if (Number.isNaN(date.getTime())) return 'not updated';
  return `updated ${formatShortTime(value)}`;
}

function statusIn(value: string | undefined | null, statuses: string[]): boolean {
  return statuses.includes(normalizedPlaylistStatus(value));
}

export function summarizeSavedPlaylist(playlist: PlaylistEntry): SavedPlaylistSummary {
  const totalTracks = countValue(playlist.tracks);
  const libraryMatched = countValue(playlist.available);
  const missing = countValue(playlist.missing);
  const removed = countValue(playlist.removed);
  const excluded = countValue(playlist.excluded);
  const rawDownloaded = countValue(playlist.downloaded);
  const importedFromDownloads = countValue(playlist.imported);
  const waitingImport = Math.max(
    countValue(playlist.checkpoint_waiting_for_import),
    rawDownloaded - importedFromDownloads,
    0,
  );
  const downloadedTotal = Math.max(rawDownloaded, importedFromDownloads + waitingImport);
  const failed = countValue(playlist.failed);
  const pipelineReview = countValue(playlist.review_required);
  const qualityReview = countValue(playlist.quality_review) + countValue(playlist.quality_bad);
  const review = pipelineReview + qualityReview;
  const matchPercent = totalTracks ? Math.round((libraryMatched / totalTracks) * 100) : 0;
  const checkpointStatus = normalizedPlaylistStatus(playlist.checkpoint_status);
  const checkpointPhase = normalizedPlaylistStatus(playlist.checkpoint_phase);
  const pipelineStatus = normalizedPlaylistStatus(playlist.last_pipeline?.status);
  const interrupted = Boolean(playlist.checkpoint_interrupted)
    || ['interrupted', 'paused', 'stopped'].includes(checkpointStatus)
    || ['interrupted', 'paused', 'stopped'].includes(checkpointPhase)
    || ['interrupted', 'paused', 'stopped'].includes(pipelineStatus);
  const running = ['running', 'queued', 'parse', 'searching', 'download', 'downloaded', 'importing', 'syncing'].includes(checkpointStatus)
    || ['running', 'queued', 'parse', 'searching', 'download', 'downloaded', 'importing', 'syncing'].includes(checkpointPhase)
    || ['running', 'queued', 'parse', 'searching', 'download', 'downloaded', 'importing', 'syncing'].includes(pipelineStatus);
  const pipelineFailed = statusIn(checkpointStatus, ['failed', 'error'])
    || statusIn(checkpointPhase, ['failed', 'error'])
    || statusIn(pipelineStatus, ['failed', 'error']);

  const plexStatus = normalizedPlaylistStatus(playlist.last_sync_status);
  const lastPlex = playlist.last_plex ?? {};
  const lastPlexStatus = normalizedPlaylistStatus(lastPlex.status);
  const hasPlexState = playlist.plex_synced !== null && playlist.plex_synced !== undefined;
  const plexMatched = countValue(lastPlex.tracks_matched ?? playlist.plex_tracks_matched ?? playlist.plex_tracks);
  const plexEligible = countValue(lastPlex.tracks_requested ?? playlist.available ?? plexMatched);
  const plexPending = countValue(lastPlex.pending_plex_count ?? playlist.plex_pending_count ?? lastPlex.tracks_unmatched ?? playlist.plex_tracks_unmatched);
  const plexFailed = plexStatus === 'failed' || lastPlexStatus === 'failed' || normalizedPlaylistStatus(playlist.sync_status) === 'failed';
  const plexKnown = hasPlexState
    || plexMatched > 0
    || plexPending > 0
    || countValue(playlist.plex_synced_count) > 0
    || (plexStatus !== '' && plexStatus !== 'not_run')
    || (lastPlexStatus !== '' && lastPlexStatus !== 'not_run');
  const plexSynced = Math.max(
    countValue(lastPlex.verified_count),
    countValue(lastPlex.existing_playlist_count),
    countValue(playlist.plex_synced_count),
    countValue(playlist.plex_tracks),
    plexMatched,
  );
  const plexMissing = plexPending;
  const plexIssue = plexFailed
    ? (lastPlex.error || playlist.last_sync_error || 'Plex sync failed')
    : (plexPending ? `${plexPending.toLocaleString()} pending Plex match${plexPending === 1 ? '' : 'es'}` : '');
  const plexNeedsSync = !plexKnown || plexFailed || playlist.plex_synced === false || plexPending > 0;
  const actionableReview = failed + pipelineReview;
  // Failures are "active" only while tracks are still missing; once missing==0, they're historical
  const activeFailures = missing > 0 ? Math.min(actionableReview, missing) : 0;
  const historicalFailures = actionableReview - activeFailures;

  let nextStepKey: SavedPlaylistSummary['nextStepKey'] = 'all-good';
  let nextStep = 'All good';
  let nextStepTone: SavedBadgeTone = 'ok';
  if (interrupted) {
    nextStepKey = 'resume';
    nextStep = 'Resume interrupted job';
    nextStepTone = 'warn';
  } else if (waitingImport > 0) {
    nextStepKey = 'import-downloaded';
    nextStep = `Import ${plural(waitingImport, 'downloaded track')}`;
    nextStepTone = 'warn';
  } else if (missing > 0) {
    nextStepKey = 'download-missing';
    nextStep = `Download ${plural(missing, 'missing track')}`;
    nextStepTone = 'danger';
  } else if (activeFailures > 0) {
    nextStepKey = 'review';
    nextStep = `Review ${plural(activeFailures, 'unresolved track')}`;
    nextStepTone = 'danger';
  } else if (plexNeedsSync) {
    nextStepKey = 'sync-plex';
    nextStep = plexIssue ? 'Sync to Plex / Fix Plex match' : 'Sync to Plex';
    nextStepTone = 'warn';
  }

  let statusBadge = 'Synced';
  let statusTone: SavedBadgeTone = 'ok';
  if (interrupted) {
    statusBadge = 'Interrupted';
    statusTone = 'warn';
  } else if (waitingImport > 0) {
    statusBadge = 'Waiting Import';
    statusTone = 'warn';
  } else if (missing > 0) {
    statusBadge = 'Needs Downloads';
    statusTone = 'danger';
  } else if (activeFailures > 0) {
    statusBadge = 'Has Failures';
    statusTone = 'danger';
  } else if (plexFailed) {
    statusBadge = 'Plex Sync Failed';
    statusTone = 'danger';
  } else if (plexNeedsSync) {
    statusBadge = 'Needs Plex Sync';
    statusTone = 'warn';
  } else if (pipelineFailed) {
    statusBadge = 'Pipeline Failed';
    statusTone = 'danger';
  } else if (historicalFailures > 0 || review > 0) {
    statusBadge = 'Review Needed';
    statusTone = 'warn';
  }

  const statusText = interrupted
    ? 'interrupted'
    : waitingImport
      ? 'waiting import'
      : missing
        ? 'needs downloads'
        : activeFailures > 0
          ? 'has failures'
          : pipelineFailed
            ? 'pipeline failed'
            : plexNeedsSync
              ? 'needs Plex sync'
              : 'synced';
  const updatedAt = playlist.last_pipeline?.updated_at
    || playlist.checkpoint_updated_at
    || 0;
  const lastPipelineUpdated = formatPlaylistTime(playlist.last_pipeline?.updated_at).replace(/^updated /, '');
  const lastPipelineLabel = playlist.last_pipeline?.action || playlist.last_pipeline?.status
    ? `${statusLabel(playlist.last_pipeline?.action || 'pipeline')} · ${statusLabel(playlist.last_pipeline?.status || 'unknown')} · ${lastPipelineUpdated}`
    : 'No pipeline run recorded';
  const lastCheckpointLabel = playlist.checkpoint_updated_at
    ? `${statusLabel(playlist.checkpoint_status || playlist.checkpoint_phase || 'checkpoint')} · ${formatPlaylistTime(playlist.checkpoint_updated_at).replace(/^updated /, '')}`
    : 'No checkpoint';
  const lastError = playlist.last_pipeline?.error || (plexFailed ? (lastPlex.error || playlist.last_sync_error || '') : '');

  return {
    totalTracks,
    libraryMatched,
    matchPercent,
    missing,
    downloadedTotal,
    waitingImport,
    importedFromDownloads,
    failed,
    pipelineReview,
    qualityReview,
    review,
    removed,
    excluded,
    plexKnown,
    plexSynced,
    plexMatched,
    plexEligible,
    plexPending,
    plexMissing,
    plexNeedsSync,
    plexIssue,
    sourceLabel: formatSavedPlaylistSource(playlist.source),
    sourceStatus: statusText,
    updatedLabel: formatPlaylistTime(updatedAt),
    statusBadge,
    statusTone,
    nextStep,
    nextStepTone,
    nextStepKey,
    activeFailures,
    historicalFailures,
    interrupted,
    pipelineFailed,
    running,
    hasIssueAction: Boolean(failed || review || pipelineFailed || lastError || plexIssue || playlist.plex_synced === false),
    lastPipelineLabel,
    lastCheckpointLabel,
    lastError,
  };
}

function savedPlaylistMatchesFilter(summary: SavedPlaylistSummary, filter: SavedPlaylistFilter): boolean {
  if (filter === 'all') return true;
  if (filter === 'needs-action') return summary.nextStepKey !== 'all-good' || summary.pipelineFailed;
  if (filter === 'running') return summary.running;
  if (filter === 'missing') return summary.missing > 0;
  if (filter === 'waiting-import') return summary.waitingImport > 0;
  if (filter === 'review') return summary.activeFailures > 0 || summary.review > 0 || summary.pipelineFailed;
  if (filter === 'plex') return summary.plexNeedsSync;
  if (filter === 'clean') return summary.nextStepKey === 'all-good' && !summary.pipelineFailed;
  return true;
}

function savedPlaylistMatchesSearch(playlist: PlaylistEntry, summary: SavedPlaylistSummary, search: string): boolean {
  const needle = search.trim().toLowerCase();
  if (!needle) return true;
  return [
    playlist.name,
    playlist.playlist_id,
    playlist.source,
    playlist.desired_source,
    summary.sourceLabel,
    summary.statusBadge,
    summary.nextStep,
    summary.lastPipelineLabel,
    summary.lastCheckpointLabel,
  ]
    .filter(Boolean)
    .some((value) => String(value).toLowerCase().includes(needle));
}

function savedPlaylistFilterCount(metrics: SavedPlaylistMetrics, filter: SavedPlaylistFilter): number {
  if (filter === 'all') return metrics.total;
  if (filter === 'needs-action') return metrics.needsAction;
  if (filter === 'running') return metrics.running;
  if (filter === 'missing') return metrics.missing;
  if (filter === 'waiting-import') return metrics.waitingImport;
  if (filter === 'review') return metrics.review;
  if (filter === 'plex') return metrics.plex;
  if (filter === 'clean') return metrics.clean;
  return 0;
}

function SavedBadge({ label, tone = 'idle', title }: { label: string; tone?: SavedBadgeTone; title?: string }) {
  // Words carry the state; the tone only reinforces it. No pill: the badges sit in a run of text.
  return (
    <span title={title} className={`inline-flex items-center text-xs font-medium ${savedTextTone(tone)}`}>
      {label}
    </span>
  );
}

function savedTextTone(tone: SavedBadgeTone): string {
  if (tone === 'ok') return 'text-success';
  if (tone === 'warn') return 'text-warning';
  if (tone === 'danger') return 'text-danger-text';
  if (tone === 'info') return 'text-info';
  return 'text-zinc-300';
}

function SavedPlaylistRowContext({ summary }: { summary: SavedPlaylistSummary }) {
  const activity = summary.lastPipelineLabel !== 'No pipeline run recorded'
    ? summary.lastPipelineLabel
    : summary.lastCheckpointLabel !== 'No checkpoint'
      ? summary.lastCheckpointLabel
      : 'No recent activity';
  const activityTone = summary.running
    ? 'text-info'
    : summary.pipelineFailed || summary.lastError
      ? 'text-danger-text'
      : summary.interrupted
        ? 'text-warning'
        : 'text-zinc-400';

  return (
    <div className="mt-1 min-w-0 space-y-0.5 text-xs">
      <div className="flex min-w-0 flex-col gap-0.5 sm:flex-row sm:items-center sm:gap-2">
        <span className="min-w-0 truncate">
          <span className="text-muted">Next step: </span>
          <span className={`font-medium ${savedTextTone(summary.nextStepTone)}`}>{summary.nextStep}</span>
        </span>
        <span className="hidden text-muted sm:inline">/</span>
        <span className="min-w-0 truncate">
          <span className="text-muted">Last activity: </span>
          <span className={activityTone}>{activity}</span>
        </span>
      </div>
      {summary.lastError ? (
        <div className="truncate text-danger-text" title={summary.lastError}>
          Issue: {summary.lastError}
        </div>
      ) : null}
    </div>
  );
}
function SavedPlaylistDetailMetric({
  label,
  value,
  tone = 'text-zinc-100',
}: {
  label: string;
  value: number | string;
  tone?: string;
}) {
  return (
    <div className="min-w-0 border-t border-graphite-800 pt-1.5">
      <div className={`text-sm font-semibold tabular-nums ${tone}`}>{typeof value === 'number' ? value.toLocaleString() : value}</div>
      <div className="liner-label mt-1">{label}</div>
    </div>
  );
}

function SavedPlaylistExpandedDetails({ summary }: { summary: SavedPlaylistSummary }) {
  return (
    <div className="border-t border-walnut-950 px-3 py-3">
      <div className="grid gap-2 md:grid-cols-4 xl:grid-cols-6">
        <SavedPlaylistDetailMetric label="Total playlist tracks" value={summary.totalTracks} />
        <SavedPlaylistDetailMetric label="In Beets library" value={summary.libraryMatched} tone="text-success" />
        <SavedPlaylistDetailMetric label="Missing from Beets" value={summary.missing} tone={summary.missing ? 'text-danger-text' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Downloaded total" value={summary.downloadedTotal} tone={summary.downloadedTotal ? 'text-info' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Downloaded waiting import" value={summary.waitingImport} tone={summary.waitingImport ? 'text-warning' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Imported from downloads" value={summary.importedFromDownloads} tone={summary.importedFromDownloads ? 'text-success' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Active failures" value={summary.activeFailures} tone={summary.activeFailures ? 'text-danger-text' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Historical failures" value={summary.historicalFailures} tone={summary.historicalFailures ? 'text-zinc-400' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Review needed" value={summary.review} tone={summary.review ? 'text-warning' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Removed" value={summary.removed} tone={summary.removed ? 'text-warning' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Excluded" value={summary.excluded} tone={summary.excluded ? 'text-warning' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Plex matched" value={summary.plexKnown ? `${summary.plexMatched.toLocaleString()}/${summary.plexEligible.toLocaleString()}` : 'Not synced yet'} tone={summary.plexNeedsSync ? 'text-warning' : 'text-success'} />
        <SavedPlaylistDetailMetric label="Pending Plex match" value={summary.plexKnown ? summary.plexPending : '-'} tone={summary.plexPending ? 'text-warning' : 'text-zinc-300'} />
        <SavedPlaylistDetailMetric label="Last pipeline run" value={summary.lastPipelineLabel} tone="text-zinc-300" />
        <SavedPlaylistDetailMetric label="Last checkpoint" value={summary.lastCheckpointLabel} tone="text-zinc-300" />
      </div>
      {summary.lastError ? (
        <div className="mt-3 border-t border-graphite-800 pt-2">
          <div className="text-xs font-semibold text-danger-text">Last error</div>
          <div className="mt-1 whitespace-normal break-words text-xs text-zinc-100">{summary.lastError}</div>
        </div>
      ) : null}
      {summary.plexIssue && summary.plexIssue !== summary.lastError ? (
        <div className="mt-3 border-t border-graphite-800 pt-2">
          <div className="text-xs font-semibold text-warning">Plex issue</div>
          <div className="mt-1 whitespace-normal break-words text-xs text-zinc-100">{summary.plexIssue}</div>
        </div>
      ) : null}
    </div>
  );
}

export type OpenPlaylistOptions = { group?: 'failed' | 'pending_plex'; repair?: boolean };

/** Where "View Issues" and "Review" land: pending Plex matches first, then failed/review rows. */
function issueOptions(summary: SavedPlaylistSummary): OpenPlaylistOptions {
  if (summary.plexPending > 0) return { group: 'pending_plex' };
  if (summary.failed || summary.review) return { group: 'failed' };
  return {};
}

export function SavedPlaylists({
  playlists,
  loading,
  error,
  busy,
  onOpen,
  onPipelineAction,
  onDelete,
  onRefresh,
}: {
  playlists: PlaylistEntry[];
  loading: boolean;
  /** Already worded for the operator; empty when the list loaded. */
  error: string;
  /** "<name>:<action>" while a row action is starting. */
  busy: string;
  onOpen: (name: string, options?: OpenPlaylistOptions) => void;
  onPipelineAction: (name: string, action: 'sync-plex' | 'reconcile-state') => void;
  onDelete: (playlist: PlaylistEntry) => void;
  onRefresh: () => void;
}) {
  const [expandedRows, setExpandedRows] = useState<Record<string, boolean>>({});
  const [filter, setFilter] = useState<SavedPlaylistFilter>('all');
  const [search, setSearch] = useState('');

  const rows = useMemo<SavedPlaylistRow[]>(
    () => playlists.map((playlist) => ({ playlist, summary: summarizeSavedPlaylist(playlist) })),
    [playlists],
  );
  const metrics = useMemo<SavedPlaylistMetrics>(() => rows.reduce((totals, row) => ({
    total: totals.total + 1,
    needsAction: totals.needsAction + (row.summary.nextStepKey !== 'all-good' || row.summary.pipelineFailed ? 1 : 0),
    running: totals.running + (row.summary.running ? 1 : 0),
    missing: totals.missing + (row.summary.missing > 0 ? 1 : 0),
    waitingImport: totals.waitingImport + (row.summary.waitingImport > 0 ? 1 : 0),
    review: totals.review + (row.summary.activeFailures > 0 || row.summary.review > 0 || row.summary.pipelineFailed ? 1 : 0),
    plex: totals.plex + (row.summary.plexNeedsSync ? 1 : 0),
    clean: totals.clean + (row.summary.nextStepKey === 'all-good' && !row.summary.pipelineFailed ? 1 : 0),
    tracks: totals.tracks + row.summary.totalTracks,
    available: totals.available + row.summary.libraryMatched,
  }), {
    total: 0, needsAction: 0, running: 0, missing: 0, waitingImport: 0, review: 0, plex: 0, clean: 0, tracks: 0, available: 0,
  }), [rows]);
  const filteredRows = useMemo(
    () => rows.filter(({ playlist, summary }) => savedPlaylistMatchesFilter(summary, filter) && savedPlaylistMatchesSearch(playlist, summary, search)),
    [rows, filter, search],
  );
  const coveragePercent = metrics.tracks ? Math.round((metrics.available / metrics.tracks) * 100) : 0;
  const toggle = (name: string) => setExpandedRows((current) => ({ ...current, [name]: !current[name] }));

  const rowActions = (playlist: PlaylistEntry, summary: SavedPlaylistSummary): MenuAction[] => [
    { label: 'View Tracks', onClick: () => onOpen(playlist.name) },
    ...(summary.hasIssueAction ? [{ label: 'View Issues', onClick: () => onOpen(playlist.name, issueOptions(summary)) }] : []),
    ...(summary.qualityReview > 0 ? [{ label: 'Repair Review Rows', onClick: () => onOpen(playlist.name, { group: 'failed', repair: true }) }] : []),
    // One Sync to Plex per playlist: the row button carries it when it is the next step.
    ...(summary.nextStepKey !== 'sync-plex' && (summary.libraryMatched > 0 || summary.plexNeedsSync) ? [{
      label: 'Sync to Plex',
      onClick: () => onPipelineAction(playlist.name, 'sync-plex'),
      disabled: Boolean(busy),
    }] : []),
    { label: 'Reconcile Playlist', onClick: () => onPipelineAction(playlist.name, 'reconcile-state'), disabled: Boolean(busy) },
    { label: 'Delete Playlist', onClick: () => onDelete(playlist), danger: true },
  ];

  return (
    <section aria-labelledby="saved-playlists-heading" className="space-y-3">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="min-w-0">
          <h3 id="saved-playlists-heading" className="ops-section-title">Saved playlists</h3>
          <p className="ops-catalog mt-1 text-sm">
            <span>{`${metrics.total.toLocaleString()} saved`}</span>
            <span>{`${metrics.available.toLocaleString()} of ${metrics.tracks.toLocaleString()} tracks in Beets`}</span>
            {metrics.needsAction ? <span className="text-warning">{`${metrics.needsAction.toLocaleString()} need action`}</span> : null}
            {metrics.running ? <span className="text-info">{`${metrics.running.toLocaleString()} running now`}</span> : null}
          </p>
          <p className="mt-1 text-xs text-muted">
            M3U files, manifests and resumable checkpoints kept in the Web Manager data folder.
          </p>
        </div>
        <Button variant="outlined" size="small" onClick={onRefresh} disabled={loading}>
          Refresh Saved Playlists
        </Button>
      </div>

      {loading ? (
        <div className="flex items-center gap-2 py-2" role="status" aria-live="polite">
          <RecordRing spinning className="size-5" />
          <span className="liner-label">Loading saved playlists…</span>
        </div>
      ) : null}
      {error ? <p role="alert" className="text-sm text-danger-text">{error}</p> : null}

      {playlists.length > 0 ? (
        <div className="space-y-3">
          <div className="flex flex-col gap-3 lg:flex-row lg:items-end lg:justify-between">
            <TextField
              label="Find playlist"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              size="small"
              className="lg:max-w-sm"
              fullWidth
            />
            <div role="group" aria-label="Filter saved playlists" className="crate-tabs flex flex-wrap gap-1">
              {SAVED_PLAYLIST_FILTERS.map((option) => (
                <button
                  key={option.key}
                  type="button"
                  className="crate-tab min-h-9 px-3 text-xs transition-colors"
                  aria-pressed={filter === option.key}
                  onClick={() => setFilter(option.key)}
                >
                  {option.label} <span className="tabular-nums">{savedPlaylistFilterCount(metrics, option.key).toLocaleString()}</span>
                </button>
              ))}
            </div>
          </div>
          <div className="text-xs text-muted">
            {`${coveragePercent}% of playlist tracks in Beets. Showing ${filteredRows.length.toLocaleString()} of ${playlists.length.toLocaleString()} saved playlist(s).`}
          </div>
        </div>
      ) : null}

      {!loading && !error && playlists.length === 0 ? (
        <CleanEmptyState title="No playlists have been saved yet" />
      ) : null}
      {!loading && !error && playlists.length > 0 && filteredRows.length === 0 ? (
        <CleanEmptyState title="No saved playlists match the current filters" />
      ) : null}

      {filteredRows.length > 0 ? (
        <div className="crate divide-y divide-walnut-950 rounded-sm">
          {filteredRows.map(({ playlist, summary }) => {
            const expanded = Boolean(expandedRows[playlist.name]);
            const fileBadge = playlistFileBadge(playlist);
            return (
              <div key={playlist.name}>
                <div className={`flex flex-wrap items-center gap-3 px-3 py-3 sm:flex-nowrap ${expanded ? 'bg-walnut-800 brass-rail' : 'hover:bg-walnut-800'}`}>
                  <MixtapeSleeve name={playlist.name} small className="w-12 shrink-0 self-start sm:w-14" />
                  <div
                    role="button"
                    tabIndex={0}
                    aria-expanded={expanded}
                    aria-label={`${expanded ? 'Collapse' : 'Expand'} details for ${playlist.name}`}
                    className="min-w-0 flex-1 cursor-pointer rounded-sm focus-visible:ring-2 focus-visible:ring-brass-300"
                    onClick={() => toggle(playlist.name)}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault();
                        toggle(playlist.name);
                      }
                    }}
                  >
                    <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5">
                      <span className="truncate font-display text-base font-semibold text-zinc-100">{playlist.name}</span>
                      {fileBadge ? <SavedBadge label={fileBadge.label} tone={fileBadge.tone} /> : null}
                      <SavedBadge label={summary.statusBadge} tone={summary.statusTone} />
                      {playlistCheckpointNote(playlist) ? <SavedBadge label={playlistCheckpointNote(playlist)} tone="warn" /> : null}
                      {playlistCoverageNote(playlist) ? <SavedBadge label={playlistCoverageNote(playlist)} tone="idle" /> : null}
                    </div>
                    <div className="mt-0.5 flex min-w-0 flex-wrap gap-x-3 text-xs text-zinc-400">
                      <span className="liner-label">{summary.sourceLabel}</span>
                      <span className="liner-label">{summary.sourceStatus}</span>
                      <span className="liner-label">{summary.updatedLabel}</span>
                    </div>
                    <SavedPlaylistRowContext summary={summary} />
                    <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5">
                      <SavedBadge
                        label={`${summary.libraryMatched.toLocaleString()}/${summary.totalTracks.toLocaleString()} in Beets`}
                        tone={summary.missing ? 'idle' : 'ok'}
                      />
                      {summary.missing > 0 ? <SavedBadge label={`${summary.missing.toLocaleString()} missing`} tone="danger" /> : null}
                      {summary.waitingImport > 0 ? <SavedBadge label={`${summary.waitingImport.toLocaleString()} waiting import`} tone="warn" /> : null}
                      {summary.activeFailures > 0 ? <SavedBadge label={`${summary.activeFailures.toLocaleString()} unresolved`} tone="danger" /> : null}
                      {summary.plexKnown ? (
                        <SavedBadge
                          label={`Plex ${summary.plexMatched.toLocaleString()}/${summary.plexEligible.toLocaleString()}`}
                          tone={summary.plexNeedsSync ? 'warn' : 'ok'}
                          title={summary.plexIssue || undefined}
                        />
                      ) : null}
                      {summary.plexPending > 0 ? (
                        <SavedBadge label={`${summary.plexPending.toLocaleString()} pending Plex`} tone="warn" title={summary.plexIssue || undefined} />
                      ) : null}
                    </div>
                  </div>

                  <div className="flex w-full shrink-0 items-center justify-end gap-1.5 sm:w-auto" onClick={(event) => event.stopPropagation()}>
                    {summary.nextStepKey === 'review' ? (
                      <Button variant="outlined" size="small" color="error" onClick={() => onOpen(playlist.name, issueOptions(summary))}>
                        Review
                      </Button>
                    ) : summary.nextStepKey === 'sync-plex' ? (
                      <Button
                        variant="outlined"
                        size="small"
                        color="warning"
                        disabled={Boolean(busy)}
                        onClick={() => onPipelineAction(playlist.name, 'sync-plex')}
                      >
                        Sync to Plex
                      </Button>
                    ) : (
                      <Button
                        variant="outlined"
                        size="small"
                        color={summary.nextStepKey === 'download-missing' ? 'error' : summary.nextStepKey === 'all-good' ? 'primary' : 'warning'}
                        onClick={() => onOpen(playlist.name)}
                      >
                        Open
                      </Button>
                    )}
                    <ActionMenu
                      triggerAriaLabel={`Actions for ${playlist.name}`}
                      actions={rowActions(playlist, summary)}
                      disabled={Boolean(busy)}
                    />
                  </div>
                </div>
                {expanded ? <SavedPlaylistExpandedDetails summary={summary} /> : null}
              </div>
            );
          })}
        </div>
      ) : null}
    </section>
  );
}
