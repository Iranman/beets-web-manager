// WB-01 T1.3: Find Music's batch card is bound to the batch it names. A previous batch's
// result/log never labels a different running batch, a failed status poll never leaves a
// permanent "running" state, counts carry their unit, and Jobs links select the exact job.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getAcquisitionQueue: vi.fn(),
    refreshAcquisitionQueue: vi.fn(),
    getAcquisitionDownloadAllActive: vi.fn(),
    getYtdlpStatus: vi.fn(),
    startAlbumDownload: vi.fn(),
    startAcquisitionDownloadAll: vi.fn(),
    runLidarrAlbumSearch: vi.fn(),
  };
});

const jobs = vi.hoisted(() => ({ byId: {} as Record<string, unknown> }));
vi.mock('../src/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/lib/api')>();
  return {
    ...actual,
    apiGet: vi.fn(async (url: string) => {
      const id = url.replace('/api/jobs/', '');
      const value = jobs.byId[id];
      if (value instanceof Error) throw value;
      if (!value) return new Promise(() => undefined);
      return value;
    }),
  };
});

import * as client from '../src/api/client';
import { ApiError } from '../src/lib/api';
import type { AcquisitionQueueResponse } from '../src/api/types';
import { AcquisitionPanel, PAGE_SIZE } from '../src/features/acquisition/AcquisitionPanel';

const mocked = vi.mocked(client);
const MBID = '11111111-2222-3333-4444-555555555555';

function response(): AcquisitionQueueResponse {
  return {
    ok: true,
    items: [{
      key: 'k1', artist: 'Artist 1', album: 'Album 1', year: '2001', mbid: MBID,
      sources: ['lidarr'], sort_key: 'a1', actions: { can_download: true },
      wanted: { monitored: true, mb_albumid: MBID }, local: null,
    }],
    total: 1, offset: 0, limit: PAGE_SIZE,
    counts: { all: 1, beets: 0, lidarr: 1, merged: 0, unmonitored: 0 },
    album_types: { album: 1 },
    cache: {
      state: 'ready', built_at: 1_700_000_000, age_seconds: 60, build_seconds: 4, max_age_seconds: 21600,
      job_id: null, refreshing: false, last_error: '', last_error_at: null, include_unmonitored: false,
    },
    download_sources: { slskd_configured: true, slskd_error: '', fallback_chain: [], fallbacks: {} },
    library_error: '', wanted_error: '',
  } as unknown as AcquisitionQueueResponse;
}

// Batch A: an earlier, finished 24-album batch.
const BATCH_A = {
  job_id: 'batch-a', status: 'success' as const, finished_at: 1_700_000_100,
  log: ['[24/24] Old Artist - Old Album', 'Done: 3 succeeded, 21 failed, 0 skipped.'],
  result: { total: 24, success: 3, failed: 21, skipped: 0, failures: [] },
};

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{`${location.pathname}${location.search}`}</div>;
}

const renderPanel = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={['/import?tab=acquire']}><AcquisitionPanel /><LocationProbe /></MemoryRouter>
  </QueryClientProvider>,
);

async function startBatchB() {
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  fireEvent.click(await screen.findByRole('button', { name: /Download next 1/ }));
  await waitFor(() => expect(mocked.startAcquisitionDownloadAll).toHaveBeenCalled());
}

