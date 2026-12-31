import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, useLocation, useNavigate } from 'react-router';
import Library from '../src/views/Library';
import { apiGet } from '../src/lib/api';
import { useState } from 'react';
import CoverFlow, {
  baseWidth,
  clampIndex,
  coverOpacity,
  coverTransform,
  flowKeyTarget,
  flowWindow,
  sideCount,
  windowRadius,
} from '../src/components/CoverFlow';
import type { LibraryAlbum, LibraryResponse } from '../src/types/api';

vi.mock('../src/lib/api', () => ({ apiGet: vi.fn() }));
vi.mock('../src/api/client', () => ({
  getRecentAlbums: vi.fn(() => Promise.resolve({ count: 0, albums: [] })),
  getArtistImageUrl: vi.fn(() => new Promise(() => {})),
  getAlbumTracks: vi.fn(() => Promise.resolve({ tracks: [] })),
  getStats: vi.fn(() => new Promise(() => {})),
}));

describe('Cover Flow windowing math', () => {
  it('renders only a clamped window around the centre', () => {
    expect(flowWindow(0, 5000, 8)).toEqual([0, 9]);
    expect(flowWindow(2500, 5000, 8)).toEqual([2492, 2509]);
    expect(flowWindow(4999, 5000, 8)).toEqual([4991, 5000]);
    expect(flowWindow(99, 3, 8)).toEqual([0, 3]);
    expect(flowWindow(0, 0, 8)).toEqual([0, 0]);
  });

  it('shows fewer side covers on a phone and never renders more than eight each way', () => {
    expect(sideCount(296)).toBe(1);
    expect(sideCount(366)).toBe(1);
    expect(sideCount(700)).toBe(2);
    expect(sideCount(1400)).toBe(3);
    for (const width of [296, 700, 1400, 4000]) expect(windowRadius(width)).toBeLessThanOrEqual(8);
    // One slot is the stage over (2 * sides + 1), capped.
    expect(baseWidth(296)).toBe(99);
    expect(baseWidth(1400)).toBe(170);
  });

  it('turns side covers about Y and keeps the reduced-motion strip flat', () => {
    expect(coverTransform(0, 100, false)).toContain('rotateY(0deg)');
    expect(coverTransform(-1, 100, false)).toContain('rotateY(40deg)');
    expect(coverTransform(2, 100, false)).toContain('rotateY(-40deg)');
    expect(coverTransform(2, 100, false)).toContain('translateX(200px)');
    expect(coverTransform(-3, 100, true)).not.toContain('rotate');
    expect(coverOpacity(0, 2)).toBe(1);
    expect(coverOpacity(2, 2)).toBeGreaterThan(0);
    expect(coverOpacity(3, 2)).toBe(0);
  });

  it('maps Left, Right, Home and End to a clamped target', () => {
    expect(flowKeyTarget('ArrowRight', 0, 3)).toBe(1);
    expect(flowKeyTarget('ArrowRight', 2, 3)).toBe(2);
    expect(flowKeyTarget('ArrowLeft', 0, 3)).toBe(0);
    expect(flowKeyTarget('Home', 2, 3)).toBe(0);
    expect(flowKeyTarget('End', 0, 3)).toBe(2);
    expect(flowKeyTarget('a', 0, 3)).toBeNull();
    expect(flowKeyTarget('End', 0, 0)).toBeNull();
    expect(clampIndex(7.4, 3)).toBe(2);
  });
});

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

// Stands in for the browser's Back button / a phone's swipe-back.
function HistoryBack() {
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <>
      <button type="button" onClick={() => navigate(-1)}>history back</button>
      <output data-testid="url">{location.pathname + location.search}</output>
    </>
  );
}

async function renderLibrary(entries: string[] = ['/library']) {
  vi.mocked(apiGet).mockResolvedValue({
    ok: true,
    reconciled: true,
    artists: [
      { name: 'Alpha Band', albums: [album({ album_id: 1, album: 'First', aldir: '/a/1' })] },
      { name: 'Beta Choir', albums: [album({ album: 'Loose', aldir: '/b/1' })] },
      {
        name: 'Gamma Ray',
        albums: [
          album({ album_id: 3, album: 'One', aldir: '/g/1', year: 1999 }),
          album({ album_id: 4, album: 'Two', aldir: '/g/2', year: 2004 }),
        ],
      },
    ],
    stats: { artists: 3, albums: 4, tracks: 12 },
    library_version: 1,
  } as LibraryResponse);
  render(<MemoryRouter initialEntries={entries}><Library /><HistoryBack /></MemoryRouter>);
  await act(async () => {});
}

const centred = (region: string) =>
  screen.getByRole('region', { name: region }).querySelector('[aria-current="true"]')?.getAttribute('aria-label');

