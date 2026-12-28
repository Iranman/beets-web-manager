// #1006 QA B2: Pause/Stop before the first poll of a new job must not pair the new job's playlist with the old job's tracks.
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getPlaylistDetails, getPlaylistDownloadStatus, getPlaylists, getPlaylistSyncStatus, runPlaylistPipelineAction, startPlaylistDownload } from '../src/api/client';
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
describe('QA edge: pause before first poll, stale A state remains', () => {
  afterEach(() => { vi.clearAllMocks(); cleanup(); localStorage.clear(); });
  it('Continue Missing never posts B with A tracks', async () => {
    localStorage.setItem('beets-playlist-download-last-job-id', 'dl-a');
    vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists: [entry('Mix A'), entry('Mix B')] } as never);
    vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false });
    vi.mocked(getPlaylistDetails).mockImplementation(async (name: string) => ({ ok: true, name, available: 1, missing_count: 1 }) as never);
    vi.mocked(startPlaylistDownload).mockResolvedValue({ ok: true, job_id: 'dl-x' } as never);
    vi.mocked(runPlaylistPipelineAction).mockResolvedValue({ ok: true, job_id: 'dl-b' } as never);
    const aMissing = [{ artist: 'A', title: 'Want' }];
    vi.mocked(getPlaylistDownloadStatus).mockImplementation(async (jid: string) => {
      if (jid === 'dl-b') return new Promise(() => undefined) as never;
      return { ok: true, status: 'done', playlist_name: 'Mix A', missing: aMissing, tracks: aMissing } as never;
    });
    renderPlaylists('Mix B');
    await screen.findByRole('button', { name: 'Continue Missing' });
    fireEvent.click(await screen.findByRole('button', { name: 'Download Missing' }));
    await waitFor(() => expect(getPlaylistDownloadStatus).toHaveBeenCalledWith('dl-b'));
    screen.getAllByRole('button').forEach((b) => b.textContent && /Pause|Stop/.test(b.textContent) && console.log('BTN', b.textContent)); const p = screen.queryAllByRole('button', { name: /^Pause/ })[0] ?? screen.queryAllByRole('button', { name: /^Stop/ })[0]; console.log('PAUSE', !!p); if (p) fireEvent.click(p); await new Promise((r) => setTimeout(r, 300));
    const btn = screen.queryByRole('button', { name: 'Continue Missing' });
    if (btn) {
      fireEvent.click(btn);
      await waitFor(() => expect(startPlaylistDownload).toHaveBeenCalledTimes(1));
      expect(startPlaylistDownload).not.toHaveBeenCalledWith(expect.objectContaining({ name: 'Mix B', tracks: aMissing }));
    }
  }, 20_000);
});
