/**
 * Record-store artwork stand-ins: one shared system (src/components/SleeveArt.tsx). Real art first;
 * the ivory jacket (album) or oxblood card (artist) only once every real URL is missing or broken;
 * real names printed as live text; the bundled WebPs only, never a remote request.
 */
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router';
import { AlbumPlaceholder, ArtistPlaceholder, ARTWORK_PLACEHOLDERS, Artwork, SleeveArt, printScale } from '../src/components/SleeveArt';
import Library from '../src/views/Library';
import { apiGet } from '../src/lib/api';
import { getArtistImageUrl } from '../src/api/client';
import type { LibraryAlbum, LibraryResponse } from '../src/types/api';

vi.mock('../src/lib/api', () => ({ apiGet: vi.fn() }));
vi.mock('../src/api/client', () => ({
  getRecentAlbums: vi.fn(() => Promise.resolve({ count: 0, albums: [] })),
  getArtistImageUrl: vi.fn(() => new Promise(() => {})),
  getAlbumTracks: vi.fn(() => new Promise(() => {})),
  getStats: vi.fn(() => new Promise(() => {})),
}));

afterEach(cleanup);

const albumFallback = <AlbumPlaceholder artist="10X" title="47" />;
const frame = (src: string, fallbackSrc = '') => (
  <Artwork className="h-40 w-40" fallback={albumFallback} fallbackSrc={fallbackSrc} label="47 cover" src={src} />
);

describe('Artwork: real art first, the placeholder only when none loads', () => {
  it.each([[''], ['   ']])('shows the jacket straight away for a missing or blank URL (%j)', (src) => {
    const { container } = render(frame(src));
    expect(container.querySelector('img')).toBeNull();
    expect(screen.getByTestId('sleeve-placeholder')).toBeTruthy();
  });

  it('shows a genuine image with no placeholder behind it, even while it is still loading', () => {
    const { container } = render(frame('/api/albums/5/art?v=3'));
    const img = container.querySelector('img')!;
    expect(img.getAttribute('src')).toBe('/api/albums/5/art?v=3');
    expect(img.getAttribute('loading')).toBe('lazy');
    expect(img.getAttribute('alt')).toBe('47 cover');
    expect(screen.queryByTestId('sleeve-placeholder')).toBeNull();
  });

  it('tries the next source when an image breaks, then the jacket, and never loops', () => {
    const { container, rerender } = render(frame('/a', '/b'));
    fireEvent.error(container.querySelector('img')!);
    expect(container.querySelector('img')?.getAttribute('src')).toBe('/b');
    fireEvent.error(container.querySelector('img')!);
    expect(container.querySelector('img')).toBeNull();
    expect(screen.getByTestId('sleeve-placeholder')).toBeTruthy();
    // The same broken URLs again (a re-render): no retry, so no request or error storm.
    rerender(frame('/a', '/b'));
    expect(container.querySelector('img')).toBeNull();
  });

  it('ignores an error from an image whose source has already moved on', () => {
    const { container } = render(frame('/a', '/b'));
    const img = container.querySelector('img')!;
    fireEvent.error(img);
    expect(img.getAttribute('src')).toBe('/b');
    img.setAttribute('src', '/a'); // a late error event for the first URL
    fireEvent.error(img);
    img.setAttribute('src', '/b');
    expect(screen.queryByTestId('sleeve-placeholder')).toBeNull();
  });

  it('swaps the placeholder for real art as soon as a new (or cache-busted) URL arrives', () => {
    const { container, rerender } = render(frame('/api/albums/5/art?v=1'));
    fireEvent.error(container.querySelector('img')!);
    expect(screen.getByTestId('sleeve-placeholder')).toBeTruthy();
    rerender(frame('/api/albums/5/art?v=2'));
    expect(container.querySelector('img')?.getAttribute('src')).toBe('/api/albums/5/art?v=2');
    expect(screen.queryByTestId('sleeve-placeholder')).toBeNull();
  });
});

