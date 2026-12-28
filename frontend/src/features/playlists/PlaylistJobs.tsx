// Workbench > Playlists: the playlist download and pipeline jobs. One hook follows the download
// job (kept across reloads in localStorage) and the pipeline job, and words their outcome; the
// progress block and the download confirmation sit here too.
import { Dialog, DialogBackdrop, DialogPanel, DialogTitle } from '@headlessui/react';
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import LinearProgress from '@mui/material/LinearProgress';
import { useCallback, useEffect, useRef, useState } from 'react';
import { getJob, getPlaylistDownloadStatus, startPlaylistDownload } from '../../api/client';
import type { JobResponse, PlaylistCreateResponse, PlaylistDownloadStatusResponse, PlaylistTrack } from '../../api/types';
import { errorMessage } from '../../lib/errors';
import {
  canonicalNote,
  matchedAsTracks,
  playlistPollDelay,
  playlistStatusMessage,
  playlistStatusSeverity,
  statusLabel,
  type Notice,
} from './playlistShared';

const PLAYLIST_DOWNLOAD_POLL_MS = 3_000;
const PLAYLIST_DOWNLOAD_RETRY_POLL_MS = 6_000;
const PLAYLIST_PIPELINE_JOB_POLL_MS = 5_000;

const PLAYLIST_JOB_STORAGE_KEY = 'beets-playlist-download-job-id';
const PLAYLIST_LAST_JOB_STORAGE_KEY = 'beets-playlist-download-last-job-id';

function statusTone(status: string): string {
  if (status === 'matched' || status === 'downloaded' || status === 'waiting_import') return 'text-success';
  if (status === 'searching' || status === 'importing' || status === 'queued') return 'text-info';
  if (status === 'failed' || status === 'source_failed') return 'text-danger-text';
  return 'text-zinc-300';
}

function metric(label: string, value: number | string, tone = 'text-zinc-100') {
  return (
    <div className="min-w-0 border-t border-graphite-800 pt-1.5">
      <div className={`text-lg font-semibold tabular-nums ${tone}`}>{value}</div>
      <div className="mt-0.5 text-xs text-muted">{label}</div>
    </div>
  );
}

/** The tab's one confirmation dialog: Save & Download Missing and Clear Checkpoint. */
export function ConfirmDialog({
  open,
  title,
  body,
  confirmLabel,
  busy,
  danger = false,
  onClose,
  onConfirm,
}: {
  open: boolean;
  title: string;
  body: string;
  confirmLabel: string;
  busy: boolean;
  danger?: boolean;
  onClose: () => void;
  onConfirm: () => void;
}) {
  return (
    <Dialog open={open} onClose={busy ? () => undefined : onClose} className="relative z-50">
      <DialogBackdrop className="fixed inset-0 bg-graphite-950/70" />
      <div className="fixed inset-0 flex items-center justify-center p-4">
        <DialogPanel className="w-full max-w-md rounded-md border border-graphite-700 bg-graphite-900 p-5">
          <DialogTitle className="text-base font-semibold text-zinc-100">{title}</DialogTitle>
          <p className="mt-2 text-sm text-zinc-400">{body}</p>
          <div className="mt-5 flex justify-end gap-2">
            <Button variant="outlined" onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button variant="contained" color={danger ? 'error' : 'primary'} onClick={onConfirm} disabled={busy}>
              {busy ? 'Starting…' : confirmLabel}
            </Button>
          </div>
        </DialogPanel>
      </div>
    </Dialog>
  );
}

