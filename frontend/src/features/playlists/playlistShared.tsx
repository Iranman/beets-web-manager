// Helpers for the one home of playlist work: Workbench > Playlists (make, match,
// download, import, run the pipeline, repair review rows and sync to Plex).
import Button from '@mui/material/Button';
import Menu from '@mui/material/Menu';
import MenuItem from '@mui/material/MenuItem';
import { useCallback, useEffect, useId, useState } from 'react';
import { getPlaylists } from '../../api/client';
import type {
  PlaylistCreateResponse,
  PlaylistDetailResponse,
  PlaylistEntry,
  PlaylistMatchedTrack,
  PlaylistSource,
  PlaylistTrack,
} from '../../api/types';
import { errorMessage } from '../../lib/errors';

export type Notice = {
  severity: 'info' | 'success' | 'warning' | 'error';
  message: string;
};

export type MenuAction = {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  danger?: boolean;
};

export type PlaylistPipelineAction =
  | 'sync-sources'
  | 'download-missing'
  | 'import-downloaded'
  | 'sync-plex'
  | 'reconcile-state'
  | 'run-full'
  | 'resume'
  | 'pause'
  | 'stop'
  | 'clear';

export const PLAYLIST_HIDDEN_POLL_MS = 15_000;
/** One page of playlist rows, for every row list on the tab. */
export const PLAYLIST_ROW_PAGE_SIZE = 100;

/** Where the playlist tab lives; `playlist` opens one saved playlist. */
export function playlistsPath(playlistName = ''): string {
  return `/import?tab=playlists${playlistName ? `&playlist=${encodeURIComponent(playlistName)}` : ''}`;
}

export const SOURCE_OPTIONS: Array<{ value: PlaylistSource; label: string }> = [
  { value: 'url', label: 'Playlist URL' },
  { value: 'local_m3u', label: 'Local M3U' },
  { value: 'text', label: 'Track list' },
];

export const DOWNLOAD_METHOD_OPTIONS = [
  { value: 'auto', label: 'Auto' },
  { value: 'slskd', label: 'SLSKD' },
  { value: 'spotiflac', label: 'SpotiFLAC' },
  { value: 'ytdlp', label: 'YouTube' },
  { value: 'soundcloud', label: 'SoundCloud' },
];

/** The saved playlists, loaded once for the whole tab. */
export function useSavedPlaylists() {
  const [playlists, setPlaylists] = useState<PlaylistEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const reload = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const response = await getPlaylists();
      setPlaylists(response.playlists ?? []);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => {
    void reload();
  }, [reload]);
  return { playlists, loading, error, reload };
}

// SEC-002 CodeQL repository-wide closure finding (alerts #4-#8,
// js/incomplete-url-substring-sanitization): platformLabel() only ever
// returns fixed literal label/tone strings (never derived from `value`
// itself), rendered as plain React text/className -- so this was a
// false positive for security purposes (substring matching here can
// only mislabel a badge, it never drives injection or a trust/
// navigation decision; the actual playlist URL is validated server-side
// by the existing backend yt-dlp flow). Fixed anyway to use real
// hostname parsing, matching the mission's stated preference for strict
// parsing over substring matching and closing the false-match edge case
// (e.g. "https://evil.example/spotify.com" previously matched Spotify).
export function platformHost(value: string): string {
  const trimmed = value.trim();
  if (!trimmed) return '';
  for (const candidate of [trimmed, `https://${trimmed}`]) {
    try {
      return new URL(candidate).hostname.toLowerCase();
    } catch {
      // try the next candidate
    }
  }
  return '';
}

export function hostMatches(host: string, domain: string): boolean {
  return !!host && (host === domain || host.endsWith(`.${domain}`));
}

export function platformLabel(value: string): { label: string; tone: string } {
  if (!value.trim()) return { label: 'Paste a URL', tone: 'border-graphite-700 text-muted' };
  const host = platformHost(value);
  if (hostMatches(host, 'music.youtube.com') || hostMatches(host, 'youtube.com') || hostMatches(host, 'youtu.be')) {
    return { label: 'YouTube', tone: 'border-graphite-700 text-danger-text' };
  }
  if (hostMatches(host, 'spotify.com')) {
    return { label: 'Spotify', tone: 'border-graphite-700 text-success' };
  }
  if (hostMatches(host, 'soundcloud.com')) {
    return { label: 'SoundCloud', tone: 'border-graphite-700 text-warning' };
  }
  if (hostMatches(host, 'music.apple.com')) {
    return { label: 'Apple Music', tone: 'border-graphite-700 text-danger-text' };
  }
  return { label: 'URL', tone: 'border-graphite-700 text-zinc-300' };
}

