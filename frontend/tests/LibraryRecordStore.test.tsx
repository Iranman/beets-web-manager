import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, useLocation, useNavigate } from 'react-router';
import Library, { ArtistDividerCard } from '../src/views/Library';
import { NeonSign } from '../src/components/layout/NeonSign';
import CoverFlow, { flipGeometry } from '../src/components/CoverFlow';
import { apiGet } from '../src/lib/api';
import { getAlbumTracks, getRecentAlbums } from '../src/api/client';
import type { LibraryAlbum, LibraryResponse } from '../src/types/api';

vi.mock('../src/lib/api', () => ({ apiGet: vi.fn() }));
vi.mock('../src/api/client', () => ({
  getArtistImageUrl: vi.fn(() => new Promise(() => {})),
  getAlbumTracks: vi.fn(() => Promise.resolve({ tracks: [{ id: 9, title: 'Opening', track: 1, length: 125 }] })),
  getStats: vi.fn(() => new Promise(() => {})),
  getRecentAlbums: vi.fn(),
}));

const album = (overrides: Partial<LibraryAlbum>): LibraryAlbum => ({
  album_id: 0,
  album: '',
  albumartist: '',
  year: 2001,
  mb_albumid: '',
  mb_releasegroupid: '',
  aldir: '',
  track_count: 3,
  not_imported: 0,
  ...overrides,
});

const tree: LibraryResponse = {
  ok: true,
  reconciled: true,
  artists: [
    { name: 'Alpha Band', albums: [album({ album_id: 1, album: 'First', aldir: '/a/1' })] },
    {
      name: 'Avalon',
      albums: [
        album({ album_id: 2, album: 'Shore', aldir: '/av/1' }),
        // A collaboration card shown under a credited artist: the owner (Gamma Ray) wins.
        album({ album_id: 4, album: 'Two', aldir: '/g/2', virtual_appearance: true }),
      ],
    },
    { name: 'Édith Choir', albums: [album({ album_id: 7, album: 'Hymns', aldir: '/e/1' })] },
    { name: '10 Years', albums: [album({ album_id: 8, album: 'Numbers', aldir: '/n/1' })] },
    {
      name: 'Gamma Ray',
      albums: [
        album({ album_id: 3, album: 'One', aldir: '/g/1', year: 1999 }),
        album({ album_id: 4, album: 'Two', aldir: '/g/2', year: 2004 }),
        album({ album_id: 5, album: 'Three', aldir: '/g/3', year: 2010 }),
      ],
    },
  ],
  stats: { artists: 5, albums: 7, tracks: 21 },
  library_version: 1,
} as LibraryResponse;

function Location() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <button type="button" onClick={() => navigate(-1)}>history back</button>
      <output data-testid="url">{location.pathname + location.search}</output>
    </>
  );
}

async function renderLibrary(entries: string[] = ['/library']) {
  render(<MemoryRouter initialEntries={entries}><Library /><Location /></MemoryRouter>);
  await act(async () => {});
}

const url = () => screen.getByTestId('url').textContent;
const crate = (name: RegExp) => screen.getByRole('button', { name });

beforeEach(() => {
  localStorage.clear();
  vi.mocked(apiGet).mockReset().mockResolvedValue(tree);
  // Newest first: Two (owned by Gamma Ray), an album not in the tree, then First.
  vi.mocked(getRecentAlbums).mockReset().mockResolvedValue({ count: 3, albums: [{ id: 4 }, { id: 99 }, { id: 1 }] });
});
afterEach(cleanup);

