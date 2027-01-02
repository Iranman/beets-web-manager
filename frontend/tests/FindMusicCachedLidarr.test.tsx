// #921 QA F1: when a Lidarr refresh fails, Find Music keeps Lidarr's last good rows
// (lidarr.rows_from_last_good). Those rows, and the totals that count them, must say so;
// without cached rows the copy keeps saying wanted albums are unknown.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getAcquisitionQueue: vi.fn(),
    refreshAcquisitionQueue: vi.fn(),
    getAcquisitionDownloadAllActive: vi.fn(),
    retryLidarrWanted: vi.fn(),
    getYtdlpStatus: vi.fn(),
    startAcquisitionDownloadAll: vi.fn(),
  };
});

import * as client from '../src/api/client';
import type { AcquisitionQueueResponse } from '../src/api/types';
import { AcquisitionPanel, PAGE_SIZE, REFRESH_POLL_MS } from '../src/features/acquisition/AcquisitionPanel';
import { acquireSummaryFields, importNextAction } from '../src/views/Import';

const mocked = vi.mocked(client);
const MBID = '11111111-2222-3333-4444-555555555555';

function unavailable(rowsFromLastGood: boolean): AcquisitionQueueResponse {
  return {
    ok: true,
    items: [{
      key: 'k1', artist: 'Artist 1', album: 'Album 1', year: '2001', mbid: MBID,
      sources: ['lidarr'], sort_key: 'a1', actions: { can_download: true },
      wanted: { monitored: true, mb_albumid: MBID }, local: null,
    }],
    total: 1, offset: 0, limit: PAGE_SIZE,
    // The backend nulls the Lidarr-derived counts while Lidarr is unavailable.
    counts: { all: 1, beets: 0, lidarr: null, merged: null, unmonitored: null },
    album_types: { album: 1 },
    cache: {
      state: 'ready', built_at: 1_700_000_000, age_seconds: 60, build_seconds: 4, max_age_seconds: 21600,
      job_id: null, refreshing: false, last_error: '', last_error_at: null, include_unmonitored: false,
    },
    download_sources: { slskd_configured: true, slskd_error: '', fallback_chain: [], fallbacks: {} },
    library_error: '', wanted_error: 'Lidarr timed out',
    lidarr: {
      state: 'unavailable', wanted_count: null, error: 'Lidarr timed out', age_seconds: 10, retryable: true,
      last_good: { wanted_count: 1, fetched_at: 1_700_000_000, age_seconds: 7200 },
      rows_from_last_good: rowsFromLastGood,
    },
  } as unknown as AcquisitionQueueResponse;
}

const renderPanel = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={['/import?tab=acquire']}><AcquisitionPanel /></MemoryRouter>
  </QueryClientProvider>,
);

beforeEach(() => {
  mocked.getAcquisitionDownloadAllActive.mockResolvedValue({ ok: true, active: false, job: null, batch: null, previous_batch: null, last_job: null } as never);
  mocked.getYtdlpStatus.mockResolvedValue({ ok: true, ready: true, enabled: true, cookie_file: '', cookie_candidates: [], message: '' } as never);
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('Find Music while Lidarr is unavailable', () => {
  it('labels the cached Lidarr rows, the alert and the total as its last good list', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(unavailable(true));
    renderPanel();
    expect(await screen.findByText(/Lidarr is unavailable\. The Lidarr albums shown come from its last good list, 2 h ago, and may be out of date\./)).toBeTruthy();
    expect(screen.queryByText(/Wanted albums are unknown, not zero/)).toBeNull();
    expect(screen.getByText('Wanted (last known)')).toBeTruthy();
    // The source-filter button is also called "Wanted"; no row chip is.
    expect(screen.queryAllByText('Wanted', { exact: true }).filter((el) => el.closest('.MuiChip-root'))).toHaveLength(0);
    expect(screen.getByText('Showing 1-1 of 1, with Lidarr albums from its last good list')).toBeTruthy();
    expect(screen.getByText('Lidarr wanted: unknown')).toBeTruthy();
  });

  it('keeps "unknown, not zero" and no stale cue when no Lidarr rows are cached', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(unavailable(false));
    renderPanel();
    expect(await screen.findByText(/Wanted albums are unknown, not zero/)).toBeTruthy();
    expect(screen.queryByText(/come from its last good list/)).toBeNull();
    expect(screen.queryByText('Wanted (last known)')).toBeNull();
    expect(screen.getByText('Showing 1-1 of 1')).toBeTruthy();
  });
});