describe('AlbumPlaceholder', () => {
  it('prints 47 and 10X on the jacket: the whole title, never a lone giant initial', () => {
    render(<AlbumPlaceholder artist="10X" title="47" />);
    const jacket = screen.getByTestId('sleeve-placeholder');
    expect(jacket.classList.contains('art-ph-album')).toBe(true);
    expect(jacket.querySelector('.art-ph-title')?.textContent).toBe('47');
    expect(jacket.querySelector('.art-ph-title')?.getAttribute('data-scale')).toBe('xs');
    expect(jacket.querySelector('.art-ph-by')?.textContent).toBe('10X');
    // Decorative print; the screen reader hears one short label.
    expect(jacket.querySelector('.art-ph-print')?.getAttribute('aria-hidden')).toBe('true');
    expect(within(jacket).getByText('No cover art').className).toContain('sr-only');
    expect(jacket.querySelector('img, svg')).toBeNull();
  });

  it('keeps metadata as written: punctuation, case, non-Latin scripts, direction set by the text', () => {
    const { rerender } = render(<AlbumPlaceholder artist="坂本龍一" title="async" />);
    expect(screen.getByText('async').textContent).toBe('async');
    expect(screen.getByText('坂本龍一').getAttribute('dir')).toBe('auto');
    rerender(<AlbumPlaceholder artist="فيروز" title="...Baby One More Time!?" />);
    expect(screen.getByText('...Baby One More Time!?')).toBeTruthy();
    expect(screen.getByText('فيروز').getAttribute('dir')).toBe('auto');
  });

  it('prints nothing for an unknown title or artist (no invented metadata)', () => {
    render(<AlbumPlaceholder artist="  " title="" />);
    const jacket = screen.getByTestId('sleeve-placeholder');
    expect(jacket.querySelector('.art-ph-print')).toBeNull();
    expect(within(jacket).getByText('No cover art')).toBeTruthy();
  });
});

describe('ArtistPlaceholder', () => {
  it('is an image named for the missing photo, printed with the real name', () => {
    render(<ArtistPlaceholder label="10X artwork, no photo" name="10X" />);
    const card = screen.getByRole('img', { name: '10X artwork, no photo' });
    expect(card.classList.contains('art-ph-artist')).toBe(true);
    expect(card.textContent).toBe('10X');
    expect(card.querySelector('img, svg')).toBeNull();
  });
});

describe('printScale', () => {
  it('sets the same name the same way every time, from its length', () => {
    expect(printScale('47')).toBe('xs');
    expect(printScale('10X')).toBe('xs');
    expect(printScale('Radiohead')).toBe('m');
    expect(printScale('坂本龍一')).toBe('s'); // four wide characters set like eight Latin ones
    expect(printScale('The Rise and Fall of Ziggy Stardust')).toBe('l');
    expect(printScale('A'.repeat(120))).toBe('xl');
    expect(printScale('47')).toBe(printScale('47'));
  });
});

describe('SleeveArt (Workbench and job sleeves)', () => {
  it('falls back to the ivory jacket, not the old record-out-of-sleeve drawing', () => {
    const { container } = render(<SleeveArt size={40} sources={[]} />);
    expect(container.querySelector('[data-testid="sleeve-placeholder"]')).toBeTruthy();
    expect(container.querySelector('svg')).toBeNull();
  });
});

