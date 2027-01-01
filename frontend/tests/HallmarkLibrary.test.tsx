import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router';
import Library from '../src/views/Library';
import { apiGet } from '../src/lib/api';
import { getStats } from '../src/api/client';
import { getAlbumTracks } from '../src/api/client';
import type { LibraryAlbum, LibraryResponse } from '../src/types/api';

// Hallmark Library redesign: crate browser, toggles that announce their state, the header shelf
// kept decorative, and the sleeve flip whose hidden face is inert. A Grid tile opens its album in
// Cover Flow, turned over in place (the back cover is a group named "<title>, back cover").
vi.mock('../src/lib/api', () => ({ apiGet: vi.fn() }));
vi.mock('../src/api/client', () => ({
  getRecentAlbums: vi.fn(() => Promise.resolve({ count: 0, albums: [] })),
  getArtistImageUrl: vi.fn(() => new Promise(() => {})),
  getAlbumTracks: vi.fn(() => Promise.resolve({ tracks: [] })),
  getStats: vi.fn(() => new Promise(() => {})),
}));

const album = (overrides: Partial<LibraryAlbum>): LibraryAlbum => ({
  album_id: 0,
  album: '',
  albumartist: 'Radiohead',
  year: 1997,
  mb_albumid: '',
  mb_releasegroupid: 'rg',
  aldir: '',
  track_count: 12,
  not_imported: 0,
  ...overrides,
});

const styles = readFileSync(join(__dirname, '../src/styles.css'), 'utf8');

// These cover the crate grid, now the alternate view behind the Cover Flow / Grid toggle.
// These cover the artist grid (the List view); the record-store crates have their own tests.
beforeEach(() => {
  localStorage.setItem('library.view', 'grid');
  localStorage.setItem('library.browse', 'list');
});
afterEach(cleanup);

async function renderLibrary() {
  vi.mocked(apiGet).mockResolvedValue({
    ok: true,
    reconciled: true,
    artists: [
      { name: 'Radiohead', albums: [album({ album_id: 5, album: 'OK Computer', aldir: '/music/a' })] },
      { name: 'Air', albums: [album({ album_id: 6, album: 'Moon Safari', albumartist: 'Air', aldir: '/music/b' })] },
    ],
    stats: { artists: 2, albums: 2, tracks: 24 },
    library_version: 3,
  } as LibraryResponse);
  vi.mocked(getStats).mockResolvedValue({ artists: 2, albums: 2, tracks: 24 });
  render(<MemoryRouter><Library /></MemoryRouter>);
  await act(async () => {});
}

const FIX_LINKS = /Manage on Import|Missing MusicBrainz IDs|Fix missing IDs|Acquire missing|Remove from Library|Replace|Track Cleanup|Import files|Repair recording IDs|Fetch art|Fix art|Merge split album/;
const REVIEW_TEXT = /to review|need review|Needs attention|with review items|No review issues|Recording IDs OK|Needs IDs|In review queue|Review information|\d+ missing\b|not imported|Art (local|missing|broken|repair)|Clean\b/;

async function openAlbum(name: string) {
  const tile = screen.getAllByRole('article').find((t) => within(t).queryByRole('heading', { name }))!;
  const trigger = within(tile).getByRole('button', { name: `Open ${name}` });
  trigger.focus();
  fireEvent.click(trigger);
  return { trigger, dialog: await screen.findByRole('group', { name: `${name}, back cover` }) };
}

