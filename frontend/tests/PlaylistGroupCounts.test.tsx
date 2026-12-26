import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Playlists from '../src/views/Playlists';
import { getPlaylistDetails, getPlaylistRows, getPlaylists, getPlaylistSyncStatus } from '../src/api/client';

// F4 (v0.19.0 acceptance): a filter tab's count must never be contradicted by its list.
vi.mock('../src/api/client', async (importActual) => {
  const pending = () => vi.fn(() => new Promise(() => undefined));
  return {
    apiErrorBody: (await importActual<typeof import('../src/api/client')>()).apiErrorBody,
    applySafePlaylistSuggestions: pending(),
    cleanupPlaylistQuality: pending(),
    createPlaylist: pending(),
    deletePlaylist: pending(),
    applyPlaylistTrackAction: pending(),
    getJob: pending(),
    getPlaylistDetails: vi.fn(),
    getPlaylistDownloadStatus: pending(),
    getPlaylistRows: vi.fn(),
    getPlaylistSyncStatus: vi.fn(),
    getPlaylists: vi.fn(),
    getPlaylistSuggestions: pending(),
    placePlaylistQuality: pending(),
    parsePlaylist: pending(),
    resolvePlaylistTrack: pending(),
    runPlaylistPipelineAction: pending(),
    startPlaylistDownload: pending(),
    syncPlaylists: pending(),
  };
});

const NAME = 'Baby Makin';
const row = (i: number, extra: Record<string, unknown> = {}) => ({
  id: i + 1, artist: `Artist ${i}`, title: `Song ${i}`, album: 'Album', quality: 'ok', ...extra,
});

async function openPlaylist(counts: Record<string, number> = {}) {
  vi.mocked(getPlaylists).mockResolvedValue({
    ok: true,
    playlists: [{ name: NAME, tracks: 60, available: 60, missing: 0, has_m3u: true, plex_synced: true }],
  } as never);
  vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false });
  vi.mocked(getPlaylistDetails).mockResolvedValue({
    ok: true, name: NAME, m3u: `engine:${NAME}.m3u`, total: 60, available: 60, missing_count: 0,
    tracks_loaded: false, matched: [], missing: [], counts,
  } as never);
  render(<MemoryRouter><Playlists /></MemoryRouter>);
  await screen.findAllByText(NAME);
  fireEvent.click(screen.getAllByRole('button', { name: /^(View|Review|Sync to Plex|Retry Plex)$/ })[0]);
  await waitFor(() => expect(getPlaylistDetails).toHaveBeenCalled());
  return (await screen.findAllByRole('button', { name: 'Load Available Rows' }))[0];
}

describe('playlist filter counts versus loaded rows', () => {
  afterEach(() => { vi.clearAllMocks(); cleanup(); });

  it('says "showing 35 of 60" and offers Load More when the server has more rows', async () => {
    vi.mocked(getPlaylistRows).mockResolvedValue({
      ok: true, rows: Array.from({ length: 35 }, (_, i) => row(i)), has_more: true,
    } as never);
    fireEvent.click(await openPlaylist());
    expect(await screen.findByText(/Showing 35 of 60 available rows\. Load more/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Load More Rows' })).toBeTruthy();
  });

  it('names the gap instead of hiding it when the server returns no more rows', async () => {
    vi.mocked(getPlaylistRows).mockResolvedValue({
      ok: true, rows: Array.from({ length: 35 }, (_, i) => row(i)), has_more: false,
    } as never);
    fireEvent.click(await openPlaylist());
    expect(await screen.findByText(/Showing 35 of 60 available rows\. Web Manager returned no more rows, so 25 are not listed/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Load More Rows' })).toBeNull();
  });

  it('lists cleanup rows under Failed/Review instead of saying there are none', async () => {
    vi.mocked(getPlaylistRows).mockResolvedValue({
      ok: true,
      rows: [...Array.from({ length: 57 }, (_, i) => row(i)), ...[0, 1, 2].map((i) => row(57 + i, { quality: 'review', title: `Needs Fix ${i}` }))],
      has_more: false,
    } as never);
    fireEvent.click(await openPlaylist());
    await screen.findByText('Artist 0 - Song 0');
    fireEvent.click(screen.getByRole('button', { name: /^Failed\/Review 3/ }));
    expect(screen.getByText(/3 playlist row\(s\) are playable/)).toBeTruthy();
    expect(screen.getByText('Artist 59 - Needs Fix 2')).toBeTruthy();
    expect(screen.queryByText('No failed or review tracks.')).toBeNull();
  });

  it('shows a loading state, never the empty text, while a counted view loads', async () => {
    vi.mocked(getPlaylistRows)
      .mockResolvedValueOnce({ ok: true, rows: [row(0)], has_more: true } as never)
      .mockImplementation(() => new Promise(() => undefined));
    fireEvent.click(await openPlaylist({ failed: 2 }));
    await screen.findByText('Artist 0 - Song 0');
    fireEvent.click(screen.getByRole('button', { name: /^Failed\/Review 2/ }));
    expect(screen.getByText('2 failed/review row(s) counted but not loaded yet.')).toBeTruthy();
    expect(screen.queryByText('No failed or review tracks.')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Load Failed/Review Rows' }));
    expect(await screen.findByText('Loading failed/review rows…')).toBeTruthy();
    expect(screen.queryByText('No failed or review tracks.')).toBeNull();
  });
});