describe('placeholder assets', () => {
  const dir = resolve(__dirname, '../public/assets/record-store/placeholders');
  const expected: Record<string, string> = {
    'album-placeholder-ivory.webp': '874c61e709767c361ca84c29309d00dcfa3a82ea85e175cef5e4f9a9cdd09831',
    'album-placeholder-ivory-small.webp': '72d2c721e7251719f7a25c1a591ca8572148f9f4429cc22ff6dbd24a1a3bad91',
    'artist-placeholder-oxblood.webp': '0f14dbda3f103379af70e2adf0f6ff2e9a456c5b309fe0cf8ba2fbe55797bdf9',
    'artist-placeholder-oxblood-small.webp': 'e08c31e43b3798d964aacebda221fca362e2e3fa73654b4cf6d90ad82730633f',
  };

  it('bundles the supplied WebPs unchanged and points only at local /assets/ paths', () => {
    for (const [file, sha] of Object.entries(expected)) {
      expect(createHash('sha256').update(readFileSync(resolve(dir, file))).digest('hex')).toBe(sha);
    }
    for (const url of Object.values(ARTWORK_PLACEHOLDERS)) {
      expect(url).toMatch(/^\/assets\/record-store\/placeholders\/[a-z-]+\.webp$/);
      expect(expected[url.split('/').pop()!]).toBeTruthy();
    }
  });

  it('uses the right texture per variant, and the 256px ones in small frames', () => {
    const css = readFileSync(resolve(__dirname, '../src/styles.css'), 'utf8');
    expect(css).toMatch(/\.art-ph-album \.art-ph-face \{[^}]*album-placeholder-ivory\.webp/);
    expect(css).toMatch(/\.art-ph-artist \.art-ph-face \{[^}]*artist-placeholder-oxblood\.webp/);
    expect(css).toMatch(/@container \(max-width: 8rem\) \{[\s\S]*?album-placeholder-ivory-small\.webp[\s\S]*?artist-placeholder-oxblood-small\.webp/);
    expect(css).not.toMatch(/lib-sleeve-initial|ops-sleeve-blank|\.lib-groove/);
  });
});

describe('Library artist header', () => {
  const album = (overrides: Partial<LibraryAlbum>): LibraryAlbum => ({
    album_id: 0, album: '', albumartist: '10X', year: 2024, mb_albumid: '', mb_releasegroupid: '', aldir: '', track_count: 1, not_imported: 0, ...overrides,
  });
  beforeEach(() => {
    localStorage.setItem('library.view', 'grid');
    localStorage.setItem('library.browse', 'list');
  });

  async function openArtist() {
    vi.mocked(apiGet).mockResolvedValue({
      ok: true,
      reconciled: true,
      artists: [{ name: '10X', albums: [album({ album: '47', aldir: '/music/10X/47' })] }],
      stats: { artists: 1, albums: 1, tracks: 1 },
      library_version: 1,
    } as LibraryResponse);
    render(<MemoryRouter><Library /></MemoryRouter>);
    await act(async () => {});
    fireEvent.click(await screen.findByRole('button', { name: /10X/ }));
    await act(async () => {});
  }

  it('10X / 47: the oxblood card and the jacket reading 47', async () => {
    vi.mocked(getArtistImageUrl).mockResolvedValue({ ok: false });
    await openArtist();
    expect(screen.getByRole('img', { name: '10X artwork, no photo' }).textContent).toBe('10X');
    const tile = screen.getAllByRole('article').find((t) => within(t).queryByRole('heading', { name: '47' }))!;
    expect(within(tile).getByTestId('sleeve-placeholder').querySelector('.art-ph-title')?.textContent).toBe('47');
    expect(screen.queryByTestId('artist-photo-credit')).toBeNull();
  });

  it('credits a licensed photo, linking only a web address', async () => {
    vi.mocked(getArtistImageUrl).mockResolvedValue({
      ok: true,
      url: '/api/artist-image-cache/abc?v=1',
      source: 'wikimedia',
      license: 'CC BY-SA 4.0',
      attribution: 'Jane Doe',
      source_url: 'https://commons.wikimedia.org/wiki/File:Example.jpg',
    });
    await openArtist();
    const credit = await screen.findByTestId('artist-photo-credit');
    expect(credit.textContent).toBe('Photo: Jane Doe · CC BY-SA 4.0');
    const link = within(credit).getByRole('link');
    expect(link.getAttribute('href')).toBe('https://commons.wikimedia.org/wiki/File:Example.jpg');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
  });

  it('never links a non-web source URL, and shows no credit for an uncredited image', async () => {
    vi.mocked(getArtistImageUrl).mockResolvedValue({ ok: true, url: '/x', license: 'CC0', source_url: 'javascript:alert(1)' });
    await openArtist();
    const credit = await screen.findByTestId('artist-photo-credit');
    expect(within(credit).queryByRole('link')).toBeNull();
    cleanup();
    vi.mocked(getArtistImageUrl).mockResolvedValue({ ok: true, url: '/x', source: 'local' });
    await openArtist();
    expect(screen.queryByTestId('artist-photo-credit')).toBeNull();
  });
});
