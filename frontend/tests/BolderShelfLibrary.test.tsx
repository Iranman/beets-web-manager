import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router';
import Library from '../src/views/Library';
import { apiGet } from '../src/lib/api';
import { getStats } from '../src/api/client';
import type { LibraryAlbum, LibraryResponse } from '../src/types/api';

// Bolder Shelf: the Library's deeper-walnut / bolder-brass evolution. Covers the new liner-note
// stat band (counts still single text nodes), the ivory no-art jacket, the loading
// skeleton, and the character empty state with its onboarding way in.
vi.mock('../src/lib/api', () => ({ apiGet: vi.fn() }));
vi.mock('../src/api/client', () => ({
  getRecentAlbums: vi.fn(() => Promise.resolve({ count: 0, albums: [] })),
  getArtistImageUrl: vi.fn(() => new Promise(() => {})),
  getAlbumTracks: vi.fn(() => new Promise(() => {})),
  getStats: vi.fn(() => new Promise(() => {})),
}));

const album = (overrides: Partial<LibraryAlbum>): LibraryAlbum => ({
  album_id: 0,
  album: '',
  albumartist: 'Radiohead',
  year: 1997,
  mb_albumid: '',
  mb_releasegroupid: '',
  aldir: '',
  track_count: 12,
  not_imported: 0,
  ...overrides,
});

const styles = readFileSync(join(__dirname, '../src/styles.css'), 'utf8');

// These cover the artist grid (the List view); the record-store crates have their own tests.
beforeEach(() => {
  localStorage.setItem('library.view', 'grid');
  localStorage.setItem('library.browse', 'list');
});
afterEach(cleanup);

describe('Bolder Shelf Library', () => {
  it('renders the oversized counts as single text nodes on the liner band', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{ name: 'Radiohead', albums: [album({ album_id: 5, album: 'OK Computer', aldir: '/music/a' })] }],
      stats: { artists: 1, albums: 1, tracks: 12 },
      library_version: 7,
    } as LibraryResponse);
    vi.mocked(getStats).mockResolvedValueOnce({ artists: 1, albums: 1, tracks: 12 });
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});

    const artists = screen.getByText('1 artist', { exact: true });
    expect(artists.classList.contains('lib-liner-figure')).toBe(true);
    expect(artists.closest('.lib-liner')).toBeTruthy();
    expect(screen.getByText('1 album', { exact: true })).toBeTruthy();
    expect(screen.getByText('12 tracks', { exact: true })).toBeTruthy();
  });

  it('keeps the page head plain type: no frosted card over the music', () => {
    // The record store page head is a title and one quiet line of counts, so Recently added leads.
    expect(styles).not.toMatch(/\.lib-liner\s*\{[^}]*backdrop-filter/);
    expect(styles).not.toMatch(/\.lib-liner\s*\{[^}]*border-radius/);
  });

  it('prints the real album title and artist on the ivory jacket when there is no art', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{ name: 'Radiohead', albums: [album({ album: 'Loose Folder', aldir: '/music/b' })] }],
      stats: { artists: 1, albums: 1, tracks: 12 },
      library_version: 1,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});
    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));

    const tile = screen.getAllByRole('article').find((t) => within(t).queryByRole('heading', { name: 'Loose Folder' }))!;
    const placeholder = within(tile).getByTestId('sleeve-placeholder');
    // The whole title, never a lone giant initial; decorative (the tile names the album).
    expect(placeholder.querySelector('.art-ph-title')?.textContent).toBe('Loose Folder');
    expect(placeholder.querySelector('.art-ph-by')?.textContent).toBe('Radiohead');
    expect(placeholder.querySelector('.art-ph-print')?.getAttribute('aria-hidden')).toBe('true');
    expect(placeholder.classList.contains('art-ph-album')).toBe(true);
    // Still the accessible "No cover art" name, and no action buttons on the tile.
    expect(within(tile).getByText('No cover art')).toBeTruthy();
    expect(within(tile).getAllByRole('button')).toHaveLength(1);
  });

  it('shows a designed skeleton while the first payload loads, with unknown counts', async () => {
    vi.mocked(apiGet).mockReturnValue(new Promise(() => {}) as Promise<LibraryResponse>);
    const { container } = render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});

    expect(container.querySelector('.lib-skeleton-grid')).toBeTruthy();
    expect(screen.getByText('— artists', { exact: true })).toBeTruthy();
    // No "No matching artists" claim while the library is still loading.
    expect(screen.queryByText(/No matching artists/)).toBeNull();
    // The polite status is announced for assistive tech.
    expect(screen.getByText('Loading library…')).toBeTruthy();
  });

  it('shows the character empty state and the way in when the library is empty', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [],
      stats: { artists: 0, albums: 0, tracks: 0 },
      library_version: 1,
    } as LibraryResponse);
    vi.mocked(getStats).mockResolvedValueOnce({ artists: 0, albums: 0, tracks: 0 });
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});

    expect(screen.getByText('Nothing on this shelf yet…')).toBeTruthy();
    const cta = screen.getByRole('link', { name: 'Go to Import' });
    expect(cta.getAttribute('href')).toBe('/import');
    // The empty library still reports its zero counts on the band.
    expect(screen.getByText('0 artists', { exact: true })).toBeTruthy();
    // The browse controls step aside for the empty state.
    expect(screen.queryByRole('textbox', { name: 'Search' })).toBeNull();
    expect(screen.queryByText(/entries listed|entry listed/)).toBeNull();
  });

  it('lists not-imported artist folders instead of the empty state when the engine counts zero artists', async () => {
    // stats.* are engine totals (/api/stats); the tree can still list disk-only folders.
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{ name: 'Horace Andy', albums: [] }],
      stats: { artists: 0, albums: 0, tracks: 0 },
      library_version: 1,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});

    expect(screen.queryByText('Nothing on this shelf yet…')).toBeNull();
    expect(screen.getAllByText('Horace Andy').length).toBeGreaterThan(0);
  });
});
