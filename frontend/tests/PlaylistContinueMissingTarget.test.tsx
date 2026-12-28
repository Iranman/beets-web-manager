import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  createPlaylist,
  getPlaylistDetails,
  getPlaylistDownloadStatus,
  getPlaylists,
  getPlaylistSyncStatus,
  parsePlaylist,
  runPlaylistPipelineAction,
  startPlaylistDownload,
} from '../src/api/client';
import { renderPlaylists } from './playlistPanelHarness';

vi.mock('../src/api/client', async (importActual) => {
  const pending = () => vi.fn(() => new Promise(() => undefined));
  return {
    apiErrorBody: (await importActual<typeof import('../src/api/client')>()).apiErrorBody,
    applySafePlaylistSuggestions: pending(),
    applyPlaylistTrackAction: pending(),
    cleanupPlaylistQuality: pending(),
    createPlaylist: vi.fn(),
    deletePlaylist: pending(),
    getJob: pending(),
    getPlaylistDetails: vi.fn(),
    getPlaylistDownloadStatus: vi.fn(),
    getPlaylistRows: pending(),
    getPlaylistSyncStatus: vi.fn(),
    getPlaylists: vi.fn(),
    getPlaylistSuggestions: pending(),
    parsePlaylist: vi.fn(),
    placePlaylistQuality: pending(),
    resolvePlaylistTrack: pending(),
    runPlaylistPipelineAction: vi.fn(),
    startPlaylistDownload: vi.fn(),
    syncPlaylists: pending(),
  };
});

const entry = (name: string) => ({ name, tracks: 2, available: 1, missing: 1, has_m3u: true });

// F1 (#1004 QA): Continue Missing must post the playlist of the job it continues. Saving A with
// "Save & Download Missing" and then running Download Missing on B used to post name=A with B's
// tracks, which would rebuild A from B.
describe('Continue Missing targets the followed job\'s playlist', () => {
  afterEach(() => { vi.clearAllMocks(); cleanup(); localStorage.clear(); });

  it('after A was saved and downloaded, Continue Missing on B\'s job posts name=B', async () => {
    vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists: [entry('Mix A'), entry('Mix B')] } as never);
    vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false });
    vi.mocked(getPlaylistDetails).mockImplementation(async (name: string) => ({ ok: true, name, available: 1, missing_count: 1 }) as never);
    vi.mocked(parsePlaylist).mockResolvedValue({
      ok: true, total: 2,
      matched: [{ id: 1, artist: 'A', title: 'Have', query_artist: 'A', query_title: 'Have' }],
      missing: [{ artist: 'A', title: 'Want' }],
    } as never);
    vi.mocked(createPlaylist).mockResolvedValue({ ok: true, tracks_in_m3u: 1 } as never);
    vi.mocked(startPlaylistDownload).mockResolvedValue({ ok: true, job_id: 'dl-a' } as never);
    vi.mocked(runPlaylistPipelineAction).mockResolvedValue({ ok: true, job_id: 'dl-b' } as never);
    const bMissing = [{ artist: 'B', title: 'Still Missing' }];
    vi.mocked(getPlaylistDownloadStatus).mockImplementation(async (jobId: string) => ({
      ok: true,
      status: 'done',
      missing: jobId === 'dl-b' ? bMissing : [],
      tracks: jobId === 'dl-b' ? [{ artist: 'B', title: 'Owned' }, ...bMissing] : [],
    }) as never);

    renderPlaylists();
    await screen.findByText('Mix A');
    // 1. Save A and download its missing track.
    fireEvent.click(screen.getByRole('button', { name: 'Show Add or Import Playlist' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'Playlist name' }), { target: { value: 'Mix A' } });
    fireEvent.change(screen.getByRole('combobox', { name: 'Source' }), { target: { value: 'text' } });
    fireEvent.change(screen.getByRole('textbox', { name: 'Track list' }), { target: { value: 'A - Have\nA - Want' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview Matches' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Save & Download Missing' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Save & Download Missing' }));
    await waitFor(() => expect(getPlaylistDownloadStatus).toHaveBeenCalledWith('dl-a'));

    // 2. Open B and run its Download Missing.
    fireEvent.click(await screen.findByRole('button', { name: 'All saved playlists' }));
    fireEvent.click((await screen.findAllByRole('button', { name: 'Open' }))[1]);
    fireEvent.click(await screen.findByRole('button', { name: 'Download Missing' }));
    await waitFor(() => expect(runPlaylistPipelineAction).toHaveBeenCalledWith('Mix B', 'download-missing'));

    // 3. Continue Missing continues B.
    vi.mocked(startPlaylistDownload).mockClear();
    fireEvent.click(await screen.findByRole('button', { name: 'Continue Missing' }));
    await waitFor(() => expect(startPlaylistDownload).toHaveBeenCalledTimes(1));
    expect(startPlaylistDownload).toHaveBeenCalledWith(expect.objectContaining({ name: 'Mix B', tracks: bMissing }));
  }, 20_000); // a long, multi-step flow; the 5 s default is too tight under the full suite
});
