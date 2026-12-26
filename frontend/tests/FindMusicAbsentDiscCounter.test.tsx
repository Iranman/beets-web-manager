// #947 follow-up: a row that says "1 disc(s) missing: disc 2 of 2" must not also say
// "19/19 local". When local.health.absent_discs is non-empty the expected total is
// unknown, so the counter shows "19/? local" and names the missing disc.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getAcquisitionQueue: vi.fn(),
    getAcquisitionDownloadAllActive: vi.fn(),
    getYtdlpStatus: vi.fn(),
  };
});

import * as client from '../src/api/client';
import type { AcquisitionQueueResponse } from '../src/api/types';
import { AcquisitionPanel, PAGE_SIZE } from '../src/features/acquisition/AcquisitionPanel';

const mocked = vi.mocked(client);
const MBID = '11111111-2222-3333-4444-555555555555';

function queue(absentDiscs?: number[]): AcquisitionQueueResponse {
  return {
    ok: true,
    items: [{
      key: 'k1', artist: 'Artist 1', album: 'Album 1', year: '2001', mbid: MBID,
      issue: '1 disc(s) missing: disc 2 of 2',
      sources: ['beets'], sort_key: 'a1', actions: { can_download: true }, wanted: null,
      local: {
        album_id: 7, aldir: '/music/a', track_count: 19, expected_track_count: 19, albumtype: 'album', mb_albumid: MBID,
        health: {
          imported: 19, missing: 0, not_imported: 0, expected: 19, percent: 100,
          label: absentDiscs?.length ? 'Missing files' : 'Complete', color: absentDiscs?.length ? 'error' : 'success',
          release_mb_missing: false, track_mb_missing: 0, track_mb_mismatch: 0, duplicate_recording_ids: 0, mb_repairable: 0,
          ...(absentDiscs ? { absent_discs: absentDiscs } : {}),
        },
      },
    }],
    total: 1, offset: 0, limit: PAGE_SIZE,
    counts: { all: 1, beets: 1, lidarr: 0, merged: 0, unmonitored: 0 },
    album_types: { album: 1 },
    cache: {
      state: 'ready', built_at: 1_700_000_000, age_seconds: 60, build_seconds: 4, max_age_seconds: 21600,
      job_id: null, refreshing: false, last_error: '', last_error_at: null, include_unmonitored: false,
    },
    download_sources: { slskd_configured: true, slskd_error: '', fallback_chain: [], fallbacks: {} },
    library_error: '', wanted_error: '',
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

describe('Find Music local counter with an absent disc', () => {
  it('shows an unknown total and names the missing disc instead of 19/19', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(queue([2]));
    renderPanel();
    const counter = await screen.findByText('19/? local');
    expect(counter.getAttribute('title')).toBe('Disc 2 is missing, so its track count is unknown');
    expect(screen.queryByText('19/19 local')).toBeNull();
  });

  it('keeps the plain counter when no disc is absent', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(queue());
    renderPanel();
    const counter = await screen.findByText('19/19 local');
    expect(counter.getAttribute('title')).toBeNull();
  });
});
