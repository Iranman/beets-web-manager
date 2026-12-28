// Workbench > Playlists, one saved playlist opened from the list (?playlist=<name>): its J-card and
// figures, the pipeline bar (run, resume, download, import, sync), and its tracks filed by state,
// with every per-track action, the fixes review and the review-row repair drawer.
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import { useMemo, useState } from 'react';
import {
  applyPlaylistTrackAction,
  applySafePlaylistSuggestions,
  getPlaylistRows,
  getPlaylistSuggestions,
  resolvePlaylistTrack,
} from '../../api/client';
import type {
  PlaylistDetailResponse,
  PlaylistEntry,
  PlaylistMatchedTrack,
  PlaylistSuggestionRow,
  PlaylistTrack,
} from '../../api/types';
import { LogViewer } from '../../components/LogViewer';
import { MusicBrainzUnavailableNotice } from '../../components/MusicBrainzUnavailableNotice';
import { formatShortDateTime } from '../../lib/dates';
import { errorMessage } from '../../lib/errors';
import { ConfirmDialog, type PlaylistJobs } from './PlaylistJobs';
import { PlaylistQualityPanel } from './PlaylistQualityPanel';
import { AvailableTrackRow, MissingTrackRow, RemovedTrackRow, TrackList, suggestionRowsByTrack, type ResolveDraft } from './PlaylistTracks';
import {
  ActionMenu,
  MixtapeSleeve,
  PLAYLIST_ROW_PAGE_SIZE,
  isPendingPlexTrack,
  missingRowsForGroup,
  playlistHasResumableCheckpoint,
  trackKey,
  type MenuAction,
  type Notice,
  type PlaylistPipelineAction,
  type TrackGroupId,
} from './playlistShared';

const TRACK_GROUP_LABELS: Record<TrackGroupId, string> = {
  available: 'Available',
  missing: 'Missing',
  waiting: 'Waiting Import',
  failed: 'Failed/Review',
  pending_plex: 'Pending Plex Match',
  removed: 'Removed/Excluded',
};

type TrackAction = 'remove' | 'exclude' | 'restore' | 'delete_staged' | 'retry_download' | 'retry_import';

