// Workbench > Playlists, "Add or import playlist": read a playlist link, an M3U from the playlists
// folder or a typed track list, preview the matches against Beets, then Save Playlist or Save &
// Download Missing. The form stays filled across tab switches (the tab panel stays mounted).
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import LinearProgress from '@mui/material/LinearProgress';
import TextField from '@mui/material/TextField';
import { useMemo, useState } from 'react';
import { apiErrorBody, createPlaylist, parsePlaylist } from '../../api/client';
import type { PlaylistEntry, PlaylistParseResponse, PlaylistSource } from '../../api/types';
import { RecordRing } from '../../components/RecordRing';
import { errorMessage } from '../../lib/errors';
import { ConfirmDialog, type PlaylistJobs } from './PlaylistJobs';
import { AvailableTrackRow, MissingTrackRow, TrackList, allTracksFromResult } from './PlaylistTracks';
import {
  DOWNLOAD_METHOD_OPTIONS,
  MixtapeSleeve,
  SOURCE_OPTIONS,
  hostMatches,
  platformHost,
  platformLabel,
  playlistStatusMessage,
  playlistStatusSeverity,
  trackKey,
  type Notice,
} from './playlistShared';

const sampleTrackList = `Pink Floyd - Breathe
Radiohead - Creep
The Beatles - Come Together`;