describe('Hallmark Library', () => {
  it('keeps each header count a single text node', async () => {
    await renderLibrary();
    expect(screen.getByText('2 artists', { exact: true })).toBeTruthy();
    expect(screen.getByText('2 albums', { exact: true })).toBeTruthy();
    expect(screen.getByText('24 tracks', { exact: true })).toBeTruthy();
  });

  it('is browse-only: no repair block, no issue filters or sorts, and initial tabs report aria-pressed', async () => {
    await renderLibrary();
    expect(screen.queryByRole('region', { name: 'Next repair' })).toBeNull();
    expect(screen.queryByRole('group', { name: 'Filter the library by issue' })).toBeNull();
    expect(document.body.textContent).not.toMatch(/Needs attention first|Most issues/);

    const tabs = screen.getByRole('group', { name: 'Artists by initial' });
    const r = within(tabs).getByRole('button', { name: 'R' });
    expect(r.getAttribute('aria-pressed')).toBe('false');
    fireEvent.click(r);
    expect(r.getAttribute('aria-pressed')).toBe('true');
    expect(within(tabs).getByRole('button', { name: 'Q' })).toHaveProperty('disabled', true);
  });

  it('files artists under crate divider tabs when sorted A to Z', async () => {
    await renderLibrary();
    expect(screen.getByRole('heading', { name: 'A', level: 3 })).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'R', level: 3 })).toBeTruthy();
  });

  it('shows no fix links and no review indicators, even for an album with issues', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{ name: 'Radiohead', albums: [album({ album_id: 5, album: 'OK Computer', aldir: '/music/a', mb_releasegroupid: '', not_imported: 2, missing: 1, pending_review: true })] }],
      stats: { artists: 1, albums: 1, tracks: 12 },
      library_version: 3,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});
    expect(document.body.textContent).not.toMatch(REVIEW_TEXT);
    expect(screen.queryByRole('button', { name: FIX_LINKS })).toBeNull();
    expect(screen.queryByRole('link', { name: FIX_LINKS })).toBeNull();

    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));
    expect(document.body.textContent).not.toMatch(REVIEW_TEXT);
    const tile = screen.getAllByRole('article').find((t) => within(t).queryByRole('heading', { name: 'OK Computer' }))!;
    expect(within(tile).getAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual(['Open OK Computer']);

    const { dialog } = await openAlbum('OK Computer');
    expect(dialog.textContent).not.toMatch(REVIEW_TEXT);
    expect(within(dialog).queryByRole('button', { name: FIX_LINKS })).toBeNull();
    expect(within(dialog).getAllByRole('button').map((b) => b.textContent?.replace('↺', ''))).toEqual(['Flip to cover']);
  });

  it('flips the album open from its sleeve and back: focus lands on the title, the cover face is inert, focus returns', async () => {
    await renderLibrary();
    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));
    const { dialog } = await openAlbum('OK Computer');
    expect(screen.queryByRole('dialog')).toBeNull();
    const heading = within(dialog).getByRole('heading', { name: 'OK Computer' });
    await waitFor(() => expect(document.activeElement).toBe(heading));
    const front = dialog.querySelector('.flip-front')!;
    expect(front.getAttribute('aria-hidden')).toBe('true');
    expect(front.hasAttribute('inert')).toBe(true);
    // Flip to cover turns the sleeve back over, then focus returns to the shelf.
    fireEvent.click(within(dialog).getByRole('button', { name: 'Flip to cover' }));
    expect(dialog.querySelector('.flip-inner')!.classList.contains('is-closing')).toBe(true);
    await waitFor(() => expect(screen.queryByRole('group', { name: /back cover/ })).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('region', { name: 'Albums' })));
  });

  it('prints one disc as two unlabelled columns (no invented sides), marking only missing tracks', async () => {
    const track = (n: number, extra = {}) => ({ id: n, track: n, disc: 1, title: `Song ${n}`, length: 185, path: `/music/a/${n}.flac`, mb_trackid: '', ...extra });
    vi.mocked(getAlbumTracks).mockResolvedValueOnce({ ok: true, album_id: 5, tracks: [track(1), track(2), track(3, { missing: true, status: 'missing_file' }), track(4, { status: 'not_imported' }), track(5)] } as never);
    await renderLibrary();
    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));
    const { dialog } = await openAlbum('OK Computer');
    await within(dialog).findByText('Song 1');
    expect(within(dialog).queryByRole('heading', { name: /Side|Disc/ })).toBeNull();
    const columns = dialog.querySelectorAll('.sleeve-side');
    expect([...columns].map((c) => within(c as HTMLElement).getAllByRole('listitem').length)).toEqual([3, 2]);
    const missing = within(dialog).getByText('Song 3').closest('li')!;
    expect(missing.classList.contains('is-missing')).toBe(true);
    expect(within(missing).getByText('missing')).toBeTruthy();
    expect(within(dialog).getAllByText('missing')).toHaveLength(1);
    expect(within(dialog).getAllByText('3:05')).toHaveLength(5);
    expect(within(dialog).getByText('Total time 15:25')).toBeTruthy();
  });

  it('exposes no banner/contentinfo landmark inside the back cover (WCAG 1.3.1)', async () => {
    await renderLibrary();
    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));
    const { dialog } = await openAlbum('OK Computer');
    // The sleeve's visual header/footer are decorative dialog chrome, not page landmarks:
    // a stray banner/contentinfo here duplicates the Shell's and misreads the structure for AT.
    expect(within(dialog).queryByRole('banner')).toBeNull();
    expect(within(dialog).queryByRole('contentinfo')).toBeNull();
    expect(dialog.querySelector('header')).toBeNull();
    expect(dialog.querySelector('footer')).toBeNull();
    // The title, Close control and sleeve foot still render; only the landmark roles are dropped.
    expect(within(dialog).getByRole('heading', { name: 'OK Computer' })).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Flip to cover' })).toBeTruthy();
    expect(within(dialog).getByText('12 tracks', { exact: true })).toBeTruthy();
  });

  it('prints the back cover on the sleeve paper in a plain jacket, never over a blurred copy of the art', async () => {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{ name: 'Radiohead', albums: [
        album({ album_id: 5, album: 'OK Computer', aldir: '/music/a' }),
        album({ album_id: 0, album: 'Loose Folder', aldir: '/music/b' }),
      ] }],
      stats: { artists: 1, albums: 2, tracks: 24 },
      library_version: 3,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});
    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));

    // An album with art and one without get the same back: no image behind the print at all.
    let { dialog } = await openAlbum('OK Computer');
    expect(dialog.querySelector('.flip-front img')).toBeTruthy();
    expect(dialog.querySelector('.flip-back img')).toBeNull();
    expect(dialog.querySelector('.flip-back')!.classList.contains('has-art')).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: /Back to Grid/ }));
    await waitFor(() => expect(screen.queryByRole('group', { name: /back cover/ })).toBeNull());

    ({ dialog } = await openAlbum('Loose Folder'));
    expect(dialog.querySelector('.flip-back img')).toBeNull();
  });

  it('flip button: text on desktop and tablet, icon only with a 44px target and the same name on a phone sleeve (never on a touch tablet)', async () => {
    await renderLibrary();
    fireEvent.click(await screen.findByRole('button', { name: /Radiohead/ }));
    const { dialog } = await openAlbum('OK Computer');
    const flip = within(dialog).getByRole('button', { name: 'Flip to cover' });
    // The name and tooltip never depend on the visible label, which the phone CSS hides.
    expect(flip.getAttribute('aria-label')).toBe('Flip to cover');
    expect(flip.getAttribute('title')).toBe('Flip to cover');
    expect(flip.querySelector('.sleeve-flip-label')?.textContent).toBe('Flip to cover');
    expect(flip.querySelector('.sleeve-flip-icon')?.getAttribute('aria-hidden')).toBe('true');
    // jsdom cannot evaluate container queries, so the CSS contract is pinned here and measured in e2e.
    expect(styles).toMatch(/\.sleeve-flip-icon \{\s*display: none;\s*\}\s*(?:\/\*[\s\S]*?\*\/\s*)?@media \(max-width: 39\.99rem\), \(pointer: coarse\) and \(max-height: 30rem\) \{\s*@container \(max-width: 22rem\) \{/);
    const phone = styles.slice(styles.indexOf('@media (max-width: 39.99rem), (pointer: coarse) and (max-height: 30rem) {'));
    expect(phone).toMatch(/\.sleeve-flip-button \{[^}]*min-width: 2\.75rem;[^}]*min-height: 2\.75rem;/);
    expect(phone).toMatch(/\.sleeve-flip-icon \{[^}]*display: inline;/);
    expect(phone).toMatch(/\.sleeve-flip-label \{[^}]*position: absolute;[^}]*clip-path: inset\(50%\);/);
  });

  it('keeps the sleeve square, scrolls long tracklists inside it, and crossfades under reduced motion', () => {
    expect(styles).toMatch(/\.flip-card \{[^}]*aspect-ratio: 1;/);
    expect(styles).toMatch(/\.sleeve-body \{[^}]*min-height: 0;[^}]*overflow-y: auto;/);
    expect(styles).toMatch(/\.flip-inner \{[^}]*transform-style: preserve-3d/);
    expect(styles).toMatch(/@keyframes sleeve-flip\s*\{\s*from \{ transform: rotateY\(0deg\); \}\s*to \{ transform: rotateY\(180deg\); \}/);
    expect(styles).toMatch(/@keyframes sleeve-unflip\s*\{\s*from \{ transform: rotateY\(180deg\); \}\s*to \{ transform: rotateY\(0deg\); \}/);
    expect(styles).toMatch(/prefers-reduced-motion: reduce\)\s*\{\s*\.flip-inner,\s*\.flip-back\s*\{\s*animation: sleeve-fade 180ms ease-out both;\s*transform: none;/);
  });
});