describe('Find Music with Lidarr rows but no last good list', () => {
  it.each([
    [{ rows: 100, total: null }, /The list shows those; reading resumes/],
    [null, /The Lidarr albums shown come from an earlier, incomplete read and may be out of date/],
  ] as const)('names no last good list (partial: %o)', async (partial, copy) => {
    const queue = unavailable(true);
    queue.lidarr = { ...queue.lidarr!, partial, last_good: null };
    mocked.getAcquisitionQueue.mockResolvedValue(queue);
    renderPanel();
    expect((await screen.findByText(copy)).textContent).not.toMatch(/last good/);
  });

  it('says the same while retrying', async () => {
    const queue = unavailable(true);
    queue.lidarr = { ...queue.lidarr!, last_good: null };
    queue.cache = { ...queue.cache!, refreshing: true };
    mocked.getAcquisitionQueue.mockResolvedValue(queue);
    renderPanel();
    expect(await screen.findByText('Retrying Lidarr… The Lidarr albums shown come from an earlier, incomplete read until the retry finishes.')).toBeTruthy();
  });
});

describe('Find Music while a Lidarr retry is running', () => {
  const retrying = () => {
    const queue = unavailable(true);
    queue.cache = { ...queue.cache!, refreshing: true, job_id: 'job-9' };
    return queue;
  };

  it('says it is retrying, from which list, and offers no second Retry', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(retrying());
    renderPanel();
    const text = await screen.findByText(/Retrying Lidarr… \(last good list from 2 h ago\)/);
    expect(text.closest('[aria-live="polite"]')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Retry Lidarr' })).toBeNull();
    expect(screen.queryByText(/Lidarr is unavailable/)).toBeNull();
  });

  it('shows how far a long wanted-list read has got', async () => {
    const queue = retrying();
    queue.lidarr!.partial = { rows: 20000, total: 50000 };
    mocked.getAcquisitionQueue.mockResolvedValue(queue);
    renderPanel();
    expect(await screen.findByText(/Retrying Lidarr… 20,000 of 50,000 wanted albums read so far/)).toBeTruthy();
  });

  it('names no last good list on the row, the total or the Download All note', async () => {
    const queue = unavailable(true);
    queue.lidarr = { ...queue.lidarr!, last_good: null };
    queue.items = [{ ...queue.items[0], lidarr_cached: true }];
    mocked.getAcquisitionQueue.mockResolvedValue(queue);
    renderPanel();
    expect(await screen.findByText('Showing 1-1 of 1, with Lidarr albums from an earlier, incomplete read')).toBeTruthy();
    expect(screen.getByTitle('From an earlier, incomplete read: Lidarr is unavailable now')).toBeTruthy();
    expect(screen.getByText("1 Lidarr album from an earlier, incomplete read won't be included.")).toBeTruthy();
    expect(document.body.innerHTML).not.toMatch(/last good/);
  });

  it('claims no last good list when there is none', async () => {
    const queue = retrying();
    queue.lidarr = { ...queue.lidarr!, partial: { rows: 100, total: null }, last_good: null, rows_from_last_good: true };
    mocked.getAcquisitionQueue.mockResolvedValue(queue);
    renderPanel();
    expect(await screen.findByText('Retrying Lidarr… 100 wanted albums read so far. The list shows those.')).toBeTruthy();
  });

  it('shows the new error and Retry once the retry finishes', async () => {
    let done = false;
    mocked.getAcquisitionQueue.mockImplementation(async () => (done ? unavailable(true) : retrying()));
    renderPanel();
    await screen.findByText(/Retrying Lidarr…/);
    done = true;
    expect(await screen.findByText(/Lidarr is unavailable\./, {}, { timeout: REFRESH_POLL_MS * 2 })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Retry Lidarr' })).toBeTruthy();
    expect(screen.queryByText(/Retrying Lidarr…/)).toBeNull();
  }, REFRESH_POLL_MS * 3);
});

describe('Lidarr wanted albums not listed', () => {
  it.each(['available', 'stale'] as const)('is shown while the Lidarr list is %s', async (state) => {
    const queue = unavailable(false);
    queue.lidarr = { ...queue.lidarr!, state, wanted_count: 5, error: null, retryable: false };
    queue.wanted_hidden = { in_library: 3, awaiting_import: 0, combined: 0, no_release_group: 0 } as never;
    mocked.getAcquisitionQueue.mockResolvedValue(queue);
    renderPanel();
    expect(await screen.findByText('3 Lidarr wanted albums not listed: 3 already in the library')).toBeTruthy();
  });
});

describe('Download All with cached Lidarr rows (#921 F6)', () => {
  const row = (n: number, cached: boolean) => ({
    key: `k${n}`, artist: `Artist ${n}`, album: `Album ${n}`, year: '2001', mbid: MBID, sort_key: `a${n}`,
    sources: cached ? ['lidarr'] : ['beets'], actions: { can_download: true },
    wanted: cached ? { monitored: true, mb_albumid: MBID } : null, local: null,
    ...(cached ? { lidarr_cached: true } : {}),
  });

  it('counts and confirms only the rows the server takes, and keeps its notice', async () => {
    const queue = unavailable(true);
    queue.items = [row(1, false), row(2, true), row(3, false), row(4, true)] as never;
    queue.total = 4;
    mocked.getAcquisitionQueue.mockResolvedValue(queue);
    mocked.startAcquisitionDownloadAll.mockResolvedValue({
      ok: true, job_id: 'job-1', count: 2, skipped: 0, skipped_lidarr_cached: 1,
      notice: 'Lidarr is unavailable; 1 Lidarr album(s) from its last list were not included.',
    } as never);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    const button = await screen.findByRole('button', { name: 'Download next 2' });
    expect(screen.getByText("2 Lidarr albums from its last good list won't be included.")).toBeTruthy();
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(button);
    await waitFor(() => expect(mocked.startAcquisitionDownloadAll).toHaveBeenCalled());
    expect(confirm.mock.calls[0][0]).toMatch(/for 2 Acquire item\(s\)\?.*2 Lidarr albums from its last good list won't be included\./);
    expect(mocked.startAcquisitionDownloadAll.mock.calls[0][0].keys).toEqual(['k1', 'k3']);
    expect(await screen.findByText(/1 Lidarr album\(s\) from its last list were not included\./)).toBeTruthy();
    confirm.mockRestore();
  });
});

describe('Workbench summary with an unknown Lidarr count', () => {
  const base = {
    loading: false, error: '', acquireTotal: 0, missingMusic: 0, lidarrWanted: 0, acquireLidarrCached: false, merged: 0,
    acquireCache: 'ready' as const, acquireCacheBuilt: true, partial: false,
    reviewTotal: 0, pendingAi: 0, skipped: 0, missingMb: 0, runningJobs: 0, failedJobs: 0, latestJob: '',
  } as unknown as Parameters<typeof importNextAction>[0];

  it('maps an unknown Lidarr count to null, never 0, and keeps the cached-rows flag', () => {
    expect(acquireSummaryFields(unavailable(true))).toMatchObject({ lidarrWanted: null, acquireLidarrCached: true, acquireTotal: 1 });
    expect(acquireSummaryFields(unavailable(false))).toMatchObject({ lidarrWanted: null, acquireLidarrCached: false });
  });

  it('an unknown wanted count is never "Ready"', () => {
    expect(importNextAction(base)).toBe('Ready');
    expect(importNextAction({ ...base, lidarrWanted: null })).toBe('Status incomplete');
  });
});