export function OpenPlaylist({
  name,
  entry,
  detail,
  setDetail,
  detailError,
  jobs,
  actionBusy,
  engineOffline,
  initialGroup,
  initialRepair,
  onRunAction,
  onClose,
  onChanged,
}: {
  name: string;
  /** The playlist's row in the saved list (undefined until the list loads). */
  entry?: PlaylistEntry;
  detail: PlaylistDetailResponse | null;
  setDetail: (update: (current: PlaylistDetailResponse | null) => PlaylistDetailResponse | null) => void;
  detailError: string;
  jobs: PlaylistJobs;
  /** "<name>:<action>" while a pipeline action is starting. */
  actionBusy: string;
  engineOffline: boolean;
  initialGroup?: TrackGroupId;
  initialRepair?: boolean;
  onRunAction: (name: string, action: PlaylistPipelineAction) => Promise<void>;
  onClose: () => void;
  /** Reload the saved list after a change made here. */
  onChanged: () => Promise<void> | void;
}) {
  const [trackGroup, setTrackGroup] = useState<TrackGroupId>(initialGroup ?? 'available');
  // Unset until toggled: the drawer opens itself on ?view=repair or once review rows are loaded.
  const [repairToggled, setRepairOpen] = useState<boolean | undefined>(initialRepair ? true : undefined);
  const [loadingRows, setLoadingRows] = useState<TrackGroupId | ''>('');
  const [hasMore, setHasMore] = useState<Partial<Record<TrackGroupId, boolean>>>({});
  const [rowsError, setRowsError] = useState('');
  const [notice, setNotice] = useState<Notice | null>(null);
  const [providerStatus, setProviderStatus] = useState<{ musicbrainz_unavailable?: boolean; acoustid_status?: string } | null>(null);
  const [resolveDraft, setResolveDraft] = useState<ResolveDraft | null>(null);
  const [resolvingKey, setResolvingKey] = useState('');
  const [suggestionRows, setSuggestionRows] = useState<PlaylistSuggestionRow[]>([]);
  const [loadingSuggestions, setLoadingSuggestions] = useState(false);
  const [applyingSuggestions, setApplyingSuggestions] = useState(false);
  const [trackActionKey, setTrackActionKey] = useState('');
  const [logExpanded, setLogExpanded] = useState(false);
  const [confirmClear, setConfirmClear] = useState(false);

  const matched = detail?.matched ?? [];
  const missing = detail?.missing ?? [];
  const removedExcluded = detail?.removed_excluded ?? [];
  const counts = detail?.counts ?? {};
  const qualityRows = useMemo(() => matched.filter((track) => track.quality && track.quality !== 'ok'), [matched]);
  const repairOpen = repairToggled ?? qualityRows.length > 0;
  const suggestionsByTrack = useMemo(() => suggestionRowsByTrack(suggestionRows), [suggestionRows]);
  const safeSuggestionCount = suggestionRows.filter((row) => row.best?.safe).length;

  const partialDetailRows = Boolean(detail?.partial_tracks_loaded);
  const rowsLoaded = detail?.tracks_loaded !== false || partialDetailRows || Boolean(matched.length || missing.length || removedExcluded.length);
  const loadedRowsAreComplete = rowsLoaded && !partialDetailRows;
  const matchedCount = partialDetailRows
    ? (detail?.available ?? entry?.available ?? matched.length)
    : (matched.length || detail?.available || entry?.available || 0);
  const missingCount = partialDetailRows
    ? (detail?.missing_count ?? entry?.missing ?? missing.length)
    : (missing.length || detail?.missing_count || entry?.missing || 0);
  const totalCount = detail?.total ?? entry?.tracks ?? matchedCount + missingCount;
  // group_totals is the server's partition (library presence wins); the state counts are the fallback.
  const groupTotals = detail?.group_totals;
  const waitingCount = groupTotals?.waiting
    ?? (((counts.downloaded ?? 0) + (counts.waiting_import ?? 0))
      || detail?.checkpoint_waiting_for_import
      || entry?.checkpoint_waiting_for_import
      || entry?.downloaded
      || 0);
  const failedCount = groupTotals?.failed
    ?? ((counts.failed ?? entry?.failed ?? 0) + (counts.review_required ?? entry?.review_required ?? 0));
  const removedCount = (counts.removed ?? entry?.removed ?? 0) + (counts.excluded ?? entry?.excluded ?? 0);
  const reviewRowTotal = Math.max(0, Number(entry?.quality_review || 0)) + Math.max(0, Number(entry?.quality_bad || 0));

  const trackGroups: Array<{ id: TrackGroupId; count: number }> = [
    { id: 'available', count: groupTotals?.available ?? matchedCount },
    { id: 'missing', count: groupTotals?.missing ?? (loadedRowsAreComplete ? missingRowsForGroup('missing', missing).length : Math.max(0, missingCount - waitingCount - failedCount)) },
    { id: 'waiting', count: loadedRowsAreComplete && groupTotals?.waiting === undefined ? missingRowsForGroup('waiting', missing).length : waitingCount },
    { id: 'failed', count: (loadedRowsAreComplete && groupTotals?.failed === undefined ? missingRowsForGroup('failed', missing).length : failedCount) + qualityRows.length },
    { id: 'pending_plex', count: loadedRowsAreComplete ? missingRowsForGroup('pending_plex', missing).length : (detail?.last_plex?.pending_plex_count ?? entry?.plex_pending_count ?? 0) },
    { id: 'removed', count: loadedRowsAreComplete ? removedExcluded.length : removedCount },
  ];

  // The pipeline: a download job, a pipeline job, or the playlist's own last run.
  const pipelineStatus = jobs.downloadState?.status
    || jobs.pipelineJob?.status
    || detail?.last_pipeline?.status
    || entry?.last_pipeline?.status
    || 'idle';
  const pipelineIsActive = pipelineStatus === 'running' || jobs.downloadRunning || jobs.pipelineJobRunning || Boolean(actionBusy);
  const pipelineAction = jobs.downloadState?.phase || detail?.last_pipeline?.action || entry?.last_pipeline?.action || 'none';
  const hasResumable = playlistHasResumableCheckpoint(detail, entry);
  const pipelineFailed = pipelineStatus === 'failed' || pipelineStatus === 'error';
  const stateLabel = pipelineIsActive ? 'running' : hasResumable ? 'interrupted' : pipelineFailed ? 'failed' : 'idle';
  const stateTone = stateLabel === 'interrupted' ? 'text-warning' : stateLabel === 'running' ? 'text-info' : stateLabel === 'failed' ? 'text-danger-text' : 'text-zinc-300';
  const nowLine = pipelineIsActive
    ? (jobs.downloadState?.current || pipelineAction.replace(/_/g, ' '))
    : hasResumable
      ? 'Reconcile, import staged downloads, then continue missing tracks'
      : waitingCount
        ? 'Import downloaded tracks'
        : missingCount
          ? 'Download missing tracks'
          : 'Nothing to download or import';
  const lastCheckpointAt = detail?.checkpoint_updated_at || entry?.checkpoint_updated_at;
  const showLastPipelineError = Boolean(detail?.last_pipeline?.error && !hasResumable);
  const busyRows = pipelineIsActive || Boolean(trackActionKey);
  const run = (action: PlaylistPipelineAction) => void onRunAction(name, action);

  const currentMissingRows = missingRowsForGroup(trackGroup, missing);
  const currentRows = trackGroup === 'available' ? matched : trackGroup === 'removed' ? removedExcluded : currentMissingRows;
  const currentTotal = trackGroups.find((group) => group.id === trackGroup)?.count ?? currentRows.length;
  // Failed/Review also counts the playable rows that need cleanup (they come from the Available rows).
  const currentShown = currentRows.length + (trackGroup === 'failed' ? qualityRows.length : 0);
  const currentUnlisted = Math.max(0, currentTotal - currentShown);
  const currentLoading = loadingRows === trackGroup;
  const canLoadMore = currentUnlisted > 0 && (hasMore[trackGroup] ?? true);
  const currentLabel = TRACK_GROUP_LABELS[trackGroup].toLowerCase();
  // A counted-but-unlisted view never shows its "nothing here" text: that would contradict the tab count.
  const unlistedText = currentLoading
    ? `Loading ${currentLabel} rows…`
    : `${currentUnlisted.toLocaleString()} ${currentLabel} row(s) counted but not loaded yet.`;

  /** The one row pager: appends the next page of a group to the open detail. */
  const loadRows = async (group: TrackGroupId = trackGroup) => {
    const offset = group === 'available' ? matched.length : group === 'removed' ? removedExcluded.length : missingRowsForGroup(group, missing).length;
    setLoadingRows(group);
    setRowsError('');
    try {
      const result = await getPlaylistRows(name, { group, offset, limit: PLAYLIST_ROW_PAGE_SIZE });
      const rows = result.rows ?? [];
      setDetail((current) => {
        if (!current) return current;
        const next: PlaylistDetailResponse = {
          ...current,
          ...(result.summary ?? {}),
          tracks: current.tracks ?? [],
          matched: current.matched ?? [],
          missing: current.missing ?? [],
          removed_excluded: current.removed_excluded ?? [],
          group_totals: result.group_totals && Object.keys(result.group_totals).length ? result.group_totals : current.group_totals,
          tracks_loaded: false,
          partial_tracks_loaded: true,
        };
        if (group === 'available') next.matched = [...(current.matched ?? []), ...(rows as PlaylistMatchedTrack[])];
        else if (group === 'removed') next.removed_excluded = [...(current.removed_excluded ?? []), ...(rows as PlaylistTrack[])];
        else next.missing = [...(current.missing ?? []), ...(rows as PlaylistTrack[])];
        return next;
      });
      setHasMore((current) => ({ ...current, [group]: Boolean(result.has_more) }));
    } catch (err) {
      setRowsError(`${TRACK_GROUP_LABELS[group]} rows for ${name} could not be loaded: ${errorMessage(err)}. Try Load Rows again.`);
    } finally {
      setLoadingRows('');
    }
  };

  const handleTrackAction = async (action: TrackAction, track: PlaylistTrack) => {
    if (action === 'delete_staged') {
      const ok = window.confirm('Delete this downloaded staging file? The Beets music library copy will not be deleted.');
      if (!ok) return;
    }
    setTrackActionKey(`${action}:${trackKey(track)}`);
    setNotice(null);
    try {
      const result = await applyPlaylistTrackAction(name, action, track);
      setDetail(() => result.playlist);
      setHasMore({});
      if (result.job?.job_id && action === 'retry_download') jobs.followDownloadJob(result.job.job_id, name);
      else if (result.job?.jobs_job_id) jobs.followPipelineJob(result.job.jobs_job_id);
      setNotice({
        severity: result.retry_error ? 'error' : 'success',
        message: result.retry_error || `${action.replace(/_/g, ' ')} completed.`,
      });
      await onChanged();
    } catch (err) {
      setNotice({ severity: 'error', message: errorMessage(err) });
    } finally {
      setTrackActionKey('');
    }
  };

  const handleSaveResolve = async () => {
    if (!resolveDraft) return;
    const artist = resolveDraft.artist.trim();
    const title = resolveDraft.title.trim();
    if (!title) {
      setNotice({ severity: 'error', message: 'A title is required to resolve a missing playlist row.' });
      return;
    }
    setResolvingKey(resolveDraft.key);
    setNotice(null);
    try {
      const result = await resolvePlaylistTrack(name, resolveDraft.track, { artist, title });
      setDetail(() => result);
      setResolveDraft(null);
      setNotice({
        severity: 'success',
        message: `Updated ${artist ? `${artist} - ` : ''}${title}. ${result.matched.length.toLocaleString()} available, ${result.missing.length.toLocaleString()} missing.`,
      });
      await onChanged();
    } catch (err) {
      setNotice({ severity: 'error', message: errorMessage(err) });
    } finally {
      setResolvingKey('');
    }
  };

  const handleLoadSuggestions = async () => {
    setLoadingSuggestions(true);
    setNotice(null);
    setProviderStatus(null);
    try {
      const result = await getPlaylistSuggestions(name);
      setSuggestionRows(result.rows ?? []);
      setProviderStatus(result);
      setNotice({
        severity: 'info',
        message: `${result.safe_count.toLocaleString()} safe suggestion(s) found for ${result.total_missing.toLocaleString()} missing track(s).`,
      });
    } catch (err) {
      setNotice({ severity: 'error', message: errorMessage(err) });
    } finally {
      setLoadingSuggestions(false);
    }
  };

  const handleApplySafeSuggestions = async () => {
    setApplyingSuggestions(true);
    setNotice(null);
    setProviderStatus(null);
    try {
      const result = await applySafePlaylistSuggestions(name);
      setDetail(() => result);
      setProviderStatus(result);
      setSuggestionRows([]);
      setResolveDraft(null);
      setNotice({
        severity: 'success',
        message: `Applied ${(result.resolved_count ?? 0).toLocaleString()} safe suggestion(s). ${result.matched.length.toLocaleString()} available, ${result.missing.length.toLocaleString()} missing.`,
      });
      await onChanged();
    } catch (err) {
      setNotice({ severity: 'error', message: errorMessage(err) });
    } finally {
      setApplyingSuggestions(false);
    }
  };

  const showTrackError = (track: PlaylistTrack) => {
    setNotice({
      severity: isPendingPlexTrack(track) ? 'warning' : 'error',
      message: track.plex_issue || track.reason || track.failure_reason || track.pipeline_message || 'No saved detail for this track.',
    });
  };
  const beginResolve = (track: PlaylistTrack, key: string) => setResolveDraft({ key, track, artist: track.artist || '', title: track.title || '' });
  const exclude = (track: PlaylistTrack): MenuAction => ({ label: 'Exclude from Future Sync', onClick: () => void handleTrackAction('exclude', track) });

  const availableActions = (track: PlaylistMatchedTrack): MenuAction[] => [
    { label: 'Remove from Playlist', onClick: () => void handleTrackAction('remove', track) },
    exclude(track),
  ];

  // Each state's menu holds the download/import retries and the membership and match fixes.
  const missingActions = (track: PlaylistTrack, rowKey: string): MenuAction[] => {
    const status = (track.pipeline_status || 'missing').toString().toLowerCase();
    const hasStagedFile = Boolean(track.staged_path);
    if (status === 'plex_pending' || track.retry_action === 'retry_pending_plex_match' || Boolean(track.plex_issue)) {
      return [{ label: 'View Details', onClick: () => showTrackError(track) }, exclude(track)];
    }
    if (hasStagedFile || status === 'downloaded' || status === 'waiting_import' || status === 'importing') {
      return [
        { label: 'Import Now', onClick: () => void handleTrackAction('retry_import', track) },
        ...(hasStagedFile ? [{ label: 'Delete Staged Download', onClick: () => void handleTrackAction('delete_staged', track), danger: true }] : []),
        { label: 'Resolve Match', onClick: () => beginResolve(track, rowKey) },
        exclude(track),
      ];
    }
    if (status === 'failed' || status === 'source_failed' || status === 'review_required' || Boolean(track.failure_reason)) {
      return [
        { label: 'View Error', onClick: () => showTrackError(track) },
        { label: 'Retry', onClick: () => void handleTrackAction(hasStagedFile ? 'retry_import' : 'retry_download', track) },
        { label: 'Resolve Manually', onClick: () => beginResolve(track, rowKey) },
        exclude(track),
      ];
    }
    return [
      { label: 'Retry Download', onClick: () => void handleTrackAction('retry_download', track) },
      { label: 'Resolve Match', onClick: () => beginResolve(track, rowKey) },
      { label: 'Remove from Playlist', onClick: () => void handleTrackAction('remove', track) },
      exclude(track),
    ];
  };

  const moreActions: MenuAction[] = [
    ...(safeSuggestionCount > 0 ? [{
      label: `Apply Safe Fixes (${safeSuggestionCount})`,
      onClick: () => void handleApplySafeSuggestions(),
      disabled: applyingSuggestions || loadingSuggestions || jobs.downloadRunning,
    }] : []),
    { label: 'Sync Sources', onClick: () => run('sync-sources'), disabled: pipelineIsActive },
    { label: 'Sync to Plex', onClick: () => run('sync-plex'), disabled: pipelineIsActive || !matchedCount },
    { label: 'Reconcile Playlist', onClick: () => run('reconcile-state'), disabled: pipelineIsActive },
    ...(hasResumable || pipelineFailed ? [] : [{ label: 'Clear Job Status', onClick: () => run('clear'), danger: true, disabled: pipelineIsActive }]),
  ];

  const emptyText = trackGroup === 'missing'
    ? 'No unresolved missing tracks.'
    : trackGroup === 'waiting'
      ? 'No tracks are waiting for import.'
      : trackGroup === 'pending_plex'
        ? 'No pending Plex matches.'
        : qualityRows.length
          ? 'No failed downloads or review matches. The review rows below only need cleanup.'
          : 'No failed or review tracks.';

  return (
    <section aria-labelledby="open-playlist-title" className="space-y-5">
      <button
        type="button"
        className="min-h-10 rounded px-1 text-sm text-zinc-300 underline underline-offset-4 hover:text-zinc-50"
        onClick={onClose}
      >
        All saved playlists
      </button>

      <div className="grid grid-cols-[5rem_minmax(0,1fr)] gap-4 sm:grid-cols-[8rem_minmax(0,1fr)] md:gap-6">
        <MixtapeSleeve name={name} className="w-full self-start" />
        <div className="min-w-0" aria-live="polite">
          <p className="flex min-w-0 flex-wrap items-baseline gap-x-4 gap-y-1 text-sm">
            <span id="open-playlist-title" className="min-w-0 break-words font-display text-xl font-semibold text-zinc-100">{name}</span>
            <span className={stateTone}>{stateLabel}</span>
            <span className="text-zinc-400">{pipelineAction.replace(/_/g, ' ')}</span>
            {lastCheckpointAt ? <span className="text-xs text-muted">checkpoint {formatShortDateTime(lastCheckpointAt * 1000)}</span> : null}
          </p>
          <dl className="ops-figures mt-3">
            <div><dt>In Beets</dt><dd className="text-success">{matchedCount.toLocaleString()}</dd></div>
            <div><dt>Missing</dt><dd className={missingCount ? 'text-danger-text' : undefined}>{missingCount.toLocaleString()}</dd></div>
            <div><dt>Waiting import</dt><dd className={waitingCount ? 'text-info' : undefined}>{waitingCount.toLocaleString()}</dd></div>
            <div><dt>Failed</dt><dd className={failedCount ? 'text-warning' : undefined}>{failedCount.toLocaleString()}</dd></div>
            <div><dt>Total</dt><dd>{totalCount.toLocaleString()}</dd></div>
          </dl>
          <p className="mt-2 min-w-0 break-words text-sm text-zinc-300"><span className="text-muted">Now:</span> {nowLine}</p>
        </div>
      </div>

      <div className="pl-tracks-bar sticky top-[var(--bw-header-h)] z-10 -mx-3 flex flex-wrap items-center gap-2 border-b border-graphite-800 px-3 py-2 sm:-mx-4 sm:px-4">
        {pipelineIsActive ? (
          <>
            <Button variant="outlined" size="small" onClick={() => run('pause')}>Pause</Button>
            <Button variant="outlined" color="error" size="small" onClick={() => run('stop')}>Stop</Button>
          </>
        ) : (
          <Button
            variant="contained"
            color={hasResumable ? 'warning' : 'primary'}
            size="small"
            disabled={engineOffline}
            onClick={() => run(hasResumable ? 'resume' : 'run-full')}
          >
            {hasResumable ? 'Resume Pipeline' : 'Run Pipeline'}
          </Button>
        )}
        <Button variant="outlined" size="small" disabled={pipelineIsActive || !missingCount} onClick={() => run('download-missing')}>
          Download Missing
        </Button>
        <Button variant="outlined" size="small" disabled={pipelineIsActive || !waitingCount} onClick={() => run('import-downloaded')}>
          Import Downloaded
        </Button>
        {rowsLoaded && missing.length ? (
          <Button
            variant="outlined"
            size="small"
            onClick={() => void handleLoadSuggestions()}
            disabled={loadingSuggestions || applyingSuggestions || jobs.downloadRunning}
          >
            {loadingSuggestions ? 'Reviewing…' : 'Review Fixes'}
          </Button>
        ) : null}
        {hasResumable || pipelineFailed ? (
          <Button variant="outlined" color="error" size="small" disabled={pipelineIsActive} onClick={() => setConfirmClear(true)}>
            Clear Checkpoint
          </Button>
        ) : null}
        <ActionMenu label="More" actions={moreActions} disabled={loadingSuggestions || applyingSuggestions} />
      </div>

      {notice ? <Alert severity={notice.severity} onClose={() => setNotice(null)}>{notice.message}</Alert> : null}
      {detailError ? <Alert severity="error">{detailError}</Alert> : null}
      {rowsError ? <Alert severity="error">{rowsError}</Alert> : null}
      {showLastPipelineError ? <Alert severity="error">{detail?.last_pipeline?.error}</Alert> : null}
      <MusicBrainzUnavailableNotice show={providerStatus?.musicbrainz_unavailable === true} acoustidStatus={providerStatus?.acoustid_status} />

      {jobs.log.length ? (
        <div>
          <LogViewer
            className={`${logExpanded ? 'max-h-72' : 'max-h-24'} text-xs leading-5 text-zinc-400`}
            emptyText="No playlist pipeline log yet."
            lines={logExpanded ? jobs.log : jobs.log.slice(-5)}
            showControls={false}
          />
          <button
            type="button"
            className="mt-1 min-h-10 rounded px-2 text-xs text-zinc-300 underline underline-offset-4 hover:text-zinc-100 active:text-brass-200"
            onClick={() => setLogExpanded((value) => !value)}
          >
            {logExpanded ? 'Collapse Log' : 'Expand Log'}
          </button>
        </div>
      ) : null}

      <div role="group" aria-label="Tracks by state" className="crate-tabs flex flex-wrap gap-1">
        {trackGroups.map((group) => (
          <button
            key={group.id}
            type="button"
            className="crate-tab min-h-9 px-3 text-xs transition-colors"
            aria-pressed={trackGroup === group.id}
            onClick={() => setTrackGroup(group.id)}
          >
            {TRACK_GROUP_LABELS[group.id]} <span className="tabular-nums">{group.count}</span>
          </button>
        ))}
      </div>

      {!rowsLoaded ? (
        <div className="border-y border-graphite-800 py-3 text-sm text-zinc-300">
          <div className="font-medium text-zinc-100">Loaded playlist summary only.</div>
          <div className="mt-1 text-xs text-muted">Track rows load one page at a time so large playlists do not block the page.</div>
        </div>
      ) : currentUnlisted > 0 && currentShown > 0 ? (
        <p className="text-sm text-zinc-300 tabular-nums" role="status" aria-live="polite">
          Showing {currentShown.toLocaleString()} of {currentTotal.toLocaleString()} {currentLabel} rows.
          {canLoadMore || currentLoading
            ? ' Load more to see the rest.'
            : ` Web Manager returned no more rows, so ${currentUnlisted.toLocaleString()} are not listed. Refresh Saved Playlists and open the playlist again; if the gap stays, the playlist's saved row state is out of date.`}
        </p>
      ) : null}
      {!rowsLoaded || canLoadMore ? (
        <Button variant="outlined" size="small" onClick={() => void loadRows(trackGroup)} disabled={Boolean(loadingRows)}>
          {currentLoading ? 'Loading Rows…' : currentRows.length ? 'Load More Rows' : `Load ${TRACK_GROUP_LABELS[trackGroup]} Rows`}
        </Button>
      ) : null}

      {rowsLoaded && trackGroup === 'available' ? (
        <TrackList title="Available in Beets" tone="text-success" empty={!matched.length}>
          {matched.length ? (
            <div className="divide-y divide-graphite-800">
              {matched.map((track, idx) => (
                <AvailableTrackRow key={`available:${idx}:${track.id}`} track={track} actions={availableActions(track)} disabled={busyRows} />
              ))}
            </div>
          ) : currentUnlisted ? unlistedText : 'No matches found.'}
        </TrackList>
      ) : null}

      {rowsLoaded && (trackGroup === 'missing' || trackGroup === 'waiting' || trackGroup === 'failed' || trackGroup === 'pending_plex') ? (
        <TrackList
          title={trackGroup === 'waiting' ? 'Waiting Import' : trackGroup === 'failed' ? 'Failed / Review' : trackGroup === 'pending_plex' ? 'Pending Plex Match' : 'Missing from Beets'}
          tone={trackGroup === 'waiting' ? 'text-info' : trackGroup === 'missing' ? 'text-danger-text' : 'text-warning'}
          empty={!currentMissingRows.length}
        >
          {currentMissingRows.length ? (
            <div className="divide-y divide-graphite-800">
              {currentMissingRows.map((track, idx) => {
                const rowKey = `${idx}:${trackKey(track)}`;
                return (
                  <MissingTrackRow
                    key={rowKey}
                    track={track}
                    rowKey={rowKey}
                    actions={missingActions(track, rowKey)}
                    disabled={busyRows}
                    suggestionRow={suggestionsByTrack.get(trackKey(track))}
                    resolveDraft={resolveDraft}
                    resolving={resolvingKey}
                    onDraft={setResolveDraft}
                    onSaveResolve={() => void handleSaveResolve()}
                    onCancelResolve={() => setResolveDraft(null)}
                  />
                );
              })}
            </div>
          ) : currentUnlisted && !(trackGroup === 'failed' && qualityRows.length) ? unlistedText : <span className="text-success">{emptyText}</span>}
        </TrackList>
      ) : null}

      {trackGroup === 'failed' ? (
        <details
          className="ops-drawer"
          open={repairOpen}
          onToggle={(event) => setRepairOpen(event.currentTarget.open)}
        >
          <summary>
            Review rows
            <span className="text-sm font-normal text-muted">
              {qualityRows.length
                ? `${qualityRows.length.toLocaleString()} playlist row(s) are playable but need album placement or metadata repair.`
                : reviewRowTotal
                  ? `${reviewRowTotal.toLocaleString()} to review`
                  : 'Album placement and metadata repair'}
            </span>
          </summary>
          {repairOpen ? (
            <div className="pb-6 pt-2">
              <PlaylistQualityPanel
                playlistName={name}
                running={detail?.last_pipeline?.status === 'running' || entry?.last_pipeline?.status === 'running'}
                rows={matched.length || hasMore.available !== undefined ? matched : null}
                hasMore={Boolean(hasMore.available)}
                loadingRows={loadingRows === 'available'}
                onLoadRows={() => void loadRows('available')}
                onStarted={onChanged}
              />
            </div>
          ) : null}
        </details>
      ) : null}

      {rowsLoaded && trackGroup === 'removed' ? (
        <TrackList title="Removed / Excluded" tone="text-warning" empty={!removedExcluded.length}>
          {removedExcluded.length ? (
            <div className="divide-y divide-graphite-800 border-t border-graphite-800">
              {removedExcluded.map((track, idx) => (
                <RemovedTrackRow
                  key={`removed:${idx}:${trackKey(track)}:${track.pipeline_status}`}
                  track={track}
                  actions={[{ label: 'Restore to Playlist', onClick: () => void handleTrackAction('restore', track) }]}
                  disabled={busyRows}
                />
              ))}
            </div>
          ) : currentUnlisted ? unlistedText : 'No removed or excluded tracks.'}
        </TrackList>
      ) : null}

      <ConfirmDialog
        open={confirmClear}
        title="Clear this playlist's checkpoint?"
        body={`The saved checkpoint and job status of ${name}'s last run are deleted, so Resume Pipeline can no longer continue it. The playlist, its tracks and any downloads waiting in staging are kept.`}
        confirmLabel="Clear Checkpoint"
        danger
        busy={actionBusy === `${name}:clear`}
        onClose={() => setConfirmClear(false)}
        onConfirm={() => {
          setConfirmClear(false);
          run('clear');
        }}
      />
    </section>
  );
}