/** The last or running download job: its figures, per-track status and outcome. */
export function PlaylistJobProgress({
  downloadState,
  downloadError,
  onClear,
  onRetryMissing,
  canRetryMissing,
}: {
  downloadState: PlaylistDownloadStatusResponse | null;
  downloadError: string;
  onClear: () => void;
  onRetryMissing?: () => void;
  canRetryMissing?: boolean;
}) {
  if (!downloadState && !downloadError) return null;
  const round = downloadState?.round
    ? `round ${downloadState.round}${downloadState.max_rounds ? `/${downloadState.max_rounds}` : ''}`
    : '';
  const progress = downloadState?.total
    ? `${downloadState.done ?? 0} / ${downloadState.total}${downloadState.failed ? ` (${downloadState.failed} failed)` : ''}`
    : downloadState?.matched_after_import !== undefined
      ? `${downloadState.matched_after_import} matched`
      : '';
  const detail = [downloadState?.phase, round, progress].filter(Boolean).join(' · ');
  const trackStatuses = downloadState?.track_status_list ?? [];
  const statusCounts = trackStatuses.reduce<Record<string, number>>((counts, row) => {
    counts[row.status] = (counts[row.status] ?? 0) + 1;
    return counts;
  }, {});
  const available = downloadState?.matched_after_import
    ?? downloadState?.matched?.length
    ?? downloadState?.matched_initial
    ?? statusCounts.matched
    ?? 0;
  const missing = downloadState?.missing_after_import
    ?? downloadState?.missing?.length
    ?? downloadState?.missing_initial
    ?? statusCounts.missing
    ?? 0;
  const downloaded = (statusCounts.downloaded ?? 0) + (statusCounts.waiting_import ?? 0);
  const failed = (statusCounts.failed ?? 0) + (statusCounts.source_failed ?? 0);
  const total = downloadState?.tracks?.length || (available + missing) || downloadState?.total || trackStatuses.length;
  const percent = total ? Math.max(0, Math.min(100, Math.round((available / total) * 100))) : 0;
  const active = downloadState?.status === 'running';
  const methods = downloadState?.download_methods?.length ? downloadState.download_methods.join(', ') : 'auto';
  const orderedStatuses = ['matched', 'downloaded', 'waiting_import', 'importing', 'searching', 'queued', 'missing', 'failed', 'source_failed'];
  const statusSummary = orderedStatuses
    .filter((status) => statusCounts[status])
    .map((status) => `${statusLabel(status)} ${statusCounts[status]}`);
  const doneSeverity = playlistStatusSeverity(downloadState?.playlist);
  const doneLabel = doneSeverity === 'error'
    ? 'Playlist saved; Plex sync failed'
    : doneSeverity === 'warning'
      ? 'Playlist saved; Plex sync partially completed'
      : doneSeverity === 'info'
        ? 'Playlist saved; Plex not configured'
        : 'Playlist sync complete';
  const doneNoticeTone = doneSeverity === 'error'
    ? 'text-danger-text'
    : doneSeverity === 'warning'
      ? 'text-warning'
      : doneSeverity === 'info'
        ? 'text-info'
        : 'text-success';

  return (
    <div className="border-y border-graphite-800 py-3">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div className="text-sm font-medium text-zinc-200">
          {downloadState?.status === 'done'
            ? doneLabel
            : downloadState?.status === 'error'
              ? 'Playlist job failed'
              : downloadState?.current || 'Playlist job running'}
        </div>
        <div className="text-xs text-muted">
          {detail}
        </div>
      </div>
      {downloadError ? <Alert severity="error" sx={{ mb: 2 }}>{downloadError}</Alert> : null}
      {downloadState ? (
        <div className="mb-3 space-y-2">
          <div className="grid grid-cols-2 gap-2 md:grid-cols-6">
            {metric('Available', available, 'text-success')}
            {metric('Missing', missing, missing ? 'text-danger-text' : 'text-zinc-100')}
            {metric('Waiting Import', downloaded, downloaded ? 'text-info' : 'text-zinc-100')}
            {metric('Failed', failed, failed ? 'text-danger-text' : 'text-zinc-100')}
            {metric('Round', downloadState.round ? `${downloadState.round}/${downloadState.max_rounds || '?'}` : '-', 'text-brass-300')}
            {metric('Sources', methods, 'text-zinc-300')}
          </div>
          <LinearProgress
            value={percent}
            variant={total ? 'determinate' : 'indeterminate'}
            sx={{ borderRadius: 1 }}
          />
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap gap-1.5">
              {downloadState.resumed ? <Chip label="resumed" size="small" variant="outlined" /> : null}
              {statusSummary.map((label) => (
                <Chip key={label} label={label} size="small" variant="outlined" />
              ))}
            </div>
            {!active ? (
              <div className="flex flex-wrap gap-2">
                {canRetryMissing && onRetryMissing ? (
                  <Button size="small" variant="contained" onClick={onRetryMissing}>
                    Continue Missing
                  </Button>
                ) : null}
                <Button size="small" variant="outlined" onClick={onClear}>
                  Clear
                </Button>
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
      {trackStatuses.length ? (
        <div className="mb-3 max-h-52 overflow-auto border-y border-graphite-800">
          <div className="grid grid-cols-[minmax(0,1fr)_8rem_8rem] border-b border-graphite-800 px-3 py-2 text-xs font-semibold text-muted">
            <span>Track</span>
            <span>Source</span>
            <span>Status</span>
          </div>
          {trackStatuses.map((row) => (
            <div key={row.id} className="grid grid-cols-[minmax(0,1fr)_8rem_8rem] items-start gap-2 border-t border-graphite-800 px-3 py-2 text-xs first:border-t-0">
              <div className="min-w-0">
                <div className="truncate text-zinc-200">{[row.artist, row.title].filter(Boolean).join(' - ')}</div>
                {canonicalNote(row) ? <div className="truncate text-info">{canonicalNote(row)}</div> : null}
                {row.message ? <div className="truncate text-muted">{row.message}</div> : null}
              </div>
              <span className="truncate text-zinc-400">{row.method || '-'}</span>
              <span className={`truncate ${statusTone(row.status)}`}>
                {statusLabel(row.status)}
              </span>
            </div>
          ))}
        </div>
      ) : null}
      <div className="text-xs text-muted">
        Open Jobs for the full persisted job log.
      </div>
      {downloadState?.status === 'done' && playlistStatusMessage(downloadState.playlist) ? (
        <div className={`mt-3 border-t border-graphite-800 pt-2 text-sm ${doneNoticeTone}`}>
          {playlistStatusMessage(downloadState.playlist)}
          {downloadState.missing_after_import ? ` · ${downloadState.missing_after_import} still missing` : ''}
        </div>
      ) : null}
    </div>
  );
}

type PipelineJobResult = { plex?: PlaylistCreateResponse['plex']; playlist?: PlaylistCreateResponse } | undefined;

/** How a finished pipeline job is reported, Plex outcome included. */
export function pipelineJobNotice(job: JobResponse): Notice {
  const result = job.result as PipelineJobResult;
  const plex = result?.plex ?? result?.playlist?.plex;
  const plexFailed = Boolean(plex?.error || plex?.status === 'failed');
  const plexPartial = Boolean(plex?.status === 'partial_success' || plex?.status === 'partial' || (plex?.pending_plex_count ?? plex?.tracks_unmatched ?? 0) > 0);
  if (job.status !== 'success') return { severity: 'error', message: 'Playlist pipeline action failed. The reason is shown in the job log.' };
  if (plexFailed) return { severity: 'error', message: `Playlist files saved; Plex sync failed: ${plex?.error || plex?.issue_reason || 'not updated'}` };
  if (plexPartial) {
    return {
      severity: 'warning',
      message: `Plex sync partially completed: ${plex?.tracks_matched ?? 0} of ${plex?.tracks_requested ?? 0} tracks added; ${plex?.pending_plex_count ?? plex?.tracks_unmatched ?? 0} pending Plex match(es).`,
    };
  }
  return { severity: 'success', message: 'Playlist pipeline action completed.' };
}

export type StartDownloadInput = {
  name: string;
  /** Missing tracks to fetch. */
  tracks: PlaylistTrack[];
  /** The whole playlist, so it is rebuilt in order after the import. */
  allTracks: PlaylistTrack[];
  /** 'auto' or one download source. */
  method: string;
};

/** Follows the tab's download job and pipeline job. `onSettled` runs when either one ends. */
export function usePlaylistJobs(onSettled: () => Promise<void> | void) {
  const settled = useRef(onSettled);
  settled.current = onSettled;
  const [notice, setNotice] = useState<Notice | null>(null);
  const [downloadJobId, setDownloadJobId] = useState(() => localStorage.getItem(PLAYLIST_JOB_STORAGE_KEY) ?? '');
  const [lastDownloadJobId, setLastDownloadJobId] = useState(() => localStorage.getItem(PLAYLIST_LAST_JOB_STORAGE_KEY) ?? '');
  const [downloadState, setDownloadState] = useState<PlaylistDownloadStatusResponse | null>(null);
  const [downloadError, setDownloadError] = useState('');
  const [startingDownload, setStartingDownload] = useState(false);
  const [pipelineJobId, setPipelineJobId] = useState('');
  const [pipelineJob, setPipelineJob] = useState<JobResponse | null>(null);
  // The playlist the followed download job belongs to, set with every job followed here. A job
  // rejoined from localStorage on load has none; its status's playlist_name names it instead.
  const [downloadName, setDownloadName] = useState('');

  /** Follow a download job. The shown state is dropped until this job's first poll, so Continue
   * Missing can never pair this job's playlist with another job's tracks. */
  const followDownloadJob = useCallback((jobId: string, playlistName: string) => {
    setDownloadState(null);
    setDownloadName(playlistName);
    setDownloadJobId(jobId);
    setLastDownloadJobId(jobId);
    localStorage.setItem(PLAYLIST_JOB_STORAGE_KEY, jobId);
    localStorage.setItem(PLAYLIST_LAST_JOB_STORAGE_KEY, jobId);
  }, []);

  const followPipelineJob = useCallback((jobId: string) => {
    setPipelineJobId(jobId);
    setPipelineJob(jobId ? { ok: true, job_id: jobId, status: 'running', log: ['(starting…)'] } : null);
  }, []);

  /** Pause/Stop: the server keeps the checkpoint; this tab stops following. */
  const stopFollowing = useCallback(() => {
    setDownloadJobId('');
    setPipelineJobId('');
  }, []);

  const clearDownloadPanel = useCallback(() => {
    setDownloadJobId('');
    setLastDownloadJobId('');
    setDownloadState(null);
    setDownloadError('');
    localStorage.removeItem(PLAYLIST_JOB_STORAGE_KEY);
    localStorage.removeItem(PLAYLIST_LAST_JOB_STORAGE_KEY);
    setPipelineJobId('');
    setPipelineJob(null);
  }, []);

  // Show the last finished download job again after a reload, or rejoin it if it still runs.
  useEffect(() => {
    if (downloadJobId || !lastDownloadJobId || downloadState || downloadError) return undefined;
    let cancelled = false;
    getPlaylistDownloadStatus(lastDownloadJobId)
      .then((state) => {
        if (cancelled) return;
        if (state.status === 'running') {
          localStorage.setItem(PLAYLIST_JOB_STORAGE_KEY, lastDownloadJobId);
          setDownloadJobId(lastDownloadJobId);
          return;
        }
        setDownloadState(state);
      })
      .catch(() => {
        if (cancelled) return;
        localStorage.removeItem(PLAYLIST_LAST_JOB_STORAGE_KEY);
        setLastDownloadJobId('');
      });
    return () => {
      cancelled = true;
    };
  }, [downloadError, downloadJobId, downloadState, lastDownloadJobId]);

  useEffect(() => {
    if (!downloadJobId) return undefined;
    let cancelled = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const state = await getPlaylistDownloadStatus(downloadJobId);
        if (cancelled) return;
        setDownloadState(state);
        setDownloadError('');
        if (state.status === 'done' || state.status === 'error') {
          setDownloadJobId('');
          setLastDownloadJobId(downloadJobId);
          localStorage.removeItem(PLAYLIST_JOB_STORAGE_KEY);
          localStorage.setItem(PLAYLIST_LAST_JOB_STORAGE_KEY, downloadJobId);
          if (state.status === 'done') {
            setNotice({
              severity: playlistStatusSeverity(state.playlist),
              message: playlistStatusMessage(state.playlist) || 'Playlist files saved.',
            });
          } else {
            setDownloadError(state.interrupted
              ? 'Previous playlist job was interrupted. Use Resume Pipeline to continue from the checkpoint.'
              : 'Playlist import/sync job failed.');
          }
          void settled.current();
          return;
        }
        timer = window.setTimeout(poll, playlistPollDelay(PLAYLIST_DOWNLOAD_POLL_MS));
      } catch (err) {
        if (cancelled) return;
        setDownloadError(errorMessage(err));
        if (err instanceof Error && err.message.toLowerCase().includes('job not found')) {
          setDownloadJobId('');
          localStorage.removeItem(PLAYLIST_JOB_STORAGE_KEY);
          setLastDownloadJobId((last) => {
            if (last !== downloadJobId) return last;
            localStorage.removeItem(PLAYLIST_LAST_JOB_STORAGE_KEY);
            return '';
          });
          return;
        }
        timer = window.setTimeout(poll, playlistPollDelay(PLAYLIST_DOWNLOAD_RETRY_POLL_MS));
      }
    };
    void poll();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, [downloadJobId]);

  useEffect(() => {
    if (!pipelineJobId) return undefined;
    let cancelled = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const job = await getJob(pipelineJobId);
        if (cancelled) return;
        setPipelineJob(job);
        if (job.status === 'running') {
          timer = window.setTimeout(poll, playlistPollDelay(PLAYLIST_PIPELINE_JOB_POLL_MS));
          return;
        }
        await settled.current();
        if (!cancelled) setNotice(pipelineJobNotice(job));
      } catch (err) {
        if (!cancelled) setNotice({ severity: 'error', message: errorMessage(err) });
      }
    };
    void poll();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
  }, [pipelineJobId]);

  const startDownload = useCallback(async ({ name, tracks, allTracks, method }: StartDownloadInput) => {
    setStartingDownload(true);
    setDownloadError('');
    setNotice(null);
    const starting: PlaylistDownloadStatusResponse = {
      ok: true,
      status: 'running',
      phase: tracks.length ? 'download' : 'sync',
      current: tracks.length ? 'starting missing-track download' : 'starting playlist sync',
      log: ['(starting…)'],
      done: 0,
      failed: 0,
      total: tracks.length,
      download_methods: method === 'auto' ? ['slskd', 'ytdlp', 'soundcloud'] : [method],
    };
    setDownloadState(starting);
    try {
      const started = await startPlaylistDownload({
        name,
        tracks,
        all_tracks: allTracks.length ? allTracks : tracks,
        methods: method === 'auto' ? undefined : [method],
        sync_after_import: true,
      });
      followDownloadJob(started.job_id, name);
      setDownloadState(starting); // carries no tracks, so Continue Missing stays off until the first poll
      if (started.resumed) setNotice({ severity: 'info', message: 'Resumed the existing playlist download job.' });
      return true;
    } catch (err) {
      setDownloadError(errorMessage(err));
      return false;
    } finally {
      setStartingDownload(false);
    }
  }, [followDownloadJob]);

  /** The playlist of the shown download job, never the open one: Continue Missing rebuilds it.
   * The status that supplies the tracks names it first; the name recorded on follow is the fallback. */
  const downloadPlaylistName = downloadState?.playlist_name || downloadName || '';

  /** Continue Missing: fetch what the shown download job still lists as missing, for its playlist. */
  const retryMissing = useCallback(() => {
    const missing = downloadState?.missing ?? [];
    const all = downloadState?.tracks?.length
      ? downloadState.tracks
      : [...matchedAsTracks(downloadState?.matched ?? []), ...missing];
    if (!missing.length || !downloadPlaylistName) return;
    void startDownload({ name: downloadPlaylistName, tracks: missing, allTracks: all, method: 'auto' });
  }, [downloadPlaylistName, downloadState, startDownload]);

  const downloadRunning = Boolean(downloadJobId) || startingDownload;
  return {
    notice,
    setNotice,
    downloadState,
    downloadError,
    downloadRunning,
    startingDownload,
    pipelineJob,
    pipelineJobRunning: pipelineJob?.status === 'running',
    /** The live log: the download job's, else the pipeline job's. */
    log: downloadState?.log ?? pipelineJob?.log ?? [],
    followDownloadJob,
    followPipelineJob,
    stopFollowing,
    clearDownloadPanel,
    startDownload,
    retryMissing,
    downloadPlaylistName,
  };
}

export type PlaylistJobs = ReturnType<typeof usePlaylistJobs>;