beforeEach(() => {
  jobs.byId = {};
  mocked.getAcquisitionQueue.mockResolvedValue(response());
  mocked.refreshAcquisitionQueue.mockResolvedValue({ ok: true, job_id: 'q1', already_running: false } as never);
  mocked.getAcquisitionDownloadAllActive.mockResolvedValue({ ok: true, active: false, job: null, last_job: BATCH_A } as never);
  mocked.getYtdlpStatus.mockResolvedValue({ ok: true, ready: true, enabled: true, cookie_file: '', cookie_candidates: [], message: '' } as never);
  mocked.startAcquisitionDownloadAll.mockResolvedValue({ ok: true, job_id: 'batch-b' } as never);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('Find Music batch card (WB-01)', () => {
  it('never shows batch A result or log while a different batch B runs', async () => {
    jobs.byId['batch-b'] = { job_id: 'batch-b', label: 'Acquire Download All: 1 item(s)', status: 'running', created_at: 2, log: [], state: {} };
    renderPanel();
    // Batch A's result is on screen first, as the previous batch.
    expect(await screen.findByText(/3 of 24 albums downloaded/)).toBeTruthy();
    await startBatchB();
    expect(await screen.findByText('Downloading albums')).toBeTruthy();
    // Nothing from batch A labels batch B.
    expect(screen.queryByText(/3 of 24/)).toBeNull();
    expect(screen.queryByText(/21 need attention/)).toBeNull();
    expect(screen.queryByText(/Old Artist/)).toBeNull();
    // With no progress reported yet, say so instead of a bare spinner.
    expect(screen.getByText(/Progress not reported yet/)).toBeTruthy();
  });

  it('shows the running batch own album progress with units, and the album it is on', async () => {
    jobs.byId['batch-b'] = {
      job_id: 'batch-b', label: 'Acquire Download All: 24 item(s)', status: 'running', created_at: 2,
      log: ['[5/24] New Artist - New Album 2020', '  [download 5/24] 8/16 files'],
      state: { checkpoint: { stage: 'running', progress: { total: 24, success: 3, failed: 1, skipped: 0 } } },
    };
    renderPanel();
    await startBatchB();
    expect(await screen.findByText(/4 of 24 albums finished/)).toBeTruthy();
    expect(screen.getByText(/3 downloaded/)).toBeTruthy();
    expect(screen.getByText(/1 needs attention/)).toBeTruthy();
    expect(screen.getByText(/Album 5 of 24: New Artist - New Album 2020/)).toBeTruthy();
    // The raw log line is labelled as a log line, not as the step.
    expect(screen.getByText(/Latest log line:/)).toBeTruthy();
    expect(screen.queryByText(/Current step:/)).toBeNull();
    // The bar is determinate when progress is known.
    expect(screen.getByRole('progressbar', { name: /Batch progress/ }).getAttribute('aria-valuenow')).toBe(String(Math.round((4 / 24) * 100)));
  });

  it('a failed status poll does not leave a permanent "Batch running" state', async () => {
    jobs.byId['batch-b'] = new ApiError(404, 'Job not found');
    renderPanel();
    await startBatchB();
    expect(await screen.findByText(/status of batch batch-b could not be read/i)).toBeTruthy();
    expect(screen.queryByText('Batch running')).toBeNull();
    expect(screen.queryByText('Downloading albums')).toBeNull();
    // Batch A's numbers are not reused to fill the gap.
    expect(screen.queryByText(/3 of 24/)).toBeNull();
  });

  it('View in Jobs opens the exact running batch', async () => {
    jobs.byId['batch-b'] = { job_id: 'batch-b', label: 'Acquire Download All', status: 'running', created_at: 2, log: [], state: {} };
    renderPanel();
    await startBatchB();
    fireEvent.click(await screen.findByRole('button', { name: 'View in Jobs' }));
    expect(screen.getByTestId('location').textContent).toBe('/jobs?job=batch-b');
  });

  it('the previous batch details link to that exact job', async () => {
    renderPanel();
    const link = await screen.findByRole('link', { name: 'Open batch-a in Jobs' });
    expect(link.getAttribute('href')).toBe('/jobs?job=batch-a');
  });

  it('names what the refresh button is updating', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue({ ...response(), cache: { ...response().cache!, refreshing: true } } as AcquisitionQueueResponse);
    renderPanel();
    expect(await screen.findByRole('button', { name: 'Updating list…' })).toBeTruthy();
  });
});
