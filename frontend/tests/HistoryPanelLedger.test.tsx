// Recently Imported ledger: rows grouped by calendar day, sleeves from the existing art
// endpoints, and the first page only until "Show more" (a full 100-entry record was 10,000px).
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getRecentImports: vi.fn(),
    getAiMatchHistory: vi.fn(async () => ({ history: [] })),
    clearRecentImports: vi.fn(),
    getSetupStatus: vi.fn(async () => ({ integrations: { ai: { configured: false, required: false } } })),
  };
});

import * as client from '../src/api/client';
import { HISTORY_PAGE_SIZE, HistoryPanel } from '../src/features/history/HistoryPanel';

const mocked = vi.mocked(client);
const now = Math.floor(Date.now() / 1000);
const DAY = 86_400;
const RG = '0c4d5e6f-1111-2222-3333-444455556666';

function entry(i: number, ts: number) {
  return { album: `Album ${i}`, artist: `Artist ${i}`, year: 2000, mb_albumid: '', imported_at: ts, original_path: `/music/a${i}`, album_id: i + 1, mb_releasegroupid: RG };
}

const renderPanel = () =>
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HistoryPanel /></QueryClientProvider>);

afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('Recently Imported ledger', () => {
  it('groups rows under Today / Yesterday and states the album count once', async () => {
    mocked.getRecentImports.mockResolvedValue({ imports: [entry(0, now), entry(1, now - 1), entry(2, now - DAY)] } as never);
    renderPanel();
    const today = await screen.findByRole('region', { name: 'Today' });
    expect(within(today).getAllByRole('listitem')).toHaveLength(2);
    expect(within(screen.getByRole('region', { name: 'Yesterday' })).getByText('Album 2')).toBeTruthy();
    expect(screen.getByText(/3 albums that entered the library/)).toBeTruthy();
    // One heading names the section; the old duplicate "Recently imported (n)" bar is gone.
    expect(screen.getAllByText('Recently imported')).toHaveLength(1);
  });

  it('shows the cover from the library album art endpoint', async () => {
    mocked.getRecentImports.mockResolvedValue({ imports: [entry(0, now)] } as never);
    const { container } = renderPanel();
    await screen.findByText('Album 0');
    expect(container.querySelector('img.ops-sleeve-img')?.getAttribute('src')).toBe('/api/albums/1/art');
  });

  it('an older entry without album_id uses art_album_id, and with neither keeps the blank sleeve', async () => {
    const old = { album: 'Old', artist: 'A', year: 2000, mb_albumid: 'x', imported_at: now, art_album_id: 5 };
    const bare = { album: 'Bare', artist: 'B', year: 2000, mb_albumid: 'y', imported_at: now - 1 };
    mocked.getRecentImports.mockResolvedValue({ imports: [old, bare] } as never);
    const { container } = renderPanel();
    await screen.findByText('Old');
    const imgs = container.querySelectorAll('img.ops-sleeve-img');
    expect(imgs).toHaveLength(1);
    expect(imgs[0].getAttribute('src')).toBe('/api/albums/5/art');
  });

  it('an older entry whose albums have differing art loads its folder cover through /api/disk-art', async () => {
    const cover = '/music/Bob Marley/Songs of Freedom/albumart.jpg';
    const amb = { album: 'Amb', artist: 'A', year: 2000, mb_albumid: 'z', imported_at: now, art_disk_path: cover };
    mocked.getRecentImports.mockResolvedValue({ imports: [amb] } as never);
    const { container } = renderPanel();
    await screen.findByText('Amb');
    expect(container.querySelector('img.ops-sleeve-img')?.getAttribute('src'))
      .toBe(`/api/disk-art?path=${encodeURIComponent(cover)}`);
  });

  it('shows the first page only, then reveals more on request', async () => {
    const many = Array.from({ length: 60 }, (_, i) => entry(i, now - i));
    mocked.getRecentImports.mockResolvedValue({ imports: many } as never);
    renderPanel();
    await screen.findByText('Album 0');
    expect(screen.queryByText(`Album ${HISTORY_PAGE_SIZE}`)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: `Show ${HISTORY_PAGE_SIZE} more (${60 - HISTORY_PAGE_SIZE} not shown)` }));
    expect(screen.getByText(`Album ${HISTORY_PAGE_SIZE}`)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Show 10 more \(10 not shown\)/ }));
    expect(screen.getByText('Album 59')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Show .* more/ })).toBeNull();
  });

  it('keeps the empty state and hides Clear when nothing has been imported', async () => {
    mocked.getRecentImports.mockResolvedValue({ imports: [] } as never);
    renderPanel();
    await screen.findByText('No entries yet.');
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull();
  });
});
