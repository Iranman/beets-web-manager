import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router';
import Library from '../src/views/Library';
import { apiGet } from '../src/lib/api';
import { getStats } from '../src/api/client';
import type { LibraryResponse } from '../src/types/api';

// The Library header shows the Beets library totals (GET /api/stats), not the /api/library tree,
// which counts artist folders on disk and grouped cards (production: 1,084 folders vs 205 Beets
// artists). When the Beets read fails, the tree counts are shown only marked approximate, with a
// Retry.
vi.mock('../src/lib/api', () => ({ apiGet: vi.fn() }));
vi.mock('../src/api/client', () => ({
  getRecentAlbums: vi.fn(() => Promise.resolve({ count: 0, albums: [] })),
  getArtistImageUrl: vi.fn(() => new Promise(() => {})),
  getAlbumTracks: vi.fn(() => new Promise(() => {})),
  getStats: vi.fn(),
}));

const tree: LibraryResponse = {
  ok: true,
  reconciled: true,
  artists: [{ name: 'Radiohead', albums: [] }],
  stats: { artists: 1084, albums: 446, tracks: 2884 },
  library_version: 1,
};

async function renderLibrary() {
  render(<MemoryRouter><Library /></MemoryRouter>);
  await act(async () => {});
}

beforeEach(() => {
  localStorage.setItem('library.browse', 'list');
  vi.mocked(apiGet).mockReset().mockResolvedValue(tree);
  vi.mocked(getStats).mockReset();
});
afterEach(cleanup);

describe('Library header counts', () => {
  it('shows the exact Beets totals, not the folder-tree counts, with no approximate marker', async () => {
    vi.mocked(getStats).mockResolvedValue({ artists: 205, albums: 474, tracks: 2909 });
    await renderLibrary();

    expect(screen.getByText('205 artists', { exact: true })).toBeTruthy();
    expect(screen.getByText('474 albums', { exact: true })).toBeTruthy();
    expect(screen.getByText('2,909 tracks', { exact: true })).toBeTruthy();
    expect(screen.queryByText(/1,084/)).toBeNull();
    expect(screen.queryByText(/≈/)).toBeNull();
    expect(screen.queryByTestId('library-counts-approximate')).toBeNull();
  });

  it('marks the fallback counts approximate when the Beets read fails, and Retry re-reads them', async () => {
    vi.mocked(getStats).mockRejectedValueOnce(new Error('Beets library unavailable'));
    await renderLibrary();

    const albums = screen.getByText('≈ 446 albums', { exact: true });
    expect(albums.classList.contains('is-unknown')).toBe(true);
    expect(screen.getByText('≈ 1,084 artists', { exact: true })).toBeTruthy();
    const note = screen.getByTestId('library-counts-approximate');
    expect(within(note).getByText(/Approximate: library engine unavailable/)).toBeTruthy();

    vi.mocked(getStats).mockResolvedValue({ artists: 205, albums: 474, tracks: 2909 });
    fireEvent.click(within(note).getByRole('button', { name: 'Retry' }));
    await act(async () => {});

    expect(screen.getByText('474 albums', { exact: true })).toBeTruthy();
    expect(screen.queryByTestId('library-counts-approximate')).toBeNull();
    expect(vi.mocked(getStats)).toHaveBeenCalledTimes(2);
  });

  it('shows unknown counts, not tree counts, while the Beets totals are still loading', async () => {
    vi.mocked(getStats).mockReturnValue(new Promise(() => {}));
    await renderLibrary();

    expect(screen.getByText('— albums', { exact: true })).toBeTruthy();
    expect(screen.queryByText(/446/)).toBeNull();
  });

  it('does not present the list count, empty artist folders included, as library artists', async () => {
    vi.mocked(getStats).mockResolvedValue({ artists: 1, albums: 474, tracks: 2909 });
    vi.mocked(apiGet).mockResolvedValue({
      ...tree,
      artists: ['Radiohead', 'Empty folder A', 'Empty folder B'].map((name) => ({ name, albums: [] })),
    });
    await renderLibrary();

    expect(screen.getByText('3 entries listed, including folders and credits', { exact: true })).toBeTruthy();
    expect(screen.queryByText(/3 artists/)).toBeNull();
  });

  it('gives the Retry button a 44px touch target', async () => {
    vi.mocked(getStats).mockRejectedValue(new Error('Beets library unavailable'));
    await renderLibrary();

    const retry = within(screen.getByTestId('library-counts-approximate')).getByRole('button', { name: 'Retry' });
    expect(retry.classList.contains('min-h-11')).toBe(true);
    expect(retry.classList.contains('min-w-11')).toBe(true);
  });
});
