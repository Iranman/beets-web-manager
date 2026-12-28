// Workbench > Playlists: the one home of playlist work. The saved playlists come first; one opens
// with ?playlist=<name> (its pipeline, tracks, fixes and review-row repair); "Add or import
// playlist" makes a new one. Plex sync status, Sync All and the auto-sync link sit in the aside.
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router';
import {
  deletePlaylist,
  getJob,
  getPlaylistDetails,
  getPlaylistSyncStatus,
  runPlaylistPipelineAction,
  syncPlaylists,
} from '../../api/client';
import type { PlaylistDetailResponse, PlaylistEntry, PlaylistSyncStatusResponse } from '../../api/types';
import { useEngineOffline } from '../../components/EngineOfflineBanner';
import { errorMessage, panelError } from '../../lib/errors';
import { useInterval } from '../../lib/hooks';
import { AddPlaylist } from './AddPlaylist';
import { OpenPlaylist } from './OpenPlaylist';
import { PlaylistJobProgress, usePlaylistJobs } from './PlaylistJobs';
import { PlaylistSyncSummary, playlistSyncStatusLabel } from './PlaylistSyncSummary';
import { SavedPlaylists, type OpenPlaylistOptions } from './SavedPlaylists';
import { useSavedPlaylists, type Notice, type PlaylistPipelineAction } from './playlistShared';

const PLAYLIST_SYNC_STATUS_POLL_MS = 60_000;

function reviewRowCount(playlist: PlaylistEntry): number {
  return Math.max(0, Number(playlist.quality_review || 0)) + Math.max(0, Number(playlist.quality_bad || 0));
}

export function PlaylistsPanel({
  selected,
  view = '',
  onSelect,
  onJobStarted,
}: {
  /** ?playlist=: the open saved playlist, or '' for the list. */
  selected: string;
  /** ?view=repair opens the open playlist's review-row repair drawer. */
  view?: string;
  onSelect: (name: string, view?: string) => void;
  onJobStarted?: () => void;
}) {
  // Sync, pipeline runs and deletes need the Beets engine.
  const engineOffline = useEngineOffline();
  const saved = useSavedPlaylists();
  const { playlists, reload: reloadPlaylists } = saved;
  const [detail, setDetail] = useState<PlaylistDetailResponse | null>(null);
  const [detailError, setDetailError] = useState('');
  const [actionBusy, setActionBusy] = useState('');
  const [openOptions, setOpenOptions] = useState<OpenPlaylistOptions>({});
  const [syncStatus, setSyncStatus] = useState<PlaylistSyncStatusResponse | null>(null);
  const [syncNotice, setSyncNotice] = useState<Notice | null>(null);
  const [syncJobId, setSyncJobId] = useState('');
  const [startingSync, setStartingSync] = useState(false);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;

  const entry = playlists.find((playlist) => playlist.name === selected);
  const unknownPlaylist = Boolean(selected && !saved.loading && !saved.error && !entry);
  const openName = entry ? selected : '';

  const loadDetail = useCallback(async (name: string) => {
    if (!name) {
      setDetail(null);
      return;
    }
    setDetailError('');
    try {
      const result = await getPlaylistDetails(name, { mode: 'summary' });
      if (selectedRef.current === name) setDetail(result);
    } catch (err) {
      setDetailError(`${name} could not be loaded: ${errorMessage(err)}. Refresh Saved Playlists to try again.`);
    }
  }, []);

  const jobs = usePlaylistJobs(async () => {
    if (selectedRef.current) await loadDetail(selectedRef.current);
    await reloadPlaylists();
  });
  const { followPipelineJob } = jobs;

  useEffect(() => {
    setDetail(null);
    void loadDetail(openName);
  }, [openName, loadDetail]);

  // Rejoin the playlist's running pipeline job after a reload.
  const runningJobId = detail?.last_pipeline?.status === 'running' ? detail.last_pipeline.jobs_job_id || '' : '';
  useEffect(() => {
    if (runningJobId) followPipelineJob(runningJobId);
  }, [runningJobId, followPipelineJob]);

  // The old Jobs review-row link (/jobs?tab=playlist-repair) named no playlist: open the first one with review rows.
  useEffect(() => {
    if (view !== 'repair' || selected || !playlists.length) return;
    const first = playlists.find((playlist) => reviewRowCount(playlist) > 0);
    if (first) onSelect(first.name, 'repair');
  }, [view, selected, playlists, onSelect]);

  const loadSyncStatus = useCallback(async () => {
    try {
      setSyncStatus(await getPlaylistSyncStatus());
    } catch {
      setSyncStatus(null);
    }
  }, []);
  useEffect(() => {
    void loadSyncStatus();
  }, [loadSyncStatus]);
  useInterval(() => { void loadSyncStatus(); }, PLAYLIST_SYNC_STATUS_POLL_MS);

  // Follow the Sync All job this tab started (or joined) until it ends.
  useEffect(() => {
    if (!syncJobId) return undefined;
    let cancelled = false;
    const check = async () => {
      try {
        const job = await getJob(syncJobId);
        if (cancelled || job.status === 'running') return;
        setSyncJobId('');
        void loadSyncStatus();
        void reloadPlaylists();
        setSyncNotice(job.status === 'success'
          ? { severity: 'success', message: 'Playlist sync finished. Any pending tracks are listed below.' }
          : {
              severity: 'error',
              message: `Playlist sync ${job.status === 'cancelled' || job.status === 'killed' ? 'was cancelled' : 'failed'}${typeof job.result?.error === 'string' ? `: ${job.result.error}` : ''}. Lists that did not sync are marked below; open Jobs for the log.`,
            });
      } catch {
        // Transient poll failure: try again on the next tick.
      }
    };
    const timer = window.setInterval(() => { void check(); }, 3_000);
    void check();
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [syncJobId, loadSyncStatus, reloadPlaylists]);

  const handleSyncAll = async () => {
    setStartingSync(true);
    setSyncNotice(null);
    try {
      const started = await syncPlaylists();
      setSyncJobId(started.job_id);
      setSyncNotice({
        severity: 'info',
        message: started.already_running
          ? 'A playlist sync was already running, so no second one was started. Following that run.'
          : 'Playlist sync started.',
      });
    } catch (err) {
      setSyncNotice({ severity: 'error', message: `Playlist sync did not start: ${errorMessage(err)}` });
    } finally {
      setStartingSync(false);
    }
  };

  /** Every pipeline action of every playlist goes through here. */
  const runAction = async (name: string, action: PlaylistPipelineAction) => {
    setActionBusy(`${name}:${action}`);
    jobs.setNotice(null);
    setDetailError('');
    try {
      const started = await runPlaylistPipelineAction(name, action);
      if (action === 'clear') {
        jobs.clearDownloadPanel();
      } else if (action === 'pause' || action === 'stop') {
        jobs.stopFollowing();
        jobs.setNotice({ severity: 'info', message: `Playlist pipeline ${action === 'pause' ? 'paused at its checkpoint' : 'stopped'}.` });
      } else if (action === 'download-missing' || action === 'run-full' || action === 'resume') {
        if (started.job_id) jobs.followDownloadJob(started.job_id, name);
      } else if (started.jobs_job_id || started.job_id) {
        jobs.followPipelineJob(started.jobs_job_id || started.job_id || '');
      }
      if (action !== 'pause' && action !== 'stop' && action !== 'clear') {
        jobs.setNotice({ severity: 'info', message: `${action.replace(/-/g, ' ')} started for ${name}.` });
        onJobStarted?.();
      }
      if (name === selectedRef.current) await loadDetail(name);
      await reloadPlaylists();
    } catch (err) {
      jobs.setNotice({ severity: 'error', message: `${action.replace(/-/g, ' ')} did not start for ${name}: ${errorMessage(err)}` });
    } finally {
      setActionBusy('');
    }
  };

  const handleDelete = async (playlist: PlaylistEntry) => {
    const ok = window.confirm(`Delete the saved playlist "${playlist.name}" from M3U/Plex only? Songs in Beets will not be deleted.`);
    if (!ok) return;
    jobs.setNotice(null);
    try {
      const result = await deletePlaylist(playlist.name, true);
      const plexNote = result.plex_error
        ? ` Plex delete error: ${result.plex_error}`
        : result.plex_deleted
          ? ` Deleted ${result.plex_deleted} Plex playlist(s).`
          : '';
      jobs.setNotice({ severity: 'success', message: `Deleted playlist ${playlist.name}. Library songs were not deleted.${plexNote}` });
      if (selectedRef.current === playlist.name) onSelect('');
      await reloadPlaylists();
    } catch (err) {
      jobs.setNotice({ severity: 'error', message: `${playlist.name} was not deleted: ${errorMessage(err)}` });
    }
  };

  const open = (name: string, options: OpenPlaylistOptions = {}) => {
    setOpenOptions(options);
    jobs.setNotice(null);
    onSelect(name, options.repair ? 'repair' : '');
  };

  const listError = panelError(saved.error, engineOffline)
    ? `Saved playlists could not be loaded: ${saved.error}. Use Refresh Saved Playlists to try again.`
    : '';
  const syncBusy = startingSync || Boolean(syncJobId) || Boolean(syncStatus?.running);

  return (
    <section aria-labelledby="playlists-title" className="playlists-bolder ops-split">
      <div className="ops-split-aside space-y-4">
        <div>
          <h2 id="playlists-title" className="ops-section-title">Playlists</h2>
          <p className="mt-2 text-sm leading-relaxed text-muted">
            Make a playlist from a link, an M3U file or a track list, download and import what Beets is missing, and keep it in sync with Plex.
          </p>
        </div>
        <section aria-labelledby="playlist-sync-heading" className="space-y-2 border-t border-graphite-800 pt-3">
          <h3 id="playlist-sync-heading" className="text-sm font-semibold text-zinc-100">Sync to Plex</h3>
          <p className="text-sm text-zinc-300">
            {syncStatus ? playlistSyncStatusLabel(syncStatus) : 'Sync status loads with the saved playlists.'}
          </p>
          {syncStatus?.last_job_id ? (
            <Link className="block min-h-10 text-sm text-zinc-300 underline underline-offset-4 hover:text-zinc-50" to={`/jobs?job=${encodeURIComponent(syncStatus.last_job_id)}`}>
              View last sync job
            </Link>
          ) : null}
          <p className="text-xs text-muted">
            Auto-sync and its interval are set in{' '}
            <Link className="text-zinc-300 underline underline-offset-4 hover:text-zinc-50" to="/system">
              System › Environment variables › Playlists &amp; Download Providers
            </Link>
            ; a change applies after a restart.
          </p>
          <Button variant="contained" size="small" onClick={() => void handleSyncAll()} disabled={syncBusy || engineOffline}>
            {syncJobId || syncStatus?.running ? 'Syncing to Plex…' : 'Sync All to Plex'}
          </Button>
          {syncNotice ? <Alert severity={syncNotice.severity} onClose={() => setSyncNotice(null)}>{syncNotice.message}</Alert> : null}
          {syncStatus?.last_error ? <Alert severity="error">{syncStatus.last_error}</Alert> : null}
          <PlaylistSyncSummary status={syncStatus} />
        </section>
      </div>

      <div className="min-w-0 space-y-8">
        {jobs.notice ? <Alert severity={jobs.notice.severity} onClose={() => jobs.setNotice(null)}>{jobs.notice.message}</Alert> : null}
        {unknownPlaylist ? (
          <Alert severity="warning">No saved playlist is named &quot;{selected}&quot;. Pick one from the list below.</Alert>
        ) : null}
        <PlaylistJobProgress
          downloadState={jobs.downloadState}
          downloadError={jobs.downloadError}
          onClear={jobs.clearDownloadPanel}
          onRetryMissing={jobs.retryMissing}
          canRetryMissing={Boolean((jobs.downloadState?.missing?.length ?? 0) > 0 && !jobs.downloadRunning && jobs.downloadPlaylistName)}
        />

        {openName ? (
          <OpenPlaylist
            key={openName}
            name={openName}
            entry={entry}
            detail={detail}
            setDetail={setDetail}
            detailError={detailError}
            jobs={jobs}
            actionBusy={actionBusy}
            engineOffline={engineOffline}
            initialGroup={openOptions.group ?? (view === 'repair' ? 'failed' : undefined)}
            initialRepair={openOptions.repair || view === 'repair'}
            onRunAction={runAction}
            onClose={() => {
              setOpenOptions({});
              onSelect('');
            }}
            onChanged={reloadPlaylists}
          />
        ) : (
          <SavedPlaylists
              playlists={playlists}
              loading={saved.loading}
              error={listError}
              busy={actionBusy}
              onOpen={open}
              onPipelineAction={(name, action) => void runAction(name, action)}
              onDelete={(playlist) => void handleDelete(playlist)}
              onRefresh={() => {
                void reloadPlaylists();
                void loadSyncStatus();
              }}
          />
        )}
        {/* Kept mounted while a playlist is open, so a half-filled form is never lost. */}
        <div hidden={Boolean(openName)}>
          <AddPlaylist
            playlists={playlists}
            jobs={jobs}
            onSaved={(name, notice) => {
              void reloadPlaylists().then(() => {
                open(name);
                jobs.setNotice(notice);
              });
            }}
          />
        </div>
      </div>
    </section>
  );
}
