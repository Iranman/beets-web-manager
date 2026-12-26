// Recently Imported: behaviour the ledger redesign must keep (Clear confirm, failed load,
// MusicBrainz link, AI section, <time> semantics, unknown dates).
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getRecentImports: vi.fn(),
    getAiMatchHistory: vi.fn(async () => ({ history: [] })),
    clearRecentImports: vi.fn(async () => ({})),
    getSetupStatus: vi.fn(async () => ({ integrations: { ai: { configured: false, required: false } } })),
  };
});

import * as client from '../src/api/client';
import { HistoryPanel } from '../src/features/history/HistoryPanel';

const mocked = vi.mocked(client);
const now = Math.floor(Date.now() / 1000);
const MBID = '11111111-2222-3333-4444-555555555555';

const row = (i: number, extra: Record<string, unknown> = {}) =>
  ({ album: `Album ${i}`, artist: `Artist ${i}`, imported_at: now - i, original_path: `/music/a${i}`, ...extra });

const renderPanel = () =>
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HistoryPanel /></QueryClientProvider>);

afterEach(() => { cleanup(); vi.clearAllMocks(); vi.restoreAllMocks(); });

describe('Recently Imported behaviour preservation', () => {
  it('Clear asks first; cancelling does not call the API', async () => {
    mocked.getRecentImports.mockResolvedValue({ imports: [row(0)] } as never);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Clear' }));
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(mocked.clearRecentImports).not.toHaveBeenCalled();
  });

  it('Clear confirmed calls the API and reloads', async () => {
    mocked.getRecentImports.mockResolvedValueOnce({ imports: [row(0)] } as never).mockResolvedValue({ imports: [] } as never);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Clear' }));
    await screen.findByText('No entries yet.');
    expect(mocked.clearRecentImports).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull();
  });

  it('a failed load shows the error, not an empty list or a count', async () => {
    mocked.getRecentImports.mockRejectedValue(new Error('boom'));
    renderPanel();
    await screen.findByRole('alert');
    expect(screen.queryByText('No entries yet.')).toBeNull();
    expect(screen.queryByText(/albums? that entered the library/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull();
  });

  it('keeps the MusicBrainz link and exposes the time as a <time> element', async () => {
    mocked.getRecentImports.mockResolvedValue({ imports: [row(0, { mb_albumid: MBID, confidence: 'high' })] } as never);
    const { container } = renderPanel();
    await screen.findByText('Album 0');
    const link = container.querySelector(`a[href="https://musicbrainz.org/release/${MBID}"]`);
    expect(link).not.toBeNull();
    const time = container.querySelector('time');
    expect(time?.getAttribute('datetime')).toBe(new Date(now * 1000).toISOString());
    expect(time?.getAttribute('title')).toBeTruthy();
    expect(screen.getByText('1 album that entered the library, newest first.')).toBeTruthy();
  });

  it('an entry without a timestamp goes under "Date unknown" with no <time>', async () => {
    mocked.getRecentImports.mockResolvedValue({ imports: [{ album: 'No date', artist: 'X' }] } as never);
    const { container } = renderPanel();
    const region = await screen.findByRole('region', { name: 'Date unknown' });
    expect(within(region).getByText('No date')).toBeTruthy();
    expect(container.querySelector('time')).toBeNull();
  });

  it('shows the AI-matched section through the same ledger when AI is configured', async () => {
    mocked.getSetupStatus.mockResolvedValue({ integrations: { ai: { configured: true, required: false } } } as never);
    mocked.getRecentImports.mockResolvedValue({ imports: [row(0)] } as never);
    mocked.getAiMatchHistory.mockResolvedValue({ history: [row(5, { album: 'AI Album' })] } as never);
    renderPanel();
    // The section remounts once setup status turns AI on and the list reloads: re-query it.
    await waitFor(() => expect(within(screen.getByRole('region', { name: /AI-matched imports/ })).getByText('AI Album')).toBeTruthy());
    const ai = screen.getByRole('region', { name: /AI-matched imports/ });
    expect(within(ai).getByRole('region', { name: 'Today' })).toBeTruthy();
    expect(mocked.getAiMatchHistory).toHaveBeenCalledWith(50);
  });
});