describe('Record store Library: home', () => {
  it('opens on the crates: a Recently Added wall above the # and A to Z crates, empty initials disabled', async () => {
    await renderLibrary();
    const wall = screen.getByRole('region', { name: 'Recently added' });
    const covers = within(wall).getAllByRole('button');
    // Beets' own `added` order; an id the browse tree does not hold is left out, never invented.
    expect(covers.map((b) => b.getAttribute('aria-label'))).toEqual(['Two by Gamma Ray', 'First by Alpha Band']);
    expect(getRecentAlbums).toHaveBeenCalledTimes(1);

    const crates = screen.getByRole('region', { name: 'Browse artists by initial' });
    expect(within(crates).getAllByTestId('crate-bin')).toHaveLength(27);
    expect(crate(/^A: 2 artists$/).hasAttribute('disabled')).toBe(false);
    // Accents fold to their letter; digits file under #.
    expect(crate(/^E: 1 artist$/).hasAttribute('disabled')).toBe(false);
    expect(crate(/^Numbers and symbols: 1 artist$/).hasAttribute('disabled')).toBe(false);
    expect(crate(/^Q: no artists$/).hasAttribute('disabled')).toBe(true);
    // The wall comes first in the page.
    expect(wall.compareDocumentPosition(crates) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('a Recently Added cover opens that album centred in its owning artist\'s carousel', async () => {
    await renderLibrary();
    fireEvent.click(screen.getByRole('button', { name: 'Two by Gamma Ray' }));
    const albums = screen.getByRole('region', { name: 'Albums' });
    expect(albums.querySelector('[aria-current="true"]')?.getAttribute('aria-label')).toBe('Album Two by Gamma Ray, 3 of 3');
    expect(url()).toBe('/library?artist=Gamma+Ray');
  });

  it('shows no wall when Beets cannot be read for recent albums, and keeps the crates', async () => {
    vi.mocked(getRecentAlbums).mockReset().mockRejectedValue(new Error('down'));
    await renderLibrary();
    expect(screen.queryByRole('region', { name: 'Recently added' })).toBeNull();
    expect(screen.getByRole('region', { name: 'Browse artists by initial' })).toBeTruthy();
  });

  it('remembers the Crates / List choice; List is the artist grid', async () => {
    await renderLibrary();
    const toggle = screen.getByRole('group', { name: 'Browse artists as' });
    expect(within(toggle).getByRole('button', { name: 'Crates' }).getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(within(toggle).getByRole('button', { name: 'List' }));
    expect(localStorage.getItem('library.browse')).toBe('list');
    expect(screen.queryByRole('region', { name: 'Browse artists by initial' })).toBeNull();
    expect(screen.getByRole('button', { name: /Gamma Ray artwork/ })).toBeTruthy();
    cleanup();
    vi.mocked(getRecentAlbums).mockClear();
    await renderLibrary();
    expect(screen.getByRole('button', { name: /Gamma Ray artwork/ })).toBeTruthy();
    expect(getRecentAlbums).not.toHaveBeenCalled();
  });

  it('a search from the crates lists its matches at once, with no step into a crate', async () => {
    await renderLibrary();
    fireEvent.change(screen.getByLabelText('Search'), { target: { value: 'gamma' } });
    expect(screen.queryByRole('region', { name: 'Browse artists by initial' })).toBeNull();
    expect(screen.getByRole('button', { name: /Gamma Ray artwork/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Alpha Band artwork/ })).toBeNull();
  });
});

describe('Record store Library: an open crate', () => {
  it('opens a crate as cream divider cards with real counts, in the URL, and All crates returns', async () => {
    await renderLibrary();
    fireEvent.click(crate(/^A: 2 artists$/));
    expect(url()).toBe('/library?letter=A');
    expect(screen.getByRole('heading', { name: 'Artists — A' })).toBeTruthy();
    const cards = screen.getAllByTestId('artist-divider');
    expect(cards.map((c) => c.textContent)).toEqual(['Alpha Band1 album · 3 tracks', 'Avalon2 albums · 6 tracks']);
    fireEvent.click(screen.getByRole('button', { name: /All crates/ }));
    expect(url()).toBe('/library');
    expect(screen.getByRole('region', { name: 'Browse artists by initial' })).toBeTruthy();
  });

  it('gives the crate its own head: focus on the heading, a breadcrumb, a crate filter, no library search', async () => {
    await renderLibrary();
    fireEvent.click(crate(/^A: 2 artists$/));
    const heading = screen.getByRole('heading', { name: 'Artists — A' });
    expect(document.activeElement).toBe(heading);
    // The page title stays the one h1 (read by screen readers); the library search row steps aside.
    expect(screen.getByRole('heading', { level: 1, name: 'Browse music library' })).toBeTruthy();
    expect(screen.queryByLabelText('Search')).toBeNull();
    const crumbs = screen.getByRole('navigation', { name: 'Breadcrumb' });
    expect(within(crumbs).getByText('A').getAttribute('aria-current')).toBe('page');
    fireEvent.change(screen.getByLabelText('Filter artists in A'), { target: { value: 'aval' } });
    expect(screen.getAllByTestId('artist-divider').map((c) => c.textContent)).toEqual(['Avalon2 albums · 6 tracks']);
    fireEvent.click(within(crumbs).getByRole('button', { name: 'Library' }));
    expect(url()).toBe('/library');
  });

  it('filters the open crate by artist name only, and leaves the library search alone', async () => {
    await renderLibrary();
    fireEvent.click(crate(/^A: 2 artists$/));
    // "shore" is one of Avalon's album titles, not a name: the crate filter does not match it.
    fireEvent.change(screen.getByLabelText('Filter artists in A'), { target: { value: 'shore' } });
    expect(screen.queryAllByTestId('artist-divider')).toHaveLength(0);
    fireEvent.change(screen.getByLabelText('Filter artists in A'), { target: { value: 'alpha' } });
    expect(screen.getAllByTestId('artist-divider').map((c) => c.textContent)).toEqual(['Alpha Band1 album · 3 tracks']);
    fireEvent.click(screen.getByRole('button', { name: /All crates/ }));
    // Home again: the crates and an empty library search, not a leftover filter.
    expect(screen.getByRole('region', { name: 'Browse artists by initial' })).toBeTruthy();
    expect((screen.getByLabelText('Search') as HTMLInputElement).value).toBe('');
    // Reopened, the crate starts unfiltered.
    fireEvent.click(crate(/^A: 2 artists$/));
    expect((screen.getByLabelText('Filter artists in A') as HTMLInputElement).value).toBe('');
    expect(screen.getAllByTestId('artist-divider')).toHaveLength(2);
  });

  it('sizes divider cards by their content, so the next card never covers a name or its counts', () => {
    const css = readFileSync(resolve(__dirname, '../src/styles.css'), 'utf8');
    const card = css.match(/  \.divider-card \{[^}]*\}/)![0];
    expect(card).not.toMatch(/aspect-ratio/);
    const bottom = Number(card.match(/padding: [^;]* 8% ([\d.]+)rem;/)![1]);
    const overlap = Number(css.match(/\.divider-card \+ \.divider-card \{\s*margin-top: -([\d.]+)rem;/)![1]);
    expect(overlap).toBeLessThan(bottom);
  });

  it('switches letters in place (Back still returns to the crates) and disables empty letters', async () => {
    await renderLibrary();
    fireEvent.click(crate(/^A: 2 artists$/));
    const bar = screen.getByRole('group', { name: 'Artists by initial' });
    expect(within(bar).getByRole('button', { name: 'Q' }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(within(bar).getByRole('button', { name: 'G' }));
    expect(url()).toBe('/library?letter=G');
    expect(screen.getAllByTestId('artist-divider').map((c) => c.textContent)).toEqual(['Gamma Ray3 albums · 9 tracks']);
    fireEvent.click(screen.getByRole('button', { name: 'history back' }));
    expect(url()).toBe('/library');
  });

  it('deep links to a crate, and an artist opened from it comes back to it', async () => {
    await renderLibrary(['/library?letter=G']);
    expect(screen.getByRole('heading', { name: 'Artists — G' })).toBeTruthy();
    fireEvent.click(screen.getByTestId('artist-divider'));
    expect(url()).toBe('/library?letter=G&artist=Gamma+Ray');
    expect(screen.getByRole('region', { name: 'Albums' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Crate G/ }));
    expect(url()).toBe('/library?letter=G');
    expect(screen.getByRole('heading', { name: 'Artists — G' })).toBeTruthy();
  });

  it('ignores an unknown crate letter in the URL', async () => {
    await renderLibrary(['/library?letter=%3F']);
    expect(screen.getByRole('region', { name: 'Browse artists by initial' })).toBeTruthy();
  });

  it('keeps the divider card data-agnostic: plain name and counts in, one action out', () => {
    const onSelect = vi.fn();
    render(<ArtistDividerCard albums={1} name="Solo" tracks={12} onSelect={onSelect} />);
    fireEvent.click(screen.getByRole('button', { name: /Solo.*1 album · 12 tracks/ }));
    expect(onSelect).toHaveBeenCalledTimes(1);
  });
});

describe('Record store Library: the in-place flip', () => {
  async function openGamma() {
    await renderLibrary(['/library?artist=Gamma+Ray']);
    return screen.getByRole('region', { name: 'Albums' });
  }
  const renderedSleeves = (region: HTMLElement) =>
    [...region.querySelectorAll('.cf-item')].map((el) => el.getAttribute('aria-label'));

  it('turns the centred sleeve over where it stands; the neighbours and position do not change', async () => {
    const albums = await openGamma();
    fireEvent.keyDown(albums, { key: 'ArrowRight' });
    const before = renderedSleeves(albums);
    fireEvent.click(screen.getByRole('button', { name: 'Album Three by Gamma Ray, 2 of 3' }));
    const back = await screen.findByRole('group', { name: 'Three, back cover' });
    expect(renderedSleeves(albums)).toEqual(before);
    expect(albums.querySelector('[aria-current="true"]')?.getAttribute('aria-label')).toBe('Album Three by Gamma Ray, 2 of 3');
    // Focus moves to the back's title; the front face is inert and hidden; the tracklist loads.
    expect(document.activeElement).toBe(within(back).getByRole('heading', { name: 'Three' }));
    expect(back.querySelector('.flip-front')?.hasAttribute('inert')).toBe(true);
    expect(await within(back).findByText('Opening')).toBeTruthy();
    expect(within(back).getByText('2:05')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('Flip to cover, Escape on the shelf and a click on the empty shelf each lay it face up', async () => {
    const albums = await openGamma();
    const closed = () => waitFor(() => expect(screen.queryByRole('group', { name: /back cover/ })).toBeNull(), { timeout: 2000 });

    fireEvent.keyDown(albums, { key: 'Enter' });
    fireEvent.click(within(await screen.findByRole('group', { name: 'One, back cover' })).getByRole('button', { name: 'Flip to cover' }));
    await closed();
    expect(document.activeElement).toBe(albums);

    fireEvent.keyDown(albums, { key: 'Enter' });
    await screen.findByRole('group', { name: 'One, back cover' });
    fireEvent.keyDown(albums, { key: 'Escape' });
    await closed();
    // Escape turned the sleeve back; it did not leave the artist.
    expect(screen.getByRole('region', { name: 'Albums' })).toBeTruthy();

    fireEvent.keyDown(albums, { key: 'Enter' });
    await screen.findByRole('group', { name: 'One, back cover' });
    fireEvent.click(albums);
    await closed();
  });

  it('moving the flow lays the sleeve face up at once and centres the next album', async () => {
    const albums = await openGamma();
    fireEvent.keyDown(albums, { key: 'Enter' });
    await screen.findByRole('group', { name: 'One, back cover' });
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.queryByRole('group', { name: /back cover/ })).toBeNull();
    expect(albums.querySelector('[aria-current="true"]')?.getAttribute('aria-label')).toBe('Album Three by Gamma Ray, 2 of 3');
  });

  it('under reduced motion the back crossfades and closes on the short fade', async () => {
    const matchMedia = window.matchMedia;
    window.matchMedia = ((query: string) => ({
      matches: query.includes('reduce'), media: query, addEventListener: () => {}, removeEventListener: () => {},
    })) as unknown as typeof window.matchMedia;
    try {
      const albums = await openGamma();
      expect(albums.closest('.cf')?.classList.contains('is-reduced')).toBe(true);
      fireEvent.keyDown(albums, { key: 'Enter' });
      const back = await screen.findByRole('group', { name: 'One, back cover' });
      vi.useFakeTimers();
      fireEvent.click(within(back).getByRole('button', { name: 'Flip to cover' }));
      act(() => { vi.advanceTimersByTime(200); });
      expect(screen.queryByRole('group', { name: /back cover/ })).toBeNull();
    } finally {
      vi.useRealTimers();
      window.matchMedia = matchMedia;
    }
  });

  it('turns the sleeve over at a readable size: about twice the cover, inside the viewport', () => {
    // Desktop: 3.1 slots (527px), the stage grows to hold it.
    expect(flipGeometry(1400, 170, 708)).toMatchObject({ size: 527, stageHeight: 539 });
    // A short window caps it at the room under the header, never below 320px.
    expect(flipGeometry(1400, 170, 400).size).toBe(400);
    expect(flipGeometry(1400, 170, 200).size).toBe(320);
    // Phone: the stage width less a 12px margin each side (the arrows step aside while it is turned).
    const phone = flipGeometry(366, 122, 600);
    expect(phone.size).toBe(342);
    expect(phone.from).toBeCloseTo((122 * 1.5) / 342, 3);
  });

  it('prints Disc headings only when Beets holds several discs', async () => {
    vi.mocked(getAlbumTracks).mockResolvedValueOnce({ tracks: [
      { id: 1, title: 'A1', track: 1, disc: 1, length: 60 },
      { id: 2, title: 'B1', track: 1, disc: 2, length: 60 },
      { id: 3, title: 'B2', track: 2, disc: 2, length: 60 },
    ] } as never);
    const albums = await openGamma();
    fireEvent.keyDown(albums, { key: 'Enter' });
    const back = await screen.findByRole('group', { name: 'One, back cover' });
    const disc2 = await within(back).findByRole('heading', { name: 'Disc 2' });
    expect(within(back).getByRole('heading', { name: 'Disc 1' })).toBeTruthy();
    expect(within(disc2.closest('section')!).getAllByRole('listitem').map((li) => li.textContent)).toEqual(['1B11:00', '2B21:00']);
    expect(within(back).queryByRole('heading', { name: /Side/ })).toBeNull();
  });

  it('prints Beets\' own track numbers only, and says plainly which rows Beets does not track', async () => {
    vi.mocked(getAlbumTracks).mockResolvedValueOnce({ tracks: [
      { id: 1, title: 'Intro', track: 0, length: 30, path: '/m/0.flac' },
      { id: 2, title: 'Song', track: 2, length: 90, path: '/m/2.flac' },
      { id: 0, title: '07 - loose file', track: 0, disk_only: true, status: 'not_imported' },
    ] } as never);
    const albums = await openGamma();
    fireEvent.keyDown(albums, { key: 'Enter' });
    const back = await screen.findByRole('group', { name: 'One, back cover' });
    const intro = (await within(back).findByText('Intro')).closest('li')!;
    expect(intro.querySelector('.sleeve-track-no')!.textContent).toBe('');
    expect(within(back).getByText('Song').closest('li')!.querySelector('.sleeve-track-no')!.textContent).toBe('2');
    const loose = within(back).getByText('07 - loose file').closest('li')!;
    expect(within(loose).getByText('Not in Beets')).toBeTruthy();
    expect(loose.querySelector('.sleeve-track-no')!.textContent).toBe('');
    expect(within(loose).queryByRole('button')).toBeNull();
    expect(within(back).getAllByText('Not in Beets')).toHaveLength(1);
  });

  it('a bare CoverFlow without a flip renders no back cover', () => {
    render(<CoverFlow count={2} index={0} item={(i) => ({ key: `k${i}`, label: `Item ${i}`, title: `T${i}`, subtitle: '', art: null })} label="Bare" onActivate={() => {}} onIndexChange={() => {}} />);
    expect(screen.queryByRole('group', { name: /back cover/ })).toBeNull();
  });
});

describe('Neon sign', () => {
  it('is the supplied sign: full 3:1 art from sm up, the record crop on a phone, one accessible name', () => {
    render(<NeonSign />);
    const sign = screen.getByRole('img', { name: 'Beets Web Manager' });
    const source = sign.querySelector('picture source')!;
    expect(source.getAttribute('srcset')).toBe('/assets/record-store/neon-sign.webp');
    expect(source.getAttribute('media')).toBe('(min-width: 40rem)');
    expect([source.getAttribute('width'), source.getAttribute('height')]).toEqual(['2172', '724']);
    const img = sign.querySelector('img')!;
    expect(img.getAttribute('src')).toBe('/assets/record-store/neon-icon.webp');
    // Decorative pixels: the wrapper alone is named, so the name is read once.
    expect(img.getAttribute('alt')).toBe('');
    expect(screen.queryByTestId('record-tonearm')).toBeNull();
  });

  it('keeps the sign undistorted inside a 72px header from sm up; a 40px record in the 56px phone header', () => {
    const css = readFileSync(resolve(__dirname, '../src/styles.css'), 'utf8');
    expect(css).toMatch(/--bw-header-h: 3\.5rem;/);
    expect(css).toMatch(/@media \(min-width: 40rem\) \{\s*:root \{\s*--bw-header-h: 4\.5rem;/);
    // object-fit: cover crops the box, never stretches the art.
    expect(css).toMatch(/width: calc\(var\(--bw-header-h\) \* 3\.4\);\s*height: var\(--bw-header-h\);\s*object-fit: cover;/);
    expect(css).toMatch(/\.neon-sign-art \{\s*display: block;\s*width: 2\.5rem;\s*height: 2\.5rem;\s*object-fit: cover;/);
  });
});

describe('Record store Library: Grid opens the album in Cover Flow', () => {
  const scrollTo = vi.fn();
  beforeEach(() => {
    localStorage.setItem('library.view', 'grid');
    window.scrollTo = scrollTo as unknown as typeof window.scrollTo;
    scrollTo.mockClear();
  });
  afterEach(() => {
    Object.defineProperty(window, 'scrollY', { value: 0, configurable: true });
  });

  async function gridWithState() {
    await renderLibrary(['/library?artist=Gamma+Ray']);
    fireEvent.change(screen.getByLabelText('Search'), { target: { value: 't' } });
    const scroller = screen.getByRole('button', { name: 'Open Two' }).closest('.overflow-y-auto') as HTMLElement;
    scroller.scrollTop = 120;
    Object.defineProperty(window, 'scrollY', { value: 300, configurable: true });
    return scroller;
  }
  const gridTitles = () => screen.getAllByRole('article').map((a) => within(a).getByRole('heading').textContent);

  it('a tile turns its album over in Cover Flow; Back to Grid restores scroll, search and the Grid', async () => {
    await gridWithState();
    expect(gridTitles()).toEqual(['Three', 'Two']);
    fireEvent.click(screen.getByRole('button', { name: 'Open Two' }));

    const back = await screen.findByRole('group', { name: 'Two, back cover' });
    expect(url()).toBe('/library?artist=Gamma+Ray&from=grid');
    expect(screen.getByRole('region', { name: 'Albums' }).querySelector('[aria-current="true"]')?.getAttribute('aria-label')).toBe('Album Two by Gamma Ray, 2 of 2');
    expect(document.activeElement).toBe(within(back).getByRole('heading', { name: 'Two' }));
    const toggle = screen.getByRole('group', { name: 'Library view' });
    expect(within(toggle).getByRole('button', { name: 'Cover Flow' }).getAttribute('aria-pressed')).toBe('true');
    // The Grid stays the remembered view.
    expect(localStorage.getItem('library.view')).toBe('grid');
    expect(screen.queryByRole('dialog')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /Back to Grid/ }));
    expect(url()).toBe('/library?artist=Gamma+Ray');
    expect(gridTitles()).toEqual(['Three', 'Two']);
    expect((screen.getByLabelText('Search') as HTMLInputElement).value).toBe('t');
    const scroller = screen.getByRole('button', { name: 'Open Two' }).closest('.overflow-y-auto') as HTMLElement;
    expect(scroller.scrollTop).toBe(120);
    expect(scrollTo).toHaveBeenCalledWith(0, 300);
  });

  it('browser Back, the Grid tab and Escape on the shelf also return to the Grid', async () => {
    await gridWithState();
    fireEvent.click(screen.getByRole('button', { name: 'Open Two' }));
    await screen.findByRole('group', { name: 'Two, back cover' });
    fireEvent.click(screen.getByRole('button', { name: 'history back' }));
    expect(url()).toBe('/library?artist=Gamma+Ray');
    expect(screen.getByRole('button', { name: 'Open Two' })).toBeTruthy();
    expect(scrollTo).toHaveBeenCalledWith(0, 300);

    fireEvent.click(screen.getByRole('button', { name: 'Open Three' }));
    await screen.findByRole('group', { name: 'Three, back cover' });
    fireEvent.click(within(screen.getByRole('group', { name: 'Library view' })).getByRole('button', { name: 'Grid' }));
    expect(url()).toBe('/library?artist=Gamma+Ray');
    expect(screen.getByRole('button', { name: 'Open Three' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Open Three' }));
    const albums = screen.getByRole('region', { name: 'Albums' });
    await screen.findByRole('group', { name: 'Three, back cover' });
    fireEvent.keyDown(albums, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('group', { name: /back cover/ })).toBeNull(), { timeout: 2000 });
    fireEvent.keyDown(albums, { key: 'Escape' });
    await waitFor(() => expect(url()).toBe('/library?artist=Gamma+Ray'));
    expect(screen.getByRole('button', { name: 'Open Three' })).toBeTruthy();
  });

  it('choosing Cover Flow outright keeps it, and a reload on ?from=grid still offers the way back', async () => {
    await renderLibrary(['/library?artist=Gamma+Ray&from=grid']);
    expect(screen.getByRole('region', { name: 'Albums' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Back to Grid/ }));
    expect(url()).toBe('/library?artist=Gamma+Ray');
    fireEvent.click(screen.getByRole('button', { name: 'Open One' }));
    await screen.findByRole('group', { name: 'One, back cover' });
    fireEvent.click(within(screen.getByRole('group', { name: 'Library view' })).getByRole('button', { name: 'Cover Flow' }));
    expect(url()).toBe('/library?artist=Gamma+Ray');
    expect(localStorage.getItem('library.view')).toBe('coverflow');
    expect(screen.getByRole('button', { name: /All artists/ })).toBeTruthy();
  });
});