// A bare 50-item flow, so the clicked sleeve leaves the render window within a few steps.
function ManyHarness({ onActivate = () => {} }: { onActivate?: (at: number) => void }) {
  const [index, setIndex] = useState(0);
  return (
    <CoverFlow
      count={50}
      index={index}
      item={(at) => ({ key: `k${at}`, label: `Item ${at}`, title: `T${at}`, subtitle: '', art: null })}
      label="Many"
      onActivate={onActivate}
      onIndexChange={setIndex}
    />
  );
}

// Artist level is grid-only now, so drill in by clicking the artist card; the album
// flow (the default album view) is what opens.
async function openGammaRay() {
  fireEvent.click(screen.getByRole('button', { name: /Gamma Ray artwork/ }));
  return screen.getByRole('region', { name: 'Albums' });
}

// The artist grid (the List view); the record-store crates have their own tests.
beforeEach(() => {
  localStorage.clear();
  localStorage.setItem('library.browse', 'list');
});
afterEach(cleanup);

describe('Library Cover Flow', () => {
  it('renders the artist grid with no Cover Flow toggle at the artist level', async () => {
    await renderLibrary();
    // No artist carousel; the crate grid cards are shown instead.
    expect(screen.queryByRole('region', { name: 'Artists' })).toBeNull();
    expect(screen.getByRole('button', { name: /Gamma Ray artwork/ })).toBeTruthy();
    // The Cover Flow / Grid toggle does not appear at the artist level.
    expect(screen.queryByRole('group', { name: 'Library view' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Cover Flow' })).toBeNull();
  });

  it('lands the artist level on the grid even when the persisted view is coverflow', async () => {
    localStorage.setItem('library.view', 'coverflow');
    await renderLibrary();
    expect(screen.queryByRole('region', { name: 'Artists' })).toBeNull();
    expect(screen.getByRole('button', { name: /Gamma Ray artwork/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Cover Flow' })).toBeNull();
    // Drilling in still honours coverflow for the albums.
    const albums = await openGammaRay();
    expect(albums.getAttribute('aria-roledescription')).toBe('carousel');
  });

  it('offers Cover Flow at the album level, the default, as a labelled album carousel', async () => {
    await renderLibrary();
    const albums = await openGammaRay();
    expect(albums.getAttribute('aria-roledescription')).toBe('carousel');
    expect(albums.tabIndex).toBe(0);
    expect(screen.getByRole('button', { name: 'Album One by Gamma Ray, 1 of 2' }).getAttribute('aria-current')).toBe('true');
    // The toggle is available at the album level, with Cover Flow pressed by default.
    expect(screen.getByRole('group', { name: 'Library view' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Cover Flow' }).getAttribute('aria-pressed')).toBe('true');

    fireEvent.keyDown(albums, { key: 'End' });
    expect(screen.getByRole('button', { name: 'Album Two by Gamma Ray, 2 of 2' }).getAttribute('aria-current')).toBe('true');
    fireEvent.keyDown(albums, { key: 'Home' });
    expect(screen.getByRole('button', { name: 'Album One by Gamma Ray, 1 of 2' }).getAttribute('aria-current')).toBe('true');
  });

  it('Enter turns the centred album over in place, on the shelf, to its back cover', async () => {
    await renderLibrary();
    const albums = await openGammaRay();
    expect(screen.getByRole('button', { name: 'Album One by Gamma Ray, 1 of 2' })).toBeTruthy();
    fireEvent.keyDown(albums, { key: 'ArrowRight' });
    fireEvent.keyDown(albums, { key: 'Enter' });
    await act(async () => {});
    // No dialog: the back cover stands where the sleeve stood, and the carousel stays put.
    expect(screen.queryByRole('dialog')).toBeNull();
    const back = await screen.findByRole('group', { name: 'Two, back cover' });
    expect(within(back).getByRole('heading', { name: 'Two' })).toBeTruthy();
    expect(within(back).getByRole('region', { name: 'Tracklist' })).toBeTruthy();
    expect(centred('Albums')).toBe('Album Two by Gamma Ray, 2 of 2');
  });

  it('remembers the album Grid choice in localStorage', async () => {
    await renderLibrary();
    await openGammaRay();
    fireEvent.click(screen.getByRole('button', { name: 'Grid' }));
    expect(localStorage.getItem('library.view')).toBe('grid');
    // The album flow gives way to the album grid.
    expect(screen.queryByRole('region', { name: 'Albums' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Open One' })).toBeTruthy();
    cleanup();
    await renderLibrary();
    // Grid persisted: drilling in again shows the grid with Grid pressed.
    fireEvent.click(screen.getByRole('button', { name: /Gamma Ray artwork/ }));
    expect(screen.getByRole('button', { name: 'Grid' }).getAttribute('aria-pressed')).toBe('true');
  });

  it('All artists, Escape and Backspace return from the album flow to the artist grid', async () => {
    await renderLibrary();
    await openGammaRay();
    fireEvent.click(screen.getByRole('button', { name: /All artists/ }));
    expect(screen.queryByRole('region', { name: 'Albums' })).toBeNull();
    expect(screen.getByRole('button', { name: /Gamma Ray artwork/ })).toBeTruthy();

    for (const key of ['Escape', 'Backspace']) {
      const albums = await openGammaRay();
      expect(document.activeElement).toBe(albums);
      fireEvent.keyDown(albums, { key });
      expect(screen.queryByRole('region', { name: 'Albums' })).toBeNull();
      expect(screen.getByRole('button', { name: /Gamma Ray artwork/ })).toBeTruthy();
    }
  });

  it('browser Back returns to the artist grid, and a deep link opens the album flow', async () => {
    await renderLibrary();
    await openGammaRay();
    fireEvent.click(screen.getByRole('button', { name: 'history back' }));
    expect(screen.queryByRole('region', { name: 'Albums' })).toBeNull();
    expect(screen.getByRole('button', { name: /Gamma Ray artwork/ })).toBeTruthy();

    cleanup();
    await renderLibrary(['/library', '/library?artist=Beta%20Choir']);
    expect(centred('Albums')).toBe('Album Loose by Beta Choir, 1 of 1');
    fireEvent.click(screen.getByRole('button', { name: 'history back' }));
    expect(screen.queryByRole('region', { name: 'Albums' })).toBeNull();
    expect(screen.getByRole('button', { name: /Beta Choir artwork/ })).toBeTruthy();
  });

  it('Escape on the turned sleeve only lays it face up again: the albums and the centred one stay', async () => {
    await renderLibrary();
    const albums = await openGammaRay();
    fireEvent.keyDown(albums, { key: 'Enter' });
    const back = await screen.findByRole('group', { name: 'One, back cover' });
    fireEvent.keyDown(within(back).getByRole('heading', { name: 'One' }), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('group', { name: 'One, back cover' })).toBeNull(), { timeout: 2000 });
    expect(screen.getByRole('region', { name: 'Albums' })).toBeTruthy();
    expect(centred('Albums')).toBe('Album One by Gamma Ray, 1 of 2');
    // Focus comes back in the effect after the back face unmounts.
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('region', { name: 'Albums' })));
  });

  it('after clicking a side sleeve, focus survives the sleeve leaving the window', () => {
    render(<ManyHarness />);
    const stage = screen.getByRole('region', { name: 'Many' });
    const sleeve = screen.getByRole('button', { name: 'Item 2' });
    sleeve.focus(); // a real mouse click focuses the sleeve
    fireEvent.click(sleeve);
    for (let i = 0; i < 12; i += 1) fireEvent.keyDown(document.activeElement!, { key: 'ArrowRight' });
    expect(stage.contains(document.activeElement)).toBe(true);
    expect(centred('Many')).toBe('Item 14');
  });

  it('after clicking the centre sleeve, focus survives the sleeve leaving the window', () => {
    const activated: number[] = [];
    render(<ManyHarness onActivate={(at) => activated.push(at)} />);
    const stage = screen.getByRole('region', { name: 'Many' });
    const sleeve = screen.getByRole('button', { name: 'Item 0' });
    sleeve.focus(); // a real mouse click focuses the sleeve
    fireEvent.click(sleeve);
    expect(activated).toEqual([0]);
    for (let i = 0; i < 12; i += 1) fireEvent.keyDown(document.activeElement!, { key: 'ArrowRight' });
    expect(stage.contains(document.activeElement)).toBe(true);
    expect(centred('Many')).toBe('Item 12');
  });

  it('All artists pops the drill-in entry: browser Back does not re-open the artist and history does not grow', async () => {
    await renderLibrary(['/elsewhere', '/library']);
    for (let trip = 0; trip < 2; trip += 1) {
      await openGammaRay();
      expect(screen.getByTestId('url').textContent).toBe('/library?artist=Gamma+Ray');
      fireEvent.click(screen.getByRole('button', { name: /All artists/ }));
      expect(screen.queryByRole('region', { name: 'Albums' })).toBeNull();
      expect(screen.getByTestId('url').textContent).toBe('/library');
    }
    fireEvent.click(screen.getByRole('button', { name: 'history back' }));
    expect(screen.getByTestId('url').textContent).toBe('/elsewhere');
    expect(screen.queryByRole('region', { name: 'Albums' })).toBeNull();
  });

  it('All artists on a deep link clears the artist in place', async () => {
    await renderLibrary(['/elsewhere', '/library?artist=Beta%20Choir']);
    fireEvent.click(screen.getByRole('button', { name: /All artists/ }));
    expect(screen.getByTestId('url').textContent).toBe('/library');
    fireEvent.click(screen.getByRole('button', { name: 'history back' }));
    expect(screen.getByTestId('url').textContent).toBe('/elsewhere');
  });

  it('a plain vertical wheel pans the album flow, releases the page at either end, and horizontal and Shift+wheel still pan', async () => {
    await renderLibrary();
    const flow = await openGammaRay();

    // Scroll down/forward moves to the next cover and consumes the event.
    const down = new WheelEvent('wheel', { deltaY: 120, bubbles: true, cancelable: true });
    act(() => { flow.dispatchEvent(down); });
    expect(down.defaultPrevented).toBe(true);
    expect(centred('Albums')).toBe('Album Two by Gamma Ray, 2 of 2');

    // Scroll up/back moves to the previous cover.
    const up = new WheelEvent('wheel', { deltaY: -120, bubbles: true, cancelable: true });
    act(() => { flow.dispatchEvent(up); });
    expect(up.defaultPrevented).toBe(true);
    expect(centred('Albums')).toBe('Album One by Gamma Ray, 1 of 2');

    // At the first cover, scrolling back does not preventDefault: the page scrolls, no trap.
    const pastStart = new WheelEvent('wheel', { deltaY: -120, bubbles: true, cancelable: true });
    act(() => { flow.dispatchEvent(pastStart); });
    expect(pastStart.defaultPrevented).toBe(false);
    expect(centred('Albums')).toBe('Album One by Gamma Ray, 1 of 2');

    // At the last cover, scrolling forward does not preventDefault and never moves past the end.
    fireEvent.keyDown(flow, { key: 'End' });
    expect(centred('Albums')).toBe('Album Two by Gamma Ray, 2 of 2');
    const pastEnd = new WheelEvent('wheel', { deltaY: 120, bubbles: true, cancelable: true });
    act(() => { flow.dispatchEvent(pastEnd); });
    expect(pastEnd.defaultPrevented).toBe(false);
    expect(centred('Albums')).toBe('Album Two by Gamma Ray, 2 of 2');

    // Horizontal wheel and Shift+wheel still pan.
    fireEvent.keyDown(flow, { key: 'Home' });
    const horizontal = new WheelEvent('wheel', { deltaX: 120, bubbles: true, cancelable: true });
    act(() => { flow.dispatchEvent(horizontal); });
    expect(horizontal.defaultPrevented).toBe(true);
    expect(centred('Albums')).toBe('Album Two by Gamma Ray, 2 of 2');

    const shift = new WheelEvent('wheel', { deltaY: -120, shiftKey: true, bubbles: true, cancelable: true });
    act(() => { flow.dispatchEvent(shift); });
    expect(shift.defaultPrevented).toBe(true);
    expect(centred('Albums')).toBe('Album One by Gamma Ray, 1 of 2');
  });

  it('the Next arrow hands focus to the album flow when it disables itself at the end', async () => {
    await renderLibrary();
    const albums = await openGammaRay();
    const next = screen.getAllByRole('button', { name: 'Next' })[0];
    next.focus();
    fireEvent.click(next);
    expect((next as HTMLButtonElement).disabled).toBe(true);
    expect(document.activeElement).toBe(albums);
  });
});

describe('Library singles bucket', () => {
  it('names the singletons card "Singles & loose tracks" and does not count it as an album', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [
        {
          name: 'Gamma Ray',
          albums: [
            album({ album_id: 3, album: 'One', aldir: '/g/1', year: 1999 }),
            album({ album: 'Singles & loose tracks', year: 0, singles_bucket: true }),
          ],
        },
      ],
      stats: { artists: 1, albums: 1, tracks: 6 },
      library_version: 1,
    } as LibraryResponse);
    render(<MemoryRouter initialEntries={['/library']}><Library /></MemoryRouter>);
    await act(async () => {});
    expect(screen.getByText('1 album - 6 tracks')).toBeTruthy();
    const albums = await openGammaRay();
    fireEvent.keyDown(albums, { key: 'End' });
    // Screen readers hear it without the "Album" prefix a real album gets.
    expect(screen.getByRole('button', { name: 'Singles & loose tracks by Gamma Ray, 2 of 2' }).getAttribute('aria-current')).toBe('true');
    expect(screen.getByRole('button', { name: 'Album One by Gamma Ray, 1 of 2' })).toBeTruthy();
  });
});
