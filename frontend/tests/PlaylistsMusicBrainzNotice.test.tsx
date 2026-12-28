import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderPlaylists } from './playlistPanelHarness';
import { getPlaylistDetails, getPlaylists, getPlaylistSuggestions, getPlaylistSyncStatus } from '../src/api/client';
import { MUSICBRAINZ_UNAVAILABLE_TEXT } from '../src/components/MusicBrainzUnavailableNotice';

vi.mock('../src/api/client', async (importActual) => {
  const pending = () => vi.fn(() => new Promise(() => undefined));
  return {
    apiErrorBody: (await importActual<typeof import('../src/api/client')>()).apiErrorBody,
    applySafePlaylistSuggestions: pending(),
    applyPlaylistTrackAction: pending(),
    cleanupPlaylistQuality: pending(),
    createPlaylist: pending(),
    deletePlaylist: pending(),
    getJob: pending(),
    getPlaylistDetails: vi.fn(),
    getPlaylistDownloadStatus: pending(),
    getPlaylistRows: pending(),
    getPlaylistSyncStatus: vi.fn(),
    getPlaylists: vi.fn(),
    getPlaylistSuggestions: vi.fn(),
    parsePlaylist: pending(),
    placePlaylistQuality: pending(),
    resolvePlaylistTrack: pending(),
    runPlaylistPipelineAction: pending(),
    startPlaylistDownload: pending(),
    syncPlaylists: pending(),
  };
});

const missingTrack = { artist: 'Artist', title: 'Song', status: 'missing' };

describe('Playlists MusicBrainz outage notice (#252 NF-4, QA-3/QA-4)', () => {
  afterEach(() => { vi.clearAllMocks(); cleanup(); });
  beforeEach(() => { vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false }); });

  it('shows the notice after suggestions and clears it when a playlist is viewed again', async () => {
    vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists: [{ name: 'P1', tracks: 1, missing: 1, has_m3u: true }] } as never);
    vi.mocked(getPlaylistDetails).mockResolvedValue({
      ok: true, name: 'P1', m3u: '/playlists/P1.m3u', total: 1, matched: [], missing: [missingTrack], tracks_loaded: true,
    } as never);
    vi.mocked(getPlaylistSuggestions).mockResolvedValue({
      ok: true, name: 'P1', total_missing: 1, safe_count: 0, rows: [], musicbrainz_unavailable: true,
    });

    renderPlaylists();
    const view = async () => {
      fireEvent.click(await screen.findByRole('button', { name: /^Actions/ }));
      fireEvent.click(await screen.findByRole('menuitem', { name: 'View Tracks' }));
      await waitFor(() => expect(getPlaylistDetails).toHaveBeenCalled());
    };
    await view();
    fireEvent.click(await screen.findByRole('button', { name: 'Review Fixes' }));
    const notice = await screen.findByText(MUSICBRAINZ_UNAVAILABLE_TEXT);
    expect(notice.closest('[role="status"]')).toBeTruthy();

    vi.mocked(getPlaylistDetails).mockClear();
    fireEvent.click(screen.getByRole('button', { name: 'All saved playlists' }));
    await view();
    await waitFor(() => expect(screen.queryByText(MUSICBRAINZ_UNAVAILABLE_TEXT)).toBeNull());
  });

  it('passes acoustid_status to the notice; not_attempted adds no AcoustID warning (#356)', async () => {
    vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists: [{ name: 'P1', tracks: 1, missing: 1, has_m3u: true }] } as never);
    vi.mocked(getPlaylistDetails).mockResolvedValue({
      ok: true, name: 'P1', m3u: '/playlists/P1.m3u', total: 1, matched: [], missing: [missingTrack], tracks_loaded: true,
    } as never);
    vi.mocked(getPlaylistSuggestions).mockResolvedValue({
      ok: true, name: 'P1', total_missing: 1, safe_count: 0, rows: [], musicbrainz_unavailable: true, acoustid_status: 'not_attempted',
    });
    renderPlaylists('P1');
    fireEvent.click(await screen.findByRole('button', { name: 'Review Fixes' }));
    await screen.findByText(MUSICBRAINZ_UNAVAILABLE_TEXT);
    expect(screen.queryByText(/fingerprints were not checked/)).toBeNull();
  });

  it('shows the AcoustID warning when the suggestions report a failing acoustid_status', async () => {
    vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists: [{ name: 'P1', tracks: 1, missing: 1, has_m3u: true }] } as never);
    vi.mocked(getPlaylistDetails).mockResolvedValue({
      ok: true, name: 'P1', m3u: '/playlists/P1.m3u', total: 1, matched: [], missing: [missingTrack], tracks_loaded: true,
    } as never);
    vi.mocked(getPlaylistSuggestions).mockResolvedValue({
      ok: true, name: 'P1', total_missing: 1, safe_count: 0, rows: [], musicbrainz_unavailable: false, acoustid_status: 'auth_failed',
    });
    renderPlaylists('P1');
    fireEvent.click(await screen.findByRole('button', { name: 'Review Fixes' }));
    expect(await screen.findByText(/AcoustID rejected the API key/)).toBeTruthy();
    expect(screen.queryByText(MUSICBRAINZ_UNAVAILABLE_TEXT)).toBeNull();
  });
});