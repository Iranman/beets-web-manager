// Workbench > Playlists: one playlist's track rows, shared by the open playlist and the preview.
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import TextField from '@mui/material/TextField';
import type { ReactNode } from 'react';
import type {
  PlaylistMatchedTrack,
  PlaylistParseResponse,
  PlaylistSuggestionRow,
  PlaylistTrack,
  PlaylistTrackSuggestion,
} from '../../api/types';
import { fingerprintNotCheckedLabel } from '../../components/MusicBrainzUnavailableNotice';
import {
  ActionMenu,
  canonicalNote,
  durationLabel,
  isPendingPlexTrack,
  matchedAsTracks,
  qualityColor,
  statusLabel,
  trackKey,
  type MenuAction,
} from './playlistShared';

export type ResolveDraft = {
  key: string;
  track: PlaylistTrack;
  artist: string;
  title: string;
};

function queryLabel(track: PlaylistMatchedTrack): string {
  const artist = track.query_artist || track.artist || '';
  const title = track.query_title || track.title || '';
  return [artist, title].filter(Boolean).join(' - ');
}

function scoreLabel(score: number | undefined): string {
  if (score === undefined || Number.isNaN(score)) return '';
  const pct = score <= 1 ? score * 100 : score;
  return `${Math.round(pct)}%`;
}

function suggestionLabel(suggestion: PlaylistTrackSuggestion): string {
  const confidence = scoreLabel(suggestion.confidence);
  const source = suggestion.source === 'beets-title' ? 'beets' : suggestion.source;
  return `${suggestion.artist ? `${suggestion.artist} - ` : ''}${suggestion.title}${confidence ? ` · ${confidence}` : ''} · ${source}`;
}

function identityEvidenceLabel(track: PlaylistTrack): string {
  const parts: string[] = [];
  const identity = (track.identity_status || '').toString().toLowerCase();
  if (identity === 'verified') parts.push('Audio identity: Verified');
  else if (identity === 'conflict') parts.push('Audio identity: Conflict');
  else if (identity === 'review_required') parts.push('Audio identity: Review required');

  const fingerprint = (track.fingerprint_status || '').toString().toLowerCase();
  if (fingerprint === 'matched') parts.push('Fingerprint: Matched');
  else if (fingerprint === 'no_result') parts.push('Fingerprint: No result');
  else if (fingerprint === 'failed') parts.push('Fingerprint: Failed');
  else if (fingerprintNotCheckedLabel(fingerprint)) parts.push(`Fingerprint: ${fingerprintNotCheckedLabel(fingerprint)}`);

  if (typeof track.acoustid_score === 'number' && track.acoustid_score > 0) {
    parts.push(`AcoustID: ${track.acoustid_score.toFixed(2)}`);
  } else if (fingerprintNotCheckedLabel(track.acoustid_status)) {
    if (!fingerprintNotCheckedLabel(fingerprint)) parts.push(`AcoustID: ${fingerprintNotCheckedLabel(track.acoustid_status)}`);
  } else if (track.acoustid_status) {
    parts.push(`AcoustID: ${statusLabel(track.acoustid_status)}`);
  }
  if (track.identity_mb_trackid || track.mb_trackid) parts.push('Recording: MusicBrainz ID');
  if (track.identity_mb_releasegroupid || track.mb_releasegroupid) parts.push('Release group: Resolved');
  return parts.join(' · ');
}

export function suggestionRowsByTrack(rows: PlaylistSuggestionRow[]): Map<string, PlaylistSuggestionRow> {
  const map = new Map<string, PlaylistSuggestionRow>();
  rows.forEach((row) => {
    map.set(trackKey(row.track), row);
  });
  return map;
}

export function allTracksFromResult(result: PlaylistParseResponse | null): PlaylistTrack[] {
  if (!result) return [];
  if (result.tracks?.length) return result.tracks;
  return [...matchedAsTracks(result.matched ?? []), ...(result.missing ?? [])];
}

const trackName = (track: PlaylistTrack | PlaylistMatchedTrack) => [track.artist, track.title].filter(Boolean).join(' - ');
const menuName = (track: PlaylistTrack | PlaylistMatchedTrack) => `Actions for ${[track.artist, track.title].filter(Boolean).join(' – ') || 'track'}`;

export function TrackList({ title, tone, empty, children }: { title: string; tone: string; empty: boolean; children: ReactNode }) {
  return (
    <div className="min-h-0">
      <div className={`mb-2 text-xs font-semibold ${tone}`}>{title}</div>
      <div className="max-h-80 overflow-auto border-y border-graphite-800">
        {empty ? <div className="px-4 py-5 text-sm text-muted">{children}</div> : children}
      </div>
    </div>
  );
}

export function AvailableTrackRow({ track, actions, disabled }: { track: PlaylistMatchedTrack; actions: MenuAction[]; disabled: boolean }) {
  return (
    <div className="px-2.5 py-1.5 text-sm">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="truncate font-medium text-zinc-200">{track.artist} - {track.title}</div>
          <div className="truncate text-xs text-muted">
            {queryLabel(track)}
            {track.album ? ` · ${track.album}` : ''}
          </div>
          {canonicalNote(track) ? <div className="truncate text-xs text-info">{canonicalNote(track)}</div> : null}
          <div className="mt-1 flex flex-wrap gap-1 text-xs text-muted">
            {track.pipeline_status ? <Chip label={statusLabel(track.pipeline_status)} size="small" variant="outlined" /> : null}
            {track.quality ? (
              <Chip
                label={track.quality_flags?.length ? `${track.quality}: ${track.quality_flags.join(', ')}` : track.quality}
                size="small"
                color={qualityColor(track.quality)}
                variant="outlined"
              />
            ) : null}
            {track.source ? <Chip label={track.source} size="small" variant="outlined" /> : null}
            {durationLabel(track.length) ? <Chip label={durationLabel(track.length)} size="small" variant="outlined" /> : null}
            {track.format ? <Chip label={track.format} size="small" variant="outlined" /> : null}
          </div>
        </div>
        <div className="flex shrink-0 flex-col items-end gap-1">
          {track.score !== undefined ? <Chip label={scoreLabel(track.score)} size="small" variant="outlined" /> : null}
          <ActionMenu triggerAriaLabel={menuName(track)} actions={actions} disabled={disabled} />
        </div>
      </div>
    </div>
  );
}