// A mixtape J-card: the playlist's name hand-lettered on sleeve paper under two strips of tape colour.
// Authored CSS only (playlists carry no album ids to draw art from); always decorative.
export function MixtapeSleeve({ name, small = false, className = '' }: { name: string; small?: boolean; className?: string }) {
  const label = name.trim() || 'Untitled mix';
  let hash = 0;
  for (const ch of label) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  const initials = label.split(/\s+/).filter(Boolean).slice(0, 2).map((word) => word[0]?.toUpperCase()).join('');
  return (
    <span aria-hidden="true" className={`mixtape sleeve ${small ? 'is-small' : ''} ${className}`} data-tone={hash % 4}>
      <span className="mixtape-title">{small ? initials : label}</span>
    </span>
  );
}

export function playlistPollDelay(ms: number): number {
  return typeof document !== 'undefined' && document.hidden ? Math.max(ms, PLAYLIST_HIDDEN_POLL_MS) : ms;
}

export function playlistStatusMessage(result: PlaylistCreateResponse | null | undefined): string {
  if (!result) return '';
  const tracks = result.tracks_in_m3u ?? 0;
  const desired = result.desired_tracks ?? tracks;
  const missing = result.missing_tracks ?? 0;
  const plex = result.plex ?? {};
  const parts = [`M3U saved with ${tracks.toLocaleString()}${desired > tracks ? ` of ${desired.toLocaleString()}` : ''} track${tracks === 1 ? '' : 's'}`];
  if (missing) parts.push(`${missing.toLocaleString()} still unavailable`);
  const matched = plex.tracks_matched ?? plex.tracks_added ?? 0;
  const pending = plex.pending_plex_count ?? plex.tracks_unmatched ?? 0;
  if (plex.error || plex.status === 'failed') {
    parts.push(plex.error || plex.summary_message || plex.issue_reason || 'Plex sync failed');
    if ((plex.issue_reason || '').toLowerCase().includes('path mapping') && plex.path_mapping_used) {
      parts.push(`Path map ${plex.path_mapping_used}`);
    }
  } else if (plex.created && (plex.status === 'partial_success' || plex.status === 'partial' || pending > 0)) {
    parts.push(`Plex playlist updated with ${matched.toLocaleString()} track${matched === 1 ? '' : 's'}; ${pending.toLocaleString()} pending Plex match${pending === 1 ? '' : 'es'}`);
  } else if (plex.created) {
    const verified = plex.verified_count ?? plex.tracks_added ?? matched;
    parts.push(`Plex synced ${verified.toLocaleString()} track${verified === 1 ? '' : 's'}`);
  } else {
    parts.push('Plex not configured');
  }
  return parts.join(' · ');
}

export function playlistStatusSeverity(result: PlaylistCreateResponse | null | undefined): Notice['severity'] {
  const plex = result?.plex;
  if (!plex) return 'success';
  if (plex.error || plex.status === 'failed') return 'error';
  if (plex.status === 'partial_success' || plex.status === 'partial' || (plex.pending_plex_count ?? plex.tracks_unmatched ?? 0) > 0) return 'warning';
  if (plex.status === 'not_configured' || (!plex.created && !plex.error)) return 'info';
  return 'success';
}

export function canonicalNote(track: PlaylistTrack | PlaylistMatchedTrack): string {
  if (!track.canonicalized) return '';
  const source = [track.source_artist, track.source_title].filter(Boolean).join(' - ');
  const current = [track.artist, track.title].filter(Boolean).join(' - ');
  if (!source || source === current) return '';
  return `corrected from ${source}`;
}

export function durationLabel(seconds: number | undefined): string {
  if (!seconds || Number.isNaN(seconds)) return '';
  const minutes = Math.floor(seconds / 60);
  const rest = Math.round(seconds % 60).toString().padStart(2, '0');
  return `${minutes}:${rest}`;
}

export function qualityColor(quality: string | undefined): 'success' | 'warning' | 'error' | 'default' {
  if (quality === 'bad') return 'error';
  if (quality === 'review') return 'warning';
  if (quality === 'ok') return 'success';
  return 'default';
}

export function statusLabel(status: string): string {
  return status.replace(/_/g, ' ');
}

export function isWaitingImportTrack(track: PlaylistTrack): boolean {
  const status = (track.pipeline_status || '').toString().toLowerCase();
  return Boolean(track.staged_path) || status === 'downloaded' || status === 'waiting_import' || status === 'importing';
}

// The server's group order (_playlist_row_group): a staged download is Waiting Import even
// when an earlier attempt left a failure reason, so a row is never in both tabs.
export function isFailedReviewTrack(track: PlaylistTrack): boolean {
  if (isWaitingImportTrack(track)) return false;
  const status = (track.pipeline_status || '').toString().toLowerCase();
  return status === 'failed' || status === 'source_failed' || status === 'review_required' || Boolean(track.failure_reason);
}

