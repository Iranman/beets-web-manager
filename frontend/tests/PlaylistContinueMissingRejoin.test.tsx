// #1006 QA B1: a job rejoined after reload continues its own playlist (the status playlist_name).
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getPlaylistDetails, getPlaylistDownloadStatus, getPlaylists, getPlaylistSyncStatus, startPlaylistDownload } from '../src/api/client';
import { renderPlaylists } from './playlistPanelHarness';

vi.mock('../src/api/client', async (importActual) => {
  const pending = () => vi.fn(() => new Promise(() => undefined));
  return {
    apiErrorBody: (await importActual<typeof import('../src/api/client')>()).apiErrorBody,
    applySafePlaylistSuggestions: pending(), applyPlaylistTrackAction: pending(), cleanupPlaylistQuality: pending(),
    createPlaylist: vi.fn(), deletePlaylist: pending(), getJob: pending(), getPlaylistDetails: vi.fn(),
    getPlaylistDownloadStatus: vi.fn(), getPlaylistRows: pending(), getPlaylistSyncStatus: vi.fn(), getPlaylists: vi.fn(),
    getPlaylistSuggestions: pending(), parsePlaylist: vi.fn(), placePlaylistQuality: pending(), resolvePlaylistTrack: pending(),
    runPlaylistPipelineAction: vi.fn(), startPlaylistDownload: vi.fn(), syncPlaylists: pending(),
  };
});
const entry = (name: string) => ({ name, tracks: 2, available: 1, missing: 1, has_m3u: true });
describe('QA: rejoined job after reload, other playlist open', () => {
  afterEach(() => { vi.clearAllMocks(); cleanup(); localStorage.clear(); });
  it('Continue Missing posts the job playlist, not the open one', async () => {
    localStorage.setItem('beets-playlist-download-last-job-id', 'dl-a');
    vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists: [entry('Mix A'), entry('Mix B')] } as never);
    vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false });
    vi.mocked(getPlaylistDetails).mockImplementation(async (name: string) => ({ ok: true, name, available: 1, missing_count: 1 }) as never);
    vi.mocked(startPlaylistDownload).mockResolvedValue({ ok: true, job_id: 'dl-x' } as never);
    const aMissing = [{ artist: 'A', title: 'Want' }];
    vi.mocked(getPlaylistDownloadStatus).mockResolvedValue({ ok: true, status: 'done', playlist_name: 'Mix A', playlist_id: 'pl-a',
      missing: aMissing, tracks: [{ artist: 'A', title: 'Have' }, ...aMissing] } as never);
    renderPlaylists('Mix B');
    fireEvent.click(await screen.findByRole('button', { name: 'Continue Missing' }));
    await waitFor(() => expect(startPlaylistDownload).toHaveBeenCalledTimes(1));
    expect(startPlaylistDownload).toHaveBeenCalledWith(expect.objectContaining({ name: 'Mix A' }));
  });
});

describe('rejoined job with no playlist name', () => {
  afterEach(() => { vi.clearAllMocks(); cleanup(); localStorage.clear(); });
  it('hides Continue Missing rather than guessing the open playlist', async () => {
    localStorage.setItem('beets-playlist-download-last-job-id', 'dl-old');
    vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists: [entry('Mix B')] } as never);
    vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false });
    vi.mocked(getPlaylistDetails).mockImplementation(async (name: string) => ({ ok: true, name }) as never);
    vi.mocked(getPlaylistDownloadStatus).mockResolvedValue({ ok: true, status: 'done', missing: [{ artist: 'A', title: 'Want' }] } as never);
    renderPlaylists('Mix B');
    await waitFor(() => expect(getPlaylistDownloadStatus).toHaveBeenCalledWith('dl-old'));
    await screen.findByRole('button', { name: 'Run Pipeline' });
    expect(screen.queryByRole('button', { name: 'Continue Missing' })).toBeNull();
    expect(startPlaylistDownload).not.toHaveBeenCalled();
  });
});