export function MissingTrackRow({
  track,
  rowKey,
  actions,
  disabled,
  suggestionRow,
  resolveDraft,
  resolving,
  onDraft,
  onSaveResolve,
  onCancelResolve,
}: {
  track: PlaylistTrack;
  rowKey: string;
  actions: MenuAction[];
  disabled: boolean;
  suggestionRow?: PlaylistSuggestionRow;
  resolveDraft?: ResolveDraft | null;
  /** The key of the row whose resolve is saving, or ''. */
  resolving?: string;
  onDraft?: (draft: ResolveDraft | null) => void;
  onSaveResolve?: () => void;
  onCancelResolve?: () => void;
}) {
  const editing = resolveDraft?.key === rowKey;
  const problem = track.plex_issue || track.reason || track.failure_reason || track.pipeline_message;
  return (
    <div className="px-2.5 py-1.5 text-sm text-zinc-300">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <div className="truncate">{trackName(track) || '(untitled)'}</div>
          {canonicalNote(track) ? <div className="mt-0.5 truncate text-xs text-info">{canonicalNote(track)}</div> : null}
          {(track.local_path || track.path) ? <div className="mt-0.5 truncate text-xs text-muted">{track.local_path || track.path}</div> : null}
          {track.translated_plex_path ? <div className="mt-0.5 truncate text-xs text-muted">Plex path: {track.translated_plex_path}</div> : null}
          <div className="mt-1 flex flex-wrap gap-1">
            {track.pipeline_status ? <Chip label={statusLabel(track.pipeline_status)} size="small" variant="outlined" /> : null}
            {track.pipeline_source ? <Chip label={track.pipeline_source} size="small" variant="outlined" /> : null}
          </div>
          {problem ? <div className={`mt-1 text-xs ${isPendingPlexTrack(track) ? 'text-warning' : 'text-danger-text'}`}>{problem}</div> : null}
          {identityEvidenceLabel(track) ? <div className="mt-1 text-xs text-muted">{identityEvidenceLabel(track)}</div> : null}
          {suggestionRow?.suggestions?.length && !editing && onDraft ? (
            <div className="mt-2 flex flex-wrap gap-1.5">
              {suggestionRow.suggestions.slice(0, 3).map((suggestion, idx) => (
                <button
                  key={`${suggestion.source}-${suggestion.artist}-${suggestion.title}-${idx}`}
                  type="button"
                  className={`max-w-full min-h-8 truncate rounded border px-2 py-1 text-left text-xs hover:border-brass-400 active:bg-graphite-800 disabled:cursor-not-allowed disabled:opacity-60 ${
                    suggestion.safe ? 'border-success/60 text-success' : 'border-graphite-700 bg-graphite-950 text-zinc-300'
                  }`}
                  title={suggestion.reason}
                  onClick={() => onDraft({ key: rowKey, track, artist: suggestion.artist || '', title: suggestion.title || '' })}
                  disabled={disabled || Boolean(resolving)}
                >
                  {suggestion.safe ? 'safe · ' : ''}{suggestionLabel(suggestion)}
                </button>
              ))}
            </div>
          ) : null}
          {editing && resolveDraft && onDraft ? (
            <div className="mt-2 grid gap-2 sm:grid-cols-[minmax(0,0.8fr)_minmax(0,1.2fr)]">
              <TextField label="Artist" value={resolveDraft.artist} onChange={(event) => onDraft({ ...resolveDraft, artist: event.target.value })} size="small" fullWidth />
              <TextField label="Title" value={resolveDraft.title} onChange={(event) => onDraft({ ...resolveDraft, title: event.target.value })} size="small" fullWidth />
            </div>
          ) : null}
        </div>
        <div className="flex shrink-0 flex-wrap justify-end gap-1">
          {editing ? (
            <>
              <Button variant="contained" size="small" onClick={onSaveResolve} disabled={Boolean(resolving)}>
                {resolving === rowKey ? 'Saving…' : 'Save'}
              </Button>
              <Button variant="outlined" size="small" onClick={onCancelResolve} disabled={Boolean(resolving)}>
                Cancel
              </Button>
            </>
          ) : (
            <ActionMenu triggerAriaLabel={menuName(track)} actions={actions} disabled={disabled || Boolean(resolving)} />
          )}
        </div>
      </div>
    </div>
  );
}

export function RemovedTrackRow({ track, actions, disabled }: { track: PlaylistTrack; actions: MenuAction[]; disabled: boolean }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5 text-sm">
      <div className="min-w-0">
        <div className="truncate text-zinc-200">{trackName(track)}</div>
        <div className="text-xs text-muted">
          {statusLabel(track.pipeline_status || 'removed')}
          {track.failure_reason ? ` · ${track.failure_reason}` : ''}
        </div>
      </div>
      <ActionMenu triggerAriaLabel={menuName(track)} actions={actions} disabled={disabled} />
    </div>
  );
}