export function isPendingPlexTrack(track: PlaylistTrack): boolean {
  return track.pipeline_status === 'plex_pending' || track.retry_action === 'retry_pending_plex_match';
}

export type TrackGroupId = 'available' | 'missing' | 'waiting' | 'failed' | 'pending_plex' | 'removed';

/** The not-yet-in-Beets rows of one track tab (the server's partition; a row is in one tab only). */
export function missingRowsForGroup(group: TrackGroupId, rows: PlaylistTrack[]): PlaylistTrack[] {
  if (group === 'waiting') return rows.filter(isWaitingImportTrack);
  if (group === 'failed') return rows.filter(isFailedReviewTrack);
  if (group === 'pending_plex') return rows.filter(isPendingPlexTrack);
  return rows.filter((track) => !isWaitingImportTrack(track) && !isFailedReviewTrack(track) && !isPendingPlexTrack(track));
}

export function trackKey(track: PlaylistTrack): string {
  return `${(track.artist || '').toLowerCase()}|${(track.title || '').toLowerCase()}|${track.path || ''}`;
}

export function matchedAsTracks(items: PlaylistMatchedTrack[]): PlaylistTrack[] {
  return items.map((item) => ({
    artist: item.query_artist || item.artist || '',
    title: item.query_title || item.title || '',
    source_artist: item.source_artist,
    source_title: item.source_title,
    canonicalized: item.canonicalized,
    canonical_source: item.canonical_source,
  }));
}

const RESUMABLE_PLAYLIST_STATUSES = new Set(['interrupted', 'paused', 'stopped', 'failed', 'error']);
const DIRECT_RESUME_PLAYLIST_STATUSES = new Set(['interrupted', 'paused', 'stopped']);
const FAILED_RESUME_PLAYLIST_STATUSES = new Set(['failed', 'error']);

export function normalizedPlaylistStatus(value?: string | null): string {
  return String(value || '').trim().toLowerCase();
}

export function playlistHasResumableCheckpoint(
  detail?: Partial<PlaylistDetailResponse> | null,
  playlist?: Partial<PlaylistEntry> | null,
): boolean {
  const checkpointStatus = normalizedPlaylistStatus(detail?.checkpoint_status || playlist?.checkpoint_status);
  const checkpointPhase = normalizedPlaylistStatus(detail?.checkpoint_phase || playlist?.checkpoint_phase);
  const lastPipelineStatus = normalizedPlaylistStatus(detail?.last_pipeline?.status || playlist?.last_pipeline?.status);
  const hasCheckpointEvidence = Boolean(
    detail?.checkpoint_job_id
      || playlist?.checkpoint_job_id
      || detail?.checkpoint_updated_at
      || playlist?.checkpoint_updated_at,
  );
  if (detail?.checkpoint_interrupted || playlist?.checkpoint_interrupted) return true;
  if (RESUMABLE_PLAYLIST_STATUSES.has(checkpointStatus)) return true;
  if (RESUMABLE_PLAYLIST_STATUSES.has(checkpointPhase)) return true;
  if (DIRECT_RESUME_PLAYLIST_STATUSES.has(lastPipelineStatus)) return true;
  return hasCheckpointEvidence && FAILED_RESUME_PLAYLIST_STATUSES.has(lastPipelineStatus);
}

export function ActionMenu({
  label = 'Actions',
  triggerAriaLabel,
  actions,
  disabled,
  color = 'primary',
}: {
  label?: string;
  // Per-row accessible name so screen-reader users can tell otherwise-identical
  // "Actions" triggers apart. Falls back to the visible label when omitted.
  triggerAriaLabel?: string;
  actions: MenuAction[];
  disabled?: boolean;
  color?: 'primary' | 'warning';
}) {
  const [anchorEl, setAnchorEl] = useState<HTMLElement | null>(null);
  const menuId = useId();
  const visibleActions = actions.filter(Boolean);
  if (!visibleActions.length) return null;
  const open = Boolean(anchorEl);
  return (
    <>
      <Button
        variant="outlined"
        size="small"
        color={color}
        disabled={disabled}
        aria-label={triggerAriaLabel}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        onClick={(event) => setAnchorEl(event.currentTarget)}
      >
        {label}
      </Button>
      <Menu
        id={menuId}
        anchorEl={anchorEl}
        open={open}
        onClose={() => setAnchorEl(null)}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
        transformOrigin={{ vertical: 'top', horizontal: 'right' }}
      >
        {visibleActions.map((action, idx) => (
          <MenuItem
            key={`${action.label}:${idx}`}
            disabled={action.disabled}
            sx={action.danger ? { color: 'error.main' } : undefined}
            onClick={() => {
              setAnchorEl(null);
              action.onClick();
            }}
          >
            {action.label}
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
