// WB-01 T1.3: the Workbench header and arrivals bin. Counts state their unit and scope, a
// failed or out-of-order refresh never overwrites a newer total, the Missing IDs total is
// re-counted instead of kept silently, and New arrivals lists only real library imports.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    apiJson: vi.fn(),
    getAcquisitionQueue: vi.fn(),
    getReviewQueue: vi.fn(),
    getLibraryMissingMbIds: vi.fn(),
    getRecentImports: vi.fn(),
  };
});
vi.mock('../src/features/acquisition/AcquisitionPanel', () => ({ AcquisitionPanel: () => <div>acquire panel</div> }));
vi.mock('../src/features/intake/IntakePanel', () => ({ IntakePanel: () => <div>intake panel</div> }));
vi.mock('../src/features/importReview/ImportReviewPage', () => ({ ImportReviewPage: () => <div>review panel</div> }));

import * as client from '../src/api/client';
import Import from '../src/views/Import';

const mocked = vi.mocked(client);

const acquire = (beets: number) => ({ ok: true, items: [], total: beets, counts: { beets, lidarr: 0, merged: 7 }, cache: { state: 'ready', built_at: 1 } });
const JOBS = {
  jobs: [
    { job_id: 'q1', label: 'Find Music: build list', status: 'success', created_at: 5, metadata: { type: 'acquisition-queue-build' } },
    { job_id: 'q2', label: 'Find Music: build list', status: 'success', created_at: 4, metadata: { type: 'acquisition-queue-build' } },
    { job_id: 'f1', label: 'Import: Broken Folder', status: 'failed', created_at: 3, metadata: { type: 'import-folder' } },
    // A failed list build is a Find Music list job, not a failed import.
    { job_id: 'q3', label: 'Find Music: build list', status: 'failed', created_at: 1, metadata: { type: 'acquisition-queue-build' } },
    { job_id: 'r1', label: 'Soulseek Import: Someone – Running Album', status: 'running', created_at: 2, metadata: { type: 'download-import' } },
  ],
};

function renderImport() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={['/import']}><Import /></MemoryRouter>
    </QueryClientProvider>,
  );
}

const status = () => screen.getByLabelText('Workbench status');

