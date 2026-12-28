import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getPlaylistDetails, getPlaylistRows, getPlaylists, getPlaylistSyncStatus } from '../src/api/client';
import { EngineOfflineContext } from '../src/components/EngineOfflineBanner';
import { PlaylistsPanel } from '../src/features/playlists/PlaylistsPanel';
import { renderPlaylists } from './playlistPanelHarness';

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
    getPlaylistRows: vi.fn(),
    getPlaylistSyncStatus: vi.fn(),
    getPlaylists: vi.fn(),
    getPlaylistSuggestions: pending(),
    parsePlaylist: pending(),
    placePlaylistQuality: pending(),
    resolvePlaylistTrack: pending(),
    runPlaylistPipelineAction: pending(),
    startPlaylistDownload: pending(),
    syncPlaylists: pending(),
  };
});

const PLAYLIST = { name: 'Late Night Drive', tracks: 10, available: 8, missing: 2, has_m3u: true, quality_review: 1 };

// The pipeline and repair actions keep their safety gates (PR #712) in their one home.
describe('playlist actions keep their gates', () => {
  afterEach(() => { vi.clearAllMocks(); cleanup(); localStorage.clear(); });

  it('Run Pipeline and Sync All to Plex are disabled while the engine is offline', async () => {
    vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists: [PLAYLIST] } as never);
    vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false });
    vi.mocked(getPlaylistDetails).mockResolvedValue({ ok: true, name: PLAYLIST.name, available: 8, missing_count: 2 } as never);
    render(
      <EngineOfflineContext.Provider value>
        <MemoryRouter><PlaylistsPanel selected="Late Night Drive" onSelect={() => undefined} /></MemoryRouter>
      </EngineOfflineContext.Provider>,
    );
    await waitFor(() => expect(getPlaylistDetails).toHaveBeenCalled());
    expect(screen.getByRole('button', { name: 'Run Pipeline' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('button', { name: 'Sync All to Plex' }).hasAttribute('disabled')).toBe(true);
  });

  it('Repair Review Rows is disabled while that playlist pipeline runs', async () => {
    vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists: [{ ...PLAYLIST, last_pipeline: { status: 'running' } }] } as never);
    vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false });
    vi.mocked(getPlaylistDetails).mockResolvedValue({ ok: true, name: PLAYLIST.name } as never);
    vi.mocked(getPlaylistRows).mockResolvedValue({ ok: true, rows: [{ id: 42, artist: 'A', title: 'Song', quality: 'review' }], has_more: false } as never);
    renderPlaylists('Late Night Drive', 'repair');
    (await screen.findByRole('button', { name: 'Load Available Rows to Find Review Rows' })).click();
    const repair = await screen.findByRole('button', { name: 'Repair Review Rows (1)' });
    expect(repair.hasAttribute('disabled')).toBe(true);
  });
});