export function AddPlaylist({
  playlists,
  jobs,
  onSaved,
}: {
  /** The saved playlists: the Local M3U picker lists them. */
  playlists: PlaylistEntry[];
  jobs: PlaylistJobs;
  /** A playlist was saved (and maybe its download started): open it. */
  onSaved: (name: string, notice: Notice) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [name, setName] = useState('');
  const [source, setSource] = useState<PlaylistSource>('url');
  const [url, setUrl] = useState('');
  const [trackText, setTrackText] = useState('');
  const [parsing, setParsing] = useState(false);
  const [parseError, setParseError] = useState('');
  const [preview, setPreview] = useState<PlaylistParseResponse | null>(null);
  const [previewGroup, setPreviewGroup] = useState<'available' | 'missing'>('available');
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState('');
  const [method, setMethod] = useState('auto');
  const [confirmDownload, setConfirmDownload] = useState(false);

  const detected = platformLabel(url);
  const content = source === 'url' ? url.trim() : trackText.trim();
  const matched = preview?.matched ?? [];
  const missing = preview?.missing ?? [];
  const allTracks = useMemo(() => allTracksFromResult(preview), [preview]);
  const canSave = Boolean(name.trim() && allTracks.length && !saving && !jobs.downloadRunning);

  const resetPreview = () => {
    setPreview(null);
    setSaveError('');
  };

  const handleParse = async () => {
    if (!content) {
      setParseError(source === 'url' ? 'Paste a playlist URL first.' : 'Paste at least one track first.');
      return;
    }
    setParsing(true);
    setParseError('');
    resetPreview();
    try {
      const result = await parsePlaylist(source, content);
      setPreview(result);
      setPreviewGroup('available');
      if (!name.trim() && source === 'url') {
        setName(detected.label === 'Paste a URL' || detected.label === 'URL' ? 'Playlist' : `${detected.label} Playlist`);
      }
    } catch (err) {
      setParseError(`The matches could not be previewed: ${errorMessage(err)}. Check the link or track list and try again.`);
    } finally {
      setParsing(false);
    }
  };

  const handleSave = async (download: boolean) => {
    if (!canSave) return;
    const playlistName = name.trim();
    setSaving(true);
    setSaveError('');
    setConfirmDownload(false);
    try {
      const result = await createPlaylist(playlistName, matched, allTracks, missing, source, content);
      let notice: Notice = { severity: playlistStatusSeverity(result), message: playlistStatusMessage(result) };
      if (download && missing.length) {
        const started = await jobs.startDownload({ name: playlistName, tracks: missing, allTracks, method });
        notice = started
          ? { severity: 'info', message: `${playlistStatusMessage(result)}. Downloading ${missing.length.toLocaleString()} missing track(s).` }
          : { severity: 'warning', message: `${playlistStatusMessage(result)}. The download of the missing tracks did not start; see the error above and use Download Missing to try again.` };
      }
      setName('');
      setUrl('');
      setTrackText('');
      setPreview(null);
      setExpanded(false);
      onSaved(playlistName, notice);
    } catch (err) {
      setSaveError(apiErrorBody(err)?.error_code === 'no_tracks'
        ? 'Nothing was saved: this playlist has no tracks. Add or paste at least one track, then save again.'
        : `The playlist was not saved: ${errorMessage(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const ignoreMissing = (removeKey: string) => {
    setPreview((current) => {
      if (!current) return current;
      const nextMissing = (current.missing ?? []).filter((item) => trackKey(item) !== removeKey);
      const nextTracks = (current.tracks ?? []).filter((item) => trackKey(item) !== removeKey);
      return { ...current, tracks: nextTracks, missing: nextMissing, total: nextTracks.length || ((current.matched?.length ?? 0) + nextMissing.length) };
    });
  };

  return (
    <section aria-label="Add or import playlist" className="grid grid-cols-[5rem_minmax(0,1fr)] gap-4 sm:grid-cols-[8rem_minmax(0,1fr)] md:gap-6">
      {/* The J-card takes the playlist's name as it is typed. */}
      <MixtapeSleeve name={name} className="w-full self-start" />
      <div className="min-w-0">
        <button
          type="button"
          className="flex w-full flex-wrap items-baseline justify-between gap-x-4 gap-y-1 rounded-sm border-b border-graphite-800 pb-2 text-left focus-visible:ring-2 focus-visible:ring-brass-300"
          aria-expanded={expanded}
          aria-label={expanded ? 'Hide Add or Import Playlist' : 'Show Add or Import Playlist'}
          onClick={() => setExpanded((value) => !value)}
        >
          <span className="flex min-w-0 flex-wrap items-baseline gap-x-3">
            <span className="ops-section-title">Add or import playlist</span>
            <span className="text-sm text-brass-300 underline underline-offset-4">{expanded ? 'Hide' : 'Show'}</span>
          </span>
          <span className="flex min-w-0 flex-wrap items-baseline justify-end gap-x-3 text-xs text-muted">
            {preview ? (
              <>
                <span>{matched.length} matched</span>
                <span>{missing.length} missing</span>
              </>
            ) : null}
            {parsing ? (
              <span className="inline-flex items-center gap-1.5">
                <RecordRing spinning className="size-4" />
                <span className="liner-label">Matching</span>
              </span>
            ) : null}
          </span>
        </button>

        {!expanded ? (
          <p className="mt-3 max-w-[60ch] text-sm text-zinc-300">
            Paste a playlist link, pick an M3U from the playlists folder, or type one track per line. Preview the matches against Beets, then save it or save it and download what is missing.
          </p>
        ) : (
          <div className="mt-3 space-y-4">
            <div className="grid gap-3 md:grid-cols-[minmax(0,1fr)_13rem]">
              <label className="flex min-w-0 flex-col gap-1 text-sm text-zinc-300">
                Playlist name
                <input className="ops-field w-full min-w-0" value={name} onChange={(event) => setName(event.target.value)} placeholder="My Playlist" />
              </label>
              <label className="flex min-w-0 flex-col gap-1 text-sm text-zinc-300">
                Source
                <select
                  className="ops-field w-full min-w-0"
                  value={source}
                  onChange={(event) => {
                    setSource(event.target.value as PlaylistSource);
                    setParseError('');
                    resetPreview();
                  }}
                >
                  {SOURCE_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                </select>
              </label>
            </div>

            {source === 'url' ? (
              <div className="space-y-2">
                <div className="grid gap-2 md:grid-cols-[minmax(0,1fr)_9rem]">
                  <label className="flex min-w-0 flex-col gap-1 text-sm text-zinc-300">
                    Playlist URL
                    <input
                      className="ops-field w-full min-w-0"
                      value={url}
                      onChange={(event) => {
                        setUrl(event.target.value);
                        resetPreview();
                      }}
                      placeholder="https://music.youtube.com/playlist?list=… or https://open.spotify.com/playlist/…"
                    />
                  </label>
                  <div className={`flex h-10 items-center justify-center self-end rounded border px-3 text-sm font-semibold ${detected.tone}`}>
                    {detected.label}
                  </div>
                </div>
                {hostMatches(platformHost(url), 'spotify.com') ? (
                  <p className="text-xs text-muted">Spotify uses configured API credentials when available; public playlist fallback is handled by yt-dlp.</p>
                ) : null}
                <p className="text-xs text-muted">URL parsing uses the existing backend yt-dlp flow for supported playlist providers.</p>
              </div>
            ) : source === 'local_m3u' ? (
              <label className="flex min-w-0 flex-col gap-1 text-sm text-zinc-300">
                Local M3U playlist
                <select
                  className="ops-field w-full min-w-0"
                  value={trackText}
                  onChange={(event) => {
                    setTrackText(event.target.value);
                    resetPreview();
                    if (!name.trim()) setName(event.target.value);
                  }}
                >
                  <option value="">Select a playlist from the configured folder</option>
                  {playlists.map((playlist) => <option key={playlist.name} value={playlist.name}>{playlist.name}</option>)}
                </select>
              </label>
            ) : (
              <TextField
                label="Track list"
                value={trackText}
                onChange={(event) => {
                  setTrackText(event.target.value);
                  resetPreview();
                }}
                placeholder={sampleTrackList}
                fullWidth
                multiline
                minRows={8}
                spellCheck={false}
              />
            )}

            <div className="flex flex-wrap items-center gap-2">
              <Button variant="outlined" onClick={() => void handleParse()} disabled={parsing || !content}>
                {parsing ? 'Previewing…' : 'Preview Matches'}
              </Button>
              {preview ? (
                <span className="flex flex-wrap gap-x-3 text-sm text-zinc-400">
                  <span>{matched.length} matched</span>
                  <span>{missing.length} missing</span>
                  <span>{preview.total} total</span>
                </span>
              ) : null}
            </div>
            {parsing ? <LinearProgress sx={{ borderRadius: 1 }} /> : null}
            {parseError ? <Alert severity="error">{parseError}</Alert> : null}

            {preview ? (
              <div className="space-y-3">
                <div role="group" aria-label="Preview by state" className="crate-tabs flex flex-wrap gap-1">
                  {([['available', 'Available', matched.length], ['missing', 'Missing', missing.length]] as const).map(([id, label, count]) => (
                    <button
                      key={id}
                      type="button"
                      className="crate-tab min-h-9 px-3 text-xs transition-colors"
                      aria-pressed={previewGroup === id}
                      onClick={() => setPreviewGroup(id)}
                    >
                      {label} <span className="tabular-nums">{count}</span>
                    </button>
                  ))}
                </div>
                {previewGroup === 'available' ? (
                  <TrackList title="Available in Beets" tone="text-success" empty={!matched.length}>
                    {matched.length ? (
                      <div className="divide-y divide-graphite-800">
                        {matched.map((track, idx) => <AvailableTrackRow key={`preview:${idx}:${track.id}`} track={track} actions={[]} disabled />)}
                      </div>
                    ) : 'No matches found.'}
                  </TrackList>
                ) : (
                  <TrackList title="Missing from Beets" tone="text-danger-text" empty={!missing.length}>
                    {missing.length ? (
                      <div className="divide-y divide-graphite-800">
                        {missing.map((track, idx) => {
                          const rowKey = `${idx}:${trackKey(track)}`;
                          return (
                            <MissingTrackRow
                              key={rowKey}
                              track={track}
                              rowKey={rowKey}
                              actions={[{ label: 'Ignore', onClick: () => ignoreMissing(trackKey(track)) }]}
                              disabled={saving}
                            />
                          );
                        })}
                      </div>
                    ) : <span className="text-success">Every track is already in Beets.</span>}
                  </TrackList>
                )}

                <div className="flex flex-wrap items-end gap-2 border-t border-graphite-800 pt-3">
                  <Button variant="contained" onClick={() => void handleSave(false)} disabled={!canSave}>
                    {saving ? 'Saving…' : 'Save Playlist'}
                  </Button>
                  <Button variant="outlined" onClick={() => setConfirmDownload(true)} disabled={!canSave || !missing.length}>
                    Save &amp; Download Missing
                  </Button>
                  <label className="flex min-w-0 flex-col gap-1 text-sm text-zinc-300">
                    Download Source
                    <select className="ops-field w-full min-w-0" value={method} onChange={(event) => setMethod(event.target.value)}>
                      {DOWNLOAD_METHOD_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                    </select>
                  </label>
                </div>
                {!name.trim() ? <p className="text-xs text-muted">Name the playlist to save it.</p> : null}
                {jobs.downloadRunning ? <p className="text-xs text-info">A playlist download is running. Save when it finishes.</p> : null}
                {saveError ? <Alert severity="error">{saveError}</Alert> : null}
              </div>
            ) : null}
          </div>
        )}
      </div>

      <ConfirmDialog
        open={confirmDownload}
        title="Save and download the missing tracks?"
        body={`${name.trim() || 'The playlist'} is saved, then ${missing.length.toLocaleString()} missing track(s) are searched for and downloaded, imported into Beets, and the playlist is rebuilt from library matches.`}
        confirmLabel="Save & Download Missing"
        busy={saving}
        onClose={() => setConfirmDownload(false)}
        onConfirm={() => void handleSave(true)}
      />
    </section>
  );
}