beforeEach(() => {
  mocked.getAcquisitionQueue.mockResolvedValue(acquire(228) as never);
  mocked.getReviewQueue.mockResolvedValue({ ok: true, items: [], total: 567, counts: {} } as never);
  mocked.getLibraryMissingMbIds.mockResolvedValue({ ok: true, items: [], total: 573, offset: 0, limit: 0, counts: { all: 573, album: 40, item: 533 } } as never);
  mocked.apiJson.mockResolvedValue(JOBS as never);
  mocked.getRecentImports.mockResolvedValue({ imports: [{ artist: 'Real Artist', album: 'Real Album', year: 2001, mb_albumid: '', imported_at: 9, album_id: 42, mb_releasegroupid: '3129a4a4-2c01-4376-ad01-8b10036a8663' }] } as never);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('Workbench header (WB-01)', () => {
  it('states the unit and scope of each count', async () => {
    renderImport();
    await waitFor(() => expect(status().textContent).toContain('567 imports to review'));
    const text = status().textContent ?? '';
    expect(text).toContain('228 albums to find');
    expect(text).toContain('40 albums, 533 singleton tracks need IDs');
    expect(text).toContain('1 failed import job in history');
    // "merged" is not a queue: it is never labelled "queued".
    expect(text).not.toMatch(/queued/);
    // Failed jobs are history: the count links to Jobs filtered to failed jobs.
    // Failed import jobs only: list builds are not counted, and the link filters Jobs to the counted types.
    expect(screen.getByRole('link', { name: /failed import job/ }).getAttribute('href')).toBe('/jobs?status=failed&type=import-folder');
  });

  it('the Import Source divider does not count Find Music jobs as its own', async () => {
    renderImport();
    await waitFor(() => expect(status().textContent).toContain('imports to review'));
    const intake = screen.getByRole('tab', { name: /Import Source/ });
    expect(intake.textContent).toBe('Import Source');
  });

  it('New arrivals lists only real imports, never queue builds or failed/running jobs', async () => {
    renderImport();
    const list = await screen.findByRole('list', { name: 'Latest imports' });
    expect(within(list).getByText(/Real Album/)).toBeTruthy();
    expect(within(list).queryByText(/build list/)).toBeNull();
    expect(within(list).queryByText(/Broken Folder/)).toBeNull();
    expect(within(list).queryByText(/Running Album/)).toBeNull();
  });

  it('a new arrival leads with its album, so a long artist name cannot hide which album arrived', async () => {
    const artist = 'The Extraordinarily Long-Named Philharmonic Orchestra and Chorus of Somewhere';
    const album = 'Complete Symphonies (Remastered 25th Anniversary Deluxe Edition)';
    mocked.getRecentImports.mockResolvedValue({ imports: [{ artist, album, year: 2020, mb_albumid: '', imported_at: 9 }] } as never);
    renderImport();
    const list = await screen.findByRole('list', { name: 'Latest imports' });
    const item = within(list).getByRole('listitem');
    // Full name for hover and screen readers; album first, artist second, each in its own line.
    expect(item.getAttribute('title')).toBe(`${artist} – ${album}`);
    const label = item.querySelector('.ops-arrival-label');
    expect(label?.firstElementChild?.className).toBe('ops-arrival-album');
    expect(label?.firstElementChild?.textContent).toBe(album);
    expect(label?.lastElementChild?.className).toBe('ops-arrival-artist');
    expect(label?.lastElementChild?.textContent).toBe(artist);
    // Read as one phrase, not "…Edition)The Extraordinarily…".
    expect(label?.textContent).toBe(`${album} by ${artist}`);
  });

  it('a new arrival shows its album art from the library album, then its release group', async () => {
    const { container } = renderImport();
    await screen.findByRole('list', { name: 'Latest imports' });
    await waitFor(() => expect(container.querySelector('.ops-arrivals img')).toBeTruthy());
    expect(container.querySelector('.ops-arrivals img')?.getAttribute('src')).toBe('/api/albums/42/art');
  });

  it('an older arrival without album_id shows the cover of its art_album_id', async () => {
    mocked.getRecentImports.mockResolvedValue({ imports: [{ artist: 'Old Artist', album: 'Old Album', year: 2001, mb_albumid: 'x', imported_at: 9, art_album_id: 77 }] } as never);
    const { container } = renderImport();
    await screen.findByRole('list', { name: 'Latest imports' });
    await waitFor(() => expect(container.querySelector('.ops-arrivals img')?.getAttribute('src')).toBe('/api/albums/77/art'));
  });

  it('a failed silent refresh keeps the last totals and says the status is incomplete', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderImport();
    await waitFor(() => expect(status().textContent).toContain('567 imports to review'));
    mocked.getReviewQueue.mockRejectedValue(new Error('review down'));
    await act(async () => { vi.advanceTimersByTime(45_000); });
    await waitFor(() => expect(screen.getByText(/Some import counts could not be loaded/)).toBeTruthy());
    // The previous total stays, marked as last known, never replaced by 0 or dropped.
    expect(status().textContent).toContain('567 imports to review');
    expect(status().textContent).toMatch(/last known/);
  });

  it('a failed count read never shows server or exception text, only a known sentence (#890 QA F4)', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderImport();
    await waitFor(() => expect(status().textContent).toContain('567 imports to review'));
    mocked.getReviewQueue.mockRejectedValue(Object.assign(new Error("KeyError: 'x' at /app/routes_review.py"), { httpStatus: 500 }));
    await act(async () => { vi.advanceTimersByTime(45_000); });
    await waitFor(() => expect(screen.getByText(/Some import counts could not be loaded/)).toBeTruthy());
    expect(screen.queryByText(/KeyError|routes_review/)).toBeNull();
    mocked.getReviewQueue.mockRejectedValue(Object.assign(new Error('Request timed out.'), { isTimeout: true, httpStatus: 0 }));
    await act(async () => { vi.advanceTimersByTime(45_000); });
    await waitFor(() => expect(screen.getByText(/Some import counts could not be loaded: Request timed out\./)).toBeTruthy());
  });

  it('counts the same Find Music list as the tab badge, library and Lidarr rows together', async () => {
    // v0.30.0: the header said "228 albums to find" (library rows only) beside a 48K badge.
    mocked.getAcquisitionQueue.mockResolvedValue({ ...acquire(228), total: 48010, counts: { beets: 228, lidarr: 47850, merged: 68 } } as never);
    renderImport();
    await waitFor(() => expect(status().textContent).toContain('48K albums to find'));
    const label = screen.getByText('48K albums to find');
    expect(label.getAttribute('title')).toContain('228 library albums');
    expect(label.getAttribute('title')).toContain('47,850 wanted in Lidarr');
    expect(screen.getByText('48K', { selector: '.ops-divider-count' })).toBeTruthy();
  });

  it('ignores an older summary response that arrives after a newer one', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderImport();
    await waitFor(() => expect(status().textContent).toContain('228 albums to find'));
    let resolveSlow: (value: unknown) => void = () => undefined;
    mocked.getAcquisitionQueue.mockImplementationOnce(() => new Promise((resolve) => { resolveSlow = resolve; }) as never);
    await act(async () => { vi.advanceTimersByTime(45_000); });
    mocked.getAcquisitionQueue.mockResolvedValueOnce(acquire(5) as never);
    await act(async () => { vi.advanceTimersByTime(45_000); });
    await waitFor(() => expect(status().textContent).toContain('5 albums to find'));
    await act(async () => { resolveSlow(acquire(999)); });
    expect(status().textContent).toContain('5 albums to find');
    expect(status().textContent).not.toContain('999');
  });

  it('re-counts Missing IDs on refresh instead of keeping the first total silently', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderImport();
    await waitFor(() => expect(status().textContent).toContain('533 singleton tracks need IDs'));
    mocked.getLibraryMissingMbIds.mockResolvedValue({ ok: true, items: [], total: 10, offset: 0, limit: 0, counts: { all: 10, album: 0, item: 10 } } as never);
    await act(async () => { vi.advanceTimersByTime(5 * 60_000); });
    await waitFor(() => expect(status().textContent).toContain('10 singleton tracks need IDs'));
  });
});
