import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router';
import Library from '../src/views/Library';
import { apiGet } from '../src/lib/api';
import type { LibraryAlbum, LibraryResponse } from '../src/types/api';

// Record-shelf redesign: albums render as cover-art tiles with title under the cover,
// a placeholder sleeve when there is no art, and the existing actions still reachable.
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

// These cover the crate grid, now the alternate view behind the Cover Flow / Grid toggle.
// These cover the artist grid (the List view); the record-store crates have their own tests.
beforeEach(() => {
  localStorage.setItem('library.view', 'grid');
  localStorage.setItem('library.browse', 'list');
});
afterEach(cleanup);

describe('Library cover-art grid', () => {
  it('shows covers from the album art endpoint, a placeholder sleeve without art, and keeps actions', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{
        name: 'Radiohead',
        albums: [
          album({ album_id: 5, album: 'OK Computer', aldir: '/music/a' }),
          album({ album: 'Loose Folder', aldir: '/music/b' }),
        ],
      }],
      stats: { artists: 1, albums: 2, tracks: 24 },
      library_version: 3,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});

    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));

    const tiles = screen.getAllByRole('article');
    const okc = tiles.find((t) => within(t).queryByRole('heading', { name: 'OK Computer' }))!;
    const loose = tiles.find((t) => within(t).queryByRole('heading', { name: 'Loose Folder' }))!;

    const img = within(okc).getByRole('img', { name: 'OK Computer cover' });
    expect(img.getAttribute('src')).toMatch(/^\/api\/albums\/5\/art/);
    // Title sits under the cover in document order.
    expect(img.compareDocumentPosition(within(okc).getByText('OK Computer')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // Browse-only: the sleeve opens the album, and the tile carries no action buttons.
    expect(within(okc).getByRole('button', { name: 'Open OK Computer' })).toBeTruthy();
    expect(within(okc).getAllByRole('button')).toHaveLength(1);

    expect(within(loose).queryByRole('img')).toBeNull();
    expect(within(loose).getByTestId('sleeve-placeholder')).toBeTruthy();
    expect(within(loose).getByText('No cover art')).toBeTruthy();
    expect(within(loose).getByRole('button', { name: 'Open Loose Folder' })).toBeTruthy();
  });

  it('falls back to the sleeve when the cover image fails to load', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{ name: 'Radiohead', albums: [album({ album_id: 9, album: 'Kid A', aldir: '/music/c' })] }],
      stats: { artists: 1, albums: 1, tracks: 12 },
      library_version: 1,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});
    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));

    const tile = screen.getAllByRole('article').find((t) => within(t).queryByRole('heading', { name: 'Kid A' }))!;
    fireEvent.error(within(tile).getByRole('img', { name: 'Kid A cover' }));
    expect(within(tile).getByTestId('sleeve-placeholder')).toBeTruthy();
  });

  it('tries the folder image the scan found when the album art route fails, then the sleeve', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{ name: 'Radiohead', albums: [album({ album_id: 7, album: 'Amnesiac', aldir: '/music/d', disk_art: '/music/d/cover.jpg' })] }],
      stats: { artists: 1, albums: 1, tracks: 11 },
      library_version: 2,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});
    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));

    const tile = screen.getAllByRole('article').find((t) => within(t).queryByRole('heading', { name: 'Amnesiac' }))!;
    const img = within(tile).getByRole('img', { name: 'Amnesiac cover' });
    expect(img.getAttribute('src')).toMatch(/^\/api\/albums\/7\/art/);
    fireEvent.error(img);
    expect(within(tile).getByRole('img', { name: 'Amnesiac cover' }).getAttribute('src'))
      .toBe('/api/disk-art?path=%2Fmusic%2Fd%2Fcover.jpg&v=2');
    fireEvent.error(within(tile).getByRole('img', { name: 'Amnesiac cover' }));
    expect(within(tile).getByTestId('sleeve-placeholder')).toBeTruthy();
  });

  it('names the artist card by its catalogue card when there is no photo', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{ name: 'Radiohead', albums: [album({ album: 'Loose Folder', aldir: '/music/b' })] }],
      stats: { artists: 1, albums: 1, tracks: 12 },
      library_version: 1,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});

    const card = await screen.findByRole('button', { name: /Radiohead artwork/ });
    // No photo and no album art to borrow: the oxblood card stands in, printed with the full name.
    expect(card.querySelector('img')).toBeNull();
    const placeholder = within(card).getByRole('img', { name: 'Radiohead artwork, no photo' });
    expect(placeholder.textContent).toBe('Radiohead');
    expect(placeholder.classList.contains('art-ph-artist')).toBe(true);
  });

  it('shows both cards of one Beets album that lives in two folders', async () => {
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{
        name: 'Bob Marley',
        albums: [
          album({ album_id: 2310, album: 'Soul Rebels', aldir: '/music/b/Soul Rebels (1970)', albumartist: 'Bob Marley' }),
          album({ album_id: 2310, album: 'Soul Rebels', aldir: '/music/b/Soul Rebels (2004)', albumartist: 'Bob Marley', track_count: 1 }),
        ],
      }],
      stats: { artists: 1, albums: 1, tracks: 13 },
      library_version: 1,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});
    fireEvent.click(await screen.findByRole('button', { name: /Bob Marley/ }));

    expect(screen.getAllByRole('button', { name: 'Open Soul Rebels' })).toHaveLength(2);
    expect(errors.mock.calls.some((call) => String(call[0]).includes('same key'))).toBe(false);
    errors.mockRestore();
  });
});

