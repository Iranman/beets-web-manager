// WB-01 T1.3: Find Music's batch card shows ONE batch, from that batch's own structured state
// (GET /api/acquisition/download-all/active -> batch, schema 1). Album totals come only from
// batch.summary.albums, albums/tracks/files keep their own units, older snapshots (lower seq)
// are dropped, bytes/speed/ETA appear only when the transfer is reliable, and Retry failed,
// Resume, Cancel and the Lidarr-only retry call their real endpoints.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getAcquisitionQueue: vi.fn(),
    refreshAcquisitionQueue: vi.fn(),
    getAcquisitionDownloadAllActive: vi.fn(),
    retryAcquisitionDownloadBatch: vi.fn(),
    retryLidarrWanted: vi.fn(),
    killJob: vi.fn(),
    getYtdlpStatus: vi.fn(),
    startAlbumDownload: vi.fn(),
    startAcquisitionDownloadAll: vi.fn(),
    runLidarrAlbumSearch: vi.fn(),
  };
});

import * as client from '../src/api/client';
import type { AcquisitionQueueResponse, DownloadBatch, DownloadBatchItem } from '../src/api/types';
import { AcquisitionPanel, BATCH_IDLE_POLL_MS, BATCH_POLL_MS, PAGE_SIZE } from '../src/features/acquisition/AcquisitionPanel';
import { DownloadBatchCard } from '../src/features/acquisition/DownloadBatchCard';

const mocked = vi.mocked(client);
const MBID = '11111111-2222-3333-4444-555555555555';
const NOW = () => Date.now() / 1000;

function response(over: Partial<AcquisitionQueueResponse> = {}): AcquisitionQueueResponse {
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
    lidarr: { state: 'available', wanted_count: 1, error: null, age_seconds: 30, retryable: false, last_good: null },
    ...over,
  } as unknown as AcquisitionQueueResponse;
}

const albums = (over: Record<string, number> = {}) => ({
  imported: 0, partial: 0, already_present: 0, transferred: 0, review: 0, skipped: 0, cancelled: 0,
  failed: 0, interrupted: 0, pending: 0, running: 0, total: 0, ...over,
});

function item(over: Partial<DownloadBatchItem> = {}): DownloadBatchItem {
  return {
    index: 0, key: 'k', artist: 'Artist', album: 'Album', year: '', mbid: '', release_group_id: '',
    child_job_id: '', import_job_id: '', stage: 'pending', stage_at: null, outcome: null, reason_code: '',
    error: '', wait_reason: '', next_retry_at: null, last_progress_at: null, started_at: null, finished_at: null,
    tracks: { expected: null, local_before: null, local_after: null, missing: [], verified: false },
    transfer: { files_total: null, files_done: null, bytes_total: null, bytes_done: null, speed_bps: null, eta_seconds: null, reliable: false },
    library: { album_id: 0, verified: false, check: '', error: '' },
    review: null,
    ...over,
  };
}

function batch(id: string, over: Partial<DownloadBatch> = {}): DownloadBatch {
  return {
    schema: 1, batch_id: id, job_status: 'running', method: 'slskd', mode: '', retry_of: '', status: 'running',
    seq: 1, started_at: 1, updated_at: 1, finished_at: null, current_index: 0, skipped_before_start: 0, items: [],
    summary: {
      albums: albums() as DownloadBatch['summary']['albums'],
      tracks: { expected: 0, local_before: 0, local_after: 0, added: 0, missing: 0, albums_verified: 0 },
      files: { total: 0, done: 0, albums_reporting: 0 },
    },
    ...over,
  };
}

const job = (id: string, status: string, log: string[] = []) => ({ job_id: id, label: 'Acquire Download All', status, created_at: 1, log, state: {} });
const active = (b: DownloadBatch | null, status = 'running', previous: DownloadBatch | null = null, log: string[] = []) => ({
  ok: true, active: status === 'running', job: b ? job(b.batch_id, status, log) : null, batch: b, previous_batch: previous, last_job: null,
});

// The earlier 24-album batch A: 3 imported, 21 failed.
const BATCH_A = batch('batch-a', {
  status: 'success', job_status: 'success', finished_at: 1_700_000_100,
  summary: { ...batch('x').summary, albums: albums({ total: 24, imported: 3, failed: 21 }) as DownloadBatch['summary']['albums'] },
});

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{`${location.pathname}${location.search}`}</div>;
}

const renderPanel = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={['/import?tab=acquire']}><AcquisitionPanel /><LocationProbe /></MemoryRouter>
  </QueryClientProvider>,
);

const tick = () => act(async () => { await vi.advanceTimersByTimeAsync(BATCH_POLL_MS + 100); });

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  mocked.getAcquisitionQueue.mockResolvedValue(response());
  mocked.refreshAcquisitionQueue.mockResolvedValue({ ok: true, job_id: 'q1', already_running: false } as never);
  mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(BATCH_A, 'success') as never);
  mocked.getYtdlpStatus.mockResolvedValue({ ok: true, ready: true, enabled: true, cookie_file: '', cookie_candidates: [], message: '' } as never);
  mocked.startAcquisitionDownloadAll.mockResolvedValue({ ok: true, job_id: 'batch-b' } as never);
  mocked.retryAcquisitionDownloadBatch.mockResolvedValue({ ok: true, job_id: 'batch-r', retry_of: 'batch-a', mode: 'retry_failed', count: 2, items: [] } as never);
  mocked.killJob.mockResolvedValue({ ok: true } as never);
  mocked.retryLidarrWanted.mockResolvedValue({ ok: true, job_id: 'lid-1', already_running: false } as never);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.resetAllMocks();
  vi.restoreAllMocks();
});

describe('Find Music batch card (WB-01)', () => {
  it('album totals come only from the current batch, never from previous_batch', async () => {
    const running = batch('batch-b', { items: [item({ stage: 'searching', artist: 'New Artist', album: 'New Album' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, running: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(running, 'running', BATCH_A) as never);
    renderPanel();
    expect(await screen.findByText(/0 of 1 album finished/)).toBeTruthy();
    expect(screen.queryByText(/24/)).toBeNull();
    expect(screen.queryByText(/3 imported/)).toBeNull();
    expect(screen.queryByText(/21 failed/)).toBeNull();
  });

  it('after a restart (no batch job), shows previous_batch with per-album detail and lets it be retried', async () => {
    const record = batch('batch-a', {
      status: 'success', job_status: 'success', finished_at: 2,
      items: [item({ artist: 'A2', album: 'Gone', outcome: 'failed', stage: 'finished', error: 'No Soulseek result' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, failed: 1 }) as DownloadBatch['summary']['albums'] },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue({ ok: true, active: false, job: null, batch: null, previous_batch: record, last_job: { job_id: 'batch-a', status: 'success' } } as never);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    expect(await screen.findByText(/1 of 1 album finished: 1 failed/)).toBeTruthy();
    expect(within(screen.getByRole('list', { name: 'Albums in this batch' })).getByText(/No Soulseek result/)).toBeTruthy();
    expect(screen.queryByText(/no per-album record/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Retry 1 failed' }));
    await waitFor(() => expect(mocked.retryAcquisitionDownloadBatch).toHaveBeenCalledWith('batch-a', 'retry_failed'));
  });

  it('a legacy last batch (no per-album record) never shows its failures[].error or a raw log; the log is behind Open in Jobs (#889 QA N6)', async () => {
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue({ ok: true, active: false, job: null, batch: null, previous_batch: null,
      last_job: { job_id: 'old-1', status: 'failed', finished_at: 5,
        log: ['Download All: 2 albums', "ERROR: [Errno 13] Permission denied: '/music/A/01 Intro.flac'"],
        result: { total: 2, failed: 1, failures: [{ key: 'k1', artist: 'A', album: 'B', error: 'SLSKD failed: lock workflow:download-rg:abc' }] } } } as never);
    renderPanel();
    expect(await screen.findByText(/no per-album record/)).toBeTruthy();
    expect(screen.queryByText(/Errno|\/music\/|SLSKD failed|workflow:|Log excerpt/)).toBeNull();
    expect(screen.getByRole('link', { name: 'Open in Jobs' }).getAttribute('href')).toContain('old-1');
  });

  it('previous_batch never stands in while a batch job exists', async () => {
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue({ ok: true, active: true, job: job('batch-b', 'running'), batch: null, previous_batch: BATCH_A, last_job: null } as never);
    renderPanel();
    expect(await screen.findByText(/no per-album record/)).toBeTruthy();
    expect(screen.queryByText(/3 imported/)).toBeNull();
  });

  it('keeps albums, tracks and files in their own units, and never calls a result "downloaded"', async () => {
    const done = batch('batch-c', {
      status: 'success', job_status: 'success', finished_at: 2,
      items: [item({ outcome: 'imported', stage: 'finished' }), item({ index: 1, key: 'k2', outcome: 'partial', stage: 'finished' })],
      summary: {
        albums: albums({ total: 2, imported: 1, partial: 1 }) as DownloadBatch['summary']['albums'],
        tracks: { expected: 20, local_before: 0, local_after: 17, added: 17, missing: 3, albums_verified: 2 },
        files: { total: 20, done: 20, albums_reporting: 2 },
      },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    expect(await screen.findByText(/2 of 2 albums finished/)).toBeTruthy();
    expect(screen.getByText(/1 imported/)).toBeTruthy();
    expect(screen.getByText(/1 partly imported/)).toBeTruthy();
    expect(screen.getByText(/17 tracks added, 3 missing/)).toBeTruthy();
    expect(screen.getByText(/20 of 20 files transferred/)).toBeTruthy();
    expect(screen.queryByText(/downloaded/)).toBeNull();
  });

  it('shows the running album stage, wait reason, next retry and last progress, without bytes when unreliable', async () => {
    const running = batch('batch-b', {
      items: [item({
        artist: 'New Artist', album: 'New Album', stage: 'queued_at_peer', wait_reason: 'Queued with a Soulseek peer',
        next_retry_at: NOW() + 90, last_progress_at: NOW() - 120,
        transfer: { files_total: 16, files_done: 8, bytes_total: 100_000_000, bytes_done: 50_000_000, speed_bps: 1_000_000, eta_seconds: 50, reliable: false },
      })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, running: 1 }) as DownloadBatch['summary']['albums'] },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(running, 'running', null, ['[1/1] New Artist - New Album']) as never);
    renderPanel();
    const now = await screen.findByRole('group', { name: 'Album in progress' });
    expect(within(now).getByText(/New Artist – New Album/)).toBeTruthy();
    expect(within(now).getByText('Queued with peer')).toBeTruthy();
    expect(within(now).getByText(/Queued with a Soulseek peer/)).toBeTruthy();
    expect(within(now).getByText(/next try in 90 s/)).toBeTruthy();
    expect(within(now).getByText(/last progress 2 min ago/)).toBeTruthy();
    expect(within(now).getByText(/8 of 16 files/)).toBeTruthy();
    expect(screen.queryByText(/MB/)).toBeNull();
    expect(screen.queryByText(/left/)).toBeNull();
    // The old "[i/N]" log parsing is gone: the album comes from the item.
    expect(screen.queryByText(/Album 1 of 1/)).toBeNull();
  });

  it('shows bytes, speed and ETA when the transfer is reliable', async () => {
    const running = batch('batch-b', {
      items: [item({
        stage: 'transferring',
        transfer: { files_total: 16, files_done: 8, bytes_total: 100 * 1024 * 1024, bytes_done: 50 * 1024 * 1024, speed_bps: 1024 * 1024, eta_seconds: 300, reliable: true },
      })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, running: 1 }) as DownloadBatch['summary']['albums'] },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(running) as never);
    renderPanel();
    expect(await screen.findByText(/50\.0 MB of 100\.0 MB/)).toBeTruthy();
    expect(screen.getByText(/1\.0 MB\/s/)).toBeTruthy();
    expect(screen.getByText(/about 5 min left/)).toBeTruthy();
  });

  it('Details lists every album with its outcome and reason', async () => {
    const done = batch('batch-c', {
      status: 'success', job_status: 'success', finished_at: 2,
      items: [
        item({ artist: 'A1', album: 'Good', outcome: 'imported', stage: 'finished' }),
        item({ index: 1, key: 'k2', artist: 'A2', album: 'Gone', outcome: 'failed', stage: 'finished', error: 'No Soulseek result' }),
        item({ index: 2, key: 'k3', artist: 'A3', album: 'Unsure', outcome: 'review', stage: 'awaiting_review', reason_code: 'queued_for_review' }),
      ],
      summary: { ...batch('x').summary, albums: albums({ total: 3, imported: 1, failed: 1, review: 1 }) as DownloadBatch['summary']['albums'] },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    fireEvent.click(await screen.findByText('Details'));
    const list = screen.getByRole('list', { name: 'Albums in this batch' });
    expect(within(list).getByText(/A2 – Gone/)).toBeTruthy();
    expect(within(list).getByText('Failed')).toBeTruthy();
    expect(within(list).getByText(/No Soulseek result/)).toBeTruthy();
    expect(within(list).getByText('Waiting in Review')).toBeTruthy();
    expect(within(list).getByText(/waiting in Review for a decision/)).toBeTruthy();
  });
  it('F8: a batch whose finished rows are all in Review is not a green "Finished"; its rows say "Waiting in Review" (#890 QA)', async () => {
    const done = batch('batch-rv', { status: 'success', job_status: 'success', finished_at: 2,
      items: [item({ key: 'k1', artist: 'A', album: 'Rev', outcome: 'review', stage: 'awaiting_review', reason_code: 'queued_for_review' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, review: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    expect(await screen.findByText(/1 of 1 album finished: 1 waiting in review/)).toBeTruthy();
    expect(screen.queryByText('Finished')).toBeNull();
    const chip = screen.getAllByText('Waiting in Review')[0].closest('.MuiChip-root');
    expect(chip?.className).not.toMatch(/colorSuccess/);
    fireEvent.click(screen.getByText('Details'));
    expect(within(screen.getByRole('list', { name: 'Albums in this batch' })).getByText('Waiting in Review')).toBeTruthy();
  });

  it('F9: a batch row with a known code shows the code sentence, not its free-text error', async () => {
    const done = batch('batch-c9', { status: 'success', job_status: 'success', finished_at: 2,
      items: [item({ key: 'k1', artist: 'A', album: 'Odd', outcome: 'failed', stage: 'finished', reason_code: 'no_results', error: 'peer pa55 went away' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, failed: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    fireEvent.click(await screen.findByText('Details'));
    const list = screen.getByRole('list', { name: 'Albums in this batch' });
    expect(within(list).getByText(/A – Odd/).closest('li')?.textContent).toMatch(/No download source had a usable copy of this album\./);
    expect(list.textContent).not.toMatch(/pa55/);
  });

  it('F4: list, library, Lidarr and batch failures show fixed or known sentences, never server text (#890 QA)', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(response({
      library_error: "OperationalError: unable to open /config/musiclibrary.blb",
      wanted_error: 'HTTPConnectionPool(host=lidarr, port=8686): Max retries',
      lidarr: undefined,
    }));
    mocked.refreshAcquisitionQueue.mockRejectedValue(Object.assign(new Error('Traceback at /app/x.py'), { httpStatus: 500 }));
    renderPanel();
    expect(await screen.findByText(/The Beets library could not be read/)).toBeTruthy();
    expect(screen.getByText(/The Lidarr wanted list could not be loaded/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Refresh list' }));
    expect(await screen.findByText(/The list refresh could not be started\. The list shown is unchanged/)).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/OperationalError|musiclibrary|HTTPConnectionPool|lidarr:8686|Traceback|\/app\//);
  });

  it('says how many Lidarr wanted albums are not listed, and why', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(response({
      wanted_hidden: { in_library: 2700, awaiting_import: 3, combined: 0, no_release_group: 1 },
    }));
    renderPanel();
    expect(await screen.findByText(
      '2,704 Lidarr wanted albums not listed: 2,700 already in the library; 3 on disk, waiting in Review to be imported; 1 no MusicBrainz release group in Lidarr',
    )).toBeTruthy();
    expect(screen.getByText('0 library albums to find')).toBeTruthy();
  });

  it('F4: a list that cannot be loaded at all says so without the error text', async () => {
    mocked.getAcquisitionQueue.mockRejectedValue(Object.assign(new Error("KeyError: 'items' at /app/routes_acquisition.py"), { httpStatus: 500 }));
    renderPanel();
    expect(await screen.findByText('The Find Music list could not be loaded. Nothing is shown. Reload the page to try again.')).toBeTruthy();
    expect(screen.queryByText(/KeyError/)).toBeNull();
  });

  it('the album in progress and the batch error show plain text only; technical text becomes a generic sentence', () => {
    const running = batch('batch-w', { items: [item({ key: 'k1', artist: 'A', album: 'Now', stage: 'searching',
      wait_reason: "slskd: [Errno 111] Connection refused at /api/v0/searches" })] });
    render(<MemoryRouter><DownloadBatchCard batch={running} busy={false} error={"Cancel failed: KeyError: 'batch_id'"} running onCancel={() => {}} onRetry={() => {}} /></MemoryRouter>);
    const now = screen.getByRole('group', { name: 'Album in progress' });
    expect(now.textContent).not.toMatch(/Errno|\/api\//);
    expect(now.textContent).toMatch(/Waiting; open its download job for details/);
    expect(screen.queryByText(/KeyError/)).toBeNull();
    expect(screen.getByText('The batch action failed. Open the batch in Jobs for the technical details.')).toBeTruthy();
    cleanup();
    const plain = batch('batch-p', { items: [item({ key: 'k1', stage: 'searching', wait_reason: 'Searching Soulseek (attempt 2/3)' })] });
    render(<MemoryRouter><DownloadBatchCard batch={plain} busy={false} error="Nothing was cancelled: the batch already finished." running onCancel={() => {}} onRetry={() => {}} /></MemoryRouter>);
    expect(screen.getByText('Searching Soulseek (attempt 2/3)')).toBeTruthy();
    expect(screen.getByText('Nothing was cancelled: the batch already finished.')).toBeTruthy();
  });

  it('a batch row waiting in Review links the Review queue (#889 round 12)', async () => {
    const done = batch('batch-rv', { status: 'success', job_status: 'success', finished_at: 2,
      items: [item({ key: 'k1', artist: 'A', album: 'Rev', outcome: 'review', stage: 'awaiting_review', reason_code: 'queued_for_review',
        error: 'The download is waiting in Review for a decision.' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, review: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    fireEvent.click(await screen.findByText('Details'));
    const list = screen.getByRole('list', { name: 'Albums in this batch' });
    expect(within(list).getByText(/A – Rev/).closest('li')?.textContent).toMatch(/waiting in Review for a decision/);
    expect(within(list).getByRole('link', { name: 'Open Review queue' }).getAttribute('href')).toBe('/import?tab=review');
  });

  it('batch rows show plain sentences for reason codes, never raw errors or code jargon (QA F1)', async () => {
    const done = batch('batch-q', {
      status: 'success', job_status: 'success', finished_at: 2,
      items: [
        item({ index: 0, key: 'k0', artist: 'A', album: 'Raw', outcome: 'failed', stage: 'finished', reason_code: 'child_failed', child_job_id: 'child-0',
          error: 'download 1/2 job failed: ERROR: SLSKD failed: yt-dlp cookie file is missing or empty: /config/yt-cookies.txt' }),
        item({ index: 1, key: 'k1', artist: 'A', album: 'Gate', outcome: 'transferred', stage: 'finished', reason_code: 'staged_for_slot_gate' }),
        item({ index: 2, key: 'k2', artist: 'A', album: 'Novel', outcome: 'failed', stage: 'finished', reason_code: 'brand_new_code', error: "KeyError: 'mb_albumid'" }),
        item({ index: 3, key: 'k3', artist: 'A', album: 'Grouped', outcome: 'failed', stage: 'finished', reason_code: 'group_conflict', error: '' }),
      ],
      summary: { ...batch('x').summary, albums: albums({ total: 4, failed: 3, transferred: 1 }) as DownloadBatch['summary']['albums'] },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    fireEvent.click(await screen.findByText('Details'));
    const list = screen.getByRole('list', { name: 'Albums in this batch' });
    const text = (name: RegExp) => within(list).getByText(name).closest('li')?.textContent ?? '';
    expect(list.textContent).not.toMatch(/yt-cookies|SLSKD failed|KeyError|Child failed|Staged for slot gate|Brand new code|raw$/);
    expect(text(/A – Raw/)).toMatch(/The download did not finish\. The job log has the details\./);
    expect(within(list).getByRole('link', { name: 'Download job' }).getAttribute('href')).toContain('child-0');
    expect(text(/A – Gate/)).toMatch(/the files wait for track verification before they are imported/);
    expect(text(/A – Novel/)).toMatch(/The download did not finish\. The job log has the details\./);
    expect(text(/A – Grouped/)).toMatch(/More than one album in the library belongs to this release group/);
  });

  it('rows a retry settled before start show plain skip reasons, count in the total, and only transient skips are offered for retry (#889 rounds 3-4)', async () => {
    // The retry route's skips are rows of the new batch: outcome skipped (or already_present), no child job.
    const retried = batch('batch-r', {
      status: 'success', job_status: 'success', finished_at: 3, retry_of: 'batch-a', mode: 'retry_failed',
      items: [
        item({ index: 0, key: 'k0', artist: 'A', album: 'Busy', outcome: 'skipped', stage: 'finished', reason_code: 'already_downloading' }),
        item({ index: 1, key: 'k1', artist: 'A', album: 'NoId', outcome: 'skipped', stage: 'finished', reason_code: 'identity_missing' }),
        item({ index: 2, key: 'k2', artist: 'A', album: 'Twice', outcome: 'skipped', stage: 'finished', reason_code: 'library_ambiguous' }),
        item({ index: 3, key: 'k3', artist: 'A', album: 'Present', outcome: 'already_present', stage: 'verified_in_library', reason_code: 'already_present' }),
        item({ index: 4, key: 'k4', artist: 'A', album: 'Lost', outcome: 'failed', stage: 'finished', error: 'No Soulseek result' }),
      ],
      summary: { ...batch('x').summary, albums: albums({ total: 5, skipped: 3, already_present: 1, failed: 1 }) as DownloadBatch['summary']['albums'] },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(retried, 'success') as never);
    renderPanel();
    expect(await screen.findByText(/5 of 5 albums finished/)).toBeTruthy();
    // Busy (already_downloading) is a transient skip, so it counts with the failed row.
    expect(screen.getByRole('button', { name: 'Retry 2 failed' })).toBeTruthy();
    fireEvent.click(screen.getByText('Details'));
    const list = screen.getByRole('list', { name: 'Albums in this batch' });
    expect(within(list).getByText(/A – Busy/).closest('li')?.textContent).toMatch(/already being downloaded/);
    expect(within(list).getByText(/A – NoId/).closest('li')?.textContent).toMatch(/no MusicBrainz release group to check the library with/);
    expect(within(list).getByText(/A – Twice/).closest('li')?.textContent).toMatch(/More than one album in the library belongs to this release group/);
    expect(within(list).queryByText(/could not be checked safely/)).toBeNull();
    expect(within(list).getByText(/A – Lost/).closest('li')?.textContent).toMatch(/No Soulseek result/);
  });

  it('a partly imported album stays in the Find Music list after its batch finishes (#889 round 3)', async () => {
    const running = batch('batch-b', { items: [item({ key: 'k1', stage: 'importing' })] });
    const partial = { ...running, status: 'success', job_status: 'success', finished_at: 3,
      items: [item({ key: 'k1', artist: 'Artist 1', album: 'Album 1', outcome: 'partial', stage: 'finished' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, partial: 1 }) as DownloadBatch['summary']['albums'] } };
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce(active(running) as never);
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(partial, 'success') as never);
    renderPanel();
    expect(await screen.findByText('Batch running')).toBeTruthy();
    await tick();
    await waitFor(() => expect(mocked.refreshAcquisitionQueue).toHaveBeenCalledWith(false, true));
    await tick();
    // The server keeps the row (not verified complete); the page shows what the server lists.
    expect(screen.getAllByText(/Artist 1 - Album 1/).length).toBeGreaterThan(0);
  });

  it('Retry N failed counts failed-type rows and transient skips; Resume counts only cancelled/interrupted (#889 round 4 rule)', async () => {
    const mixed = batch('batch-a', {
      status: 'success', job_status: 'success', finished_at: 2,
      items: [
        item({ index: 0, key: 'k0', outcome: 'failed', stage: 'finished' }),
        item({ index: 1, key: 'k1', outcome: 'skipped', stage: 'finished', reason_code: 'already_downloading' }),
        item({ index: 2, key: 'k2', outcome: 'skipped', stage: 'finished', reason_code: 'library_unavailable' }),
        item({ index: 3, key: 'k3', outcome: 'skipped', stage: 'finished', reason_code: 'library_ambiguous' }),
        item({ index: 4, key: 'k4', outcome: 'skipped', stage: 'finished', reason_code: 'identity_missing' }),
        item({ index: 5, key: 'k5', outcome: 'already_present', stage: 'verified_in_library', reason_code: 'already_present' }),
        item({ index: 6, key: 'k6', outcome: 'imported', stage: 'finished' }),
        item({ index: 7, key: 'k7', outcome: 'interrupted', stage: 'transferring' }),
        item({ index: 8, key: 'k8', outcome: 'review', stage: 'awaiting_review' }),
        item({ index: 9, key: 'k9', artist: 'A', album: 'NoList', outcome: 'skipped', stage: 'finished', reason_code: 'tracks_unreadable' }),
        item({ index: 10, key: 'k10', outcome: 'skipped', stage: 'finished', reason_code: 'library_album_only' }),
      ],
      summary: { ...batch('x').summary, albums: albums({ total: 11, failed: 1, skipped: 6, already_present: 1, imported: 1, interrupted: 1, review: 1 }) as DownloadBatch['summary']['albums'] },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(mixed, 'success') as never);
    renderPanel();
    // failed + already_downloading + library_unavailable + tracks_unreadable + interrupted; library_album_only stays final.
    expect(await screen.findByRole('button', { name: 'Retry 5 failed' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Resume 1 unfinished' })).toBeTruthy();
    fireEvent.click(screen.getByText('Details'));
    const list = screen.getByRole('list', { name: 'Albums in this batch' });
    expect(within(list).getByText(/A – NoList/).closest('li')?.textContent).toMatch(/tracks could not be read, so nothing was downloaded/);
  });

  it('Retry failed and Resume use the batch retry endpoint after confirmation, then follow the new batch', async () => {
    const done = batch('batch-a', {
      status: 'interrupted', job_status: 'success', finished_at: 2,
      items: [
        item({ outcome: 'failed', stage: 'finished' }),
        item({ index: 1, key: 'k2', outcome: 'interrupted', stage: 'transferring', reason_code: 'batch_stopped' }),
      ],
      summary: { ...batch('x').summary, albums: albums({ total: 2, failed: 1, interrupted: 1 }) as DownloadBatch['summary']['albums'] },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry 2 failed' }));
    expect(mocked.retryAcquisitionDownloadBatch).not.toHaveBeenCalled();
    confirm.mockReturnValue(true);
    fireEvent.click(screen.getByRole('button', { name: 'Resume 1 unfinished' }));
    await waitFor(() => expect(mocked.retryAcquisitionDownloadBatch).toHaveBeenCalledWith('batch-a', 'resume'));
    // Until the server shows the new batch, nothing from batch-a labels it.
    expect(await screen.findByText(/Starting batch batch-r/)).toBeTruthy();
    expect(screen.queryByText(/2 albums finished/)).toBeNull();
  });

  it('explains a retry the server refused', async () => {
    const done = batch('batch-a', { status: 'success', job_status: 'success', finished_at: 2, items: [item({ outcome: 'failed', stage: 'finished' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, failed: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    mocked.retryAcquisitionDownloadBatch.mockRejectedValue(Object.assign(new Error('No rows of this batch can be retried'), { body: { code: 'nothing_to_retry' } }));
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry 1 failed' }));
    expect(await screen.findByText(/Nothing was retried/)).toBeTruthy();
  });

  const fiveFailed = () => batch('batch-a', {
    status: 'success', job_status: 'success', finished_at: 2,
    items: ['Queued', 'Present', 'Offline', 'Twice', 'Unchecked', 'NoId', 'Busy'].map((album, index) => item({ index, key: `k${index}`, artist: 'A', album, outcome: 'failed', stage: 'finished' })),
    summary: { ...batch('x').summary, albums: albums({ total: 7, failed: 7 }) as DownloadBatch['summary']['albums'] },
  });
  const SKIPS = [
    { key: 'k0', index: 0, outcome: 'failed', action: 'queued' },
    { key: 'k1', index: 1, outcome: 'failed', action: 'skipped', reason: 'already_present' },
    { key: 'k2', index: 2, outcome: 'failed', action: 'skipped', reason: 'library_unavailable' },
    { key: 'k3', index: 3, outcome: 'failed', action: 'skipped', reason: 'library_ambiguous' },
    { key: 'k4', index: 4, outcome: 'failed', action: 'skipped', reason: 'library_album_only' },
    { key: 'k5', index: 5, outcome: 'failed', action: 'skipped', reason: 'identity_missing' },
    { key: 'k6', index: 6, outcome: 'failed', action: 'skipped', reason: 'already_downloading' },
  ];

  it('explains every album a retry skipped, by reason', async () => {
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(fiveFailed(), 'success') as never);
    mocked.retryAcquisitionDownloadBatch.mockResolvedValue({ ok: true, job_id: 'batch-r', retry_of: 'batch-a', mode: 'retry_failed', count: 1, items: SKIPS } as never);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry 7 failed' }));
    const notice = await screen.findByRole('list', { name: 'Albums not retried' });
    expect(within(notice).getByText(/A – Present/).closest("li")?.textContent).toMatch(/already complete in the library/);
    expect(within(notice).getByText(/A – Offline/).closest("li")?.textContent).toMatch(/library could not be read/);
    expect(within(notice).getByText(/A – Twice/).closest("li")?.textContent).toMatch(/More than one album in the library belongs to this release group/);
    expect(within(notice).getByText(/A – Unchecked/).closest("li")?.textContent).toMatch(/tracks could not be read/);
    expect(within(notice).getByText(/A – NoId/).closest("li")?.textContent).toMatch(/no MusicBrainz release group to check the library with/);
    expect(within(notice).getByText(/A – Busy/).closest("li")?.textContent).toMatch(/already being downloaded/);
    expect(within(notice).queryByText(/A – Queued/)).toBeNull();
    expect(screen.getByText(/6 albums were not retried/)).toBeTruthy();
  });

  it('a retry that starts nothing (nothing_to_retry) shows the per-album skip notice, not a bare error', async () => {
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(fiveFailed(), 'success') as never);
    mocked.retryAcquisitionDownloadBatch.mockRejectedValue(Object.assign(new Error('No rows of this batch can be retried'), {
      body: { ok: false, code: 'nothing_to_retry', error: 'No rows of this batch can be retried', retry_of: 'batch-a', mode: 'retry_failed', count: 0, skipped: 6, items: SKIPS.slice(1) },
    }));
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry 7 failed' }));
    expect(await screen.findByText(/Nothing was retried: 6 albums were skipped/)).toBeTruthy();
    expect(screen.queryByText(/no album in this batch can be retried now/)).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    const notice = within(screen.getByRole('region', { name: 'Refused retry' })).getByRole('list');
    expect(within(notice).getByText(/A – Twice/).closest("li")?.textContent).toMatch(/More than one album in the library belongs to this release group/);
  });

  it('Cancel asks first, then uses the job cancel route', async () => {
    const running = batch('batch-b', { items: [item({ stage: 'searching' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, running: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(running) as never);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel batch' }));
    expect(mocked.killJob).not.toHaveBeenCalled();
    confirm.mockReturnValue(true);
    fireEvent.click(screen.getByRole('button', { name: 'Cancel batch' }));
    await waitFor(() => expect(mocked.killJob).toHaveBeenCalledWith('batch-b'));
  });

  it('drops an update whose seq is older than the one shown', async () => {
    const summary = (imported: number) => ({ ...batch('x').summary, albums: albums({ total: 3, imported, running: 1, pending: 2 - imported }) as DownloadBatch['summary']['albums'] });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce(active(batch('batch-b', { seq: 5, summary: summary(2) })) as never);
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-b', { seq: 3, summary: summary(0) })) as never);
    renderPanel();
    expect(await screen.findByText(/2 imported/)).toBeTruthy();
    await tick();
    expect(mocked.getAcquisitionDownloadAllActive.mock.calls.length).toBeGreaterThan(1);
    expect(screen.getByText(/2 imported/)).toBeTruthy();
  });

  it('a failed status read does not leave a permanent "Batch running" state', async () => {
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce(active(batch('batch-b', { items: [item({ stage: 'searching' })] })) as never);
    mocked.getAcquisitionDownloadAllActive.mockRejectedValue(new Error('gateway timeout'));
    renderPanel();
    expect(await screen.findByText('Batch running')).toBeTruthy();
    await tick();
    expect(await screen.findByText(/status of batch batch-b could not be read/i)).toBeTruthy();
    expect(screen.queryByText('Batch running')).toBeNull();
  });

  it('a failed FIRST status read is unknown, blocks a new start, and keeps checking until it reads a running batch', async () => {
    mocked.getAcquisitionDownloadAllActive.mockRejectedValueOnce(new Error('gateway timeout'));
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-b', { items: [item({ stage: 'searching' })] })) as never);
    renderPanel();
    expect(await screen.findByText('The Download All status could not be read. It may still be running on the server, so nothing here is shown as running or finished. This page keeps checking; open the job in Jobs to see its log.')).toBeTruthy();
    expect(screen.getByText('Batch status unknown')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Download next/ })).toBeNull();
    await tick();
    expect(await screen.findByText('Batch running')).toBeTruthy();
    expect(screen.queryByText(/could not be read/)).toBeNull();
  });

  it('while the first status read is still pending, a new batch cannot start (WB-01 review)', async () => {
    let resolveFirst: (value: unknown) => void = () => undefined;
    mocked.getAcquisitionDownloadAllActive.mockReturnValueOnce(new Promise((resolve) => { resolveFirst = resolve; }) as never);
    renderPanel();
    expect(await screen.findByText('Checking batch status…')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Download next/ })).toBeNull();
    await act(async () => { resolveFirst(active(BATCH_A, 'success')); });
    const start = await screen.findByRole('button', { name: /Download next 1/ });
    expect((start as HTMLButtonElement).disabled).toBe(false);
  });

  it('after Retry failed on a mixed batch, lists only genuine skips in plain words, and keeps them until dismissed even once the new batch shows', async () => {
    const mixed = batch('batch-a', {
      status: 'success', job_status: 'success', finished_at: 2,
      items: [
        item({ index: 0, key: 'k0', artist: 'A', album: 'Got1', outcome: 'imported', stage: 'finished' }),
        item({ index: 1, key: 'k1', artist: 'A', album: 'Got2', outcome: 'imported', stage: 'finished' }),
        item({ index: 2, key: 'k2', artist: 'A', album: 'Check', outcome: 'review', stage: 'finished' }),
        item({ index: 3, key: 'k3', artist: 'A', album: 'Present', outcome: 'failed', stage: 'finished' }),
        item({ index: 4, key: 'k4', artist: 'A', album: 'Again', outcome: 'failed', stage: 'finished' }),
      ],
      summary: { ...batch('x').summary, albums: albums({ total: 5, imported: 2, review: 1, failed: 2 }) as DownloadBatch['summary']['albums'] },
    });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(mixed, 'success') as never);
    mocked.retryAcquisitionDownloadBatch.mockResolvedValue({ ok: true, job_id: 'batch-r', retry_of: 'batch-a', mode: 'retry_failed', count: 1, items: [
      { key: 'k0', index: 0, outcome: 'imported', action: 'not_applicable', reason: 'outcome_not_retried' },
      { key: 'k1', index: 1, outcome: 'imported', action: 'not_applicable', reason: 'outcome_not_retried' },
      { key: 'k2', index: 2, outcome: 'review', action: 'not_applicable', reason: 'outcome_not_retried' },
      { key: 'k3', index: 3, outcome: 'failed', action: 'skipped', reason: 'already_present' },
      { key: 'k4', index: 4, outcome: 'failed', action: 'queued' },
    ] } as never);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    const retryButton = await screen.findByRole('button', { name: 'Retry 2 failed' });
    // The pre-retry check still reads batch-a; the read right after the retry already reports the new batch (Gemini's case).
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce(active(mixed, 'success') as never);
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-r', { items: [item({ stage: 'searching' })] })) as never);
    fireEvent.click(retryButton);
    expect(await screen.findByText(/1 album was not retried/)).toBeTruthy();
    const notice = screen.getByRole('list', { name: 'Albums not retried' });
    expect(within(notice).getAllByRole('listitem')).toHaveLength(1);
    expect(within(notice).getByText(/A – Present/).closest('li')?.textContent).toMatch(/already complete in the library/);
    expect(screen.queryByText(/outcome/)).toBeNull();
    // The new batch is followed and shown, but the notice stays until it is dismissed.
    expect(await screen.findByText('Batch running')).toBeTruthy();
    expect(screen.queryByText(/Starting batch/)).toBeNull();
    expect(screen.getByText(/1 album was not retried/)).toBeTruthy();
    await tick();
    expect(screen.getByText(/1 album was not retried/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByText(/was not retried/)).toBeNull();
  });

  it('a followed batch that ran and then left /active (restart) no longer blocks a new start (WB-01 review)', async () => {
    renderPanel();
    expect(await screen.findByText(/3 imported/)).toBeTruthy();
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    const running = batch('batch-b', { items: [item({ stage: 'searching' })] });
    const finished = { ...running, status: 'success', job_status: 'success', finished_at: 3 };
    // Seen running, then a restart cleared it (/active has no job), then another batch finished.
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce(active(running) as never);
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce({ ok: true, active: false, job: null, batch: null, previous_batch: finished, last_job: null } as never);
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-c', { status: 'success', job_status: 'success', finished_at: 4 }), 'success') as never);
    fireEvent.click(await screen.findByRole('button', { name: /Download next 1/ }));
    expect(await screen.findByText('Batch running')).toBeTruthy();
    await tick();
    await tick();
    expect(screen.queryByText('Batch running')).toBeNull();
    expect(screen.queryByText(/Starting batch/)).toBeNull();
    const start = await screen.findByRole('button', { name: /Download next 1/ });
    expect((start as HTMLButtonElement).disabled).toBe(false);
  });

  it('Start re-reads the batch first: a batch another client started is shown, and nothing is started (round 4)', async () => {
    renderPanel();
    const start = await screen.findByRole('button', { name: /Download next 1/ });
    // A second client starts batch-z; this page last saw batch-a finished and stopped polling.
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-z', { items: [item({ stage: 'searching' })] })) as never);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    fireEvent.click(start);
    expect(await screen.findByText('Batch running')).toBeTruthy();
    expect(mocked.startAcquisitionDownloadAll).not.toHaveBeenCalled();
  });

  it('Retry re-reads the batch first and starts nothing while another batch runs (round 4)', async () => {
    const done = batch('batch-a', { status: 'success', job_status: 'success', finished_at: 2, items: [item({ outcome: 'failed', stage: 'finished' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, failed: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    const retry = await screen.findByRole('button', { name: 'Retry 1 failed' });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-z', { items: [item({ stage: 'searching' })] })) as never);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    fireEvent.click(retry);
    expect(await screen.findByText('Batch running')).toBeTruthy();
    expect(mocked.retryAcquisitionDownloadBatch).not.toHaveBeenCalled();
  });

  it('a finished batch is re-read slowly, so a batch another client starts shows up without any click (round 4)', async () => {
    renderPanel();
    expect(await screen.findByText(/3 imported/)).toBeTruthy();
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-z', { items: [item({ stage: 'searching' })] })) as never);
    await act(async () => { await vi.advanceTimersByTimeAsync(BATCH_IDLE_POLL_MS + 100); });
    expect(await screen.findByText('Batch running')).toBeTruthy();
  });

  it('the retry notice survives a cancelled confirm and a failed start; only a started batch replaces it (round 4)', async () => {
    const done = batch('batch-a', { status: 'success', job_status: 'success', finished_at: 2,
      items: [item({ key: 'k9', artist: 'A', album: 'Present', outcome: 'failed', stage: 'finished' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, failed: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    mocked.retryAcquisitionDownloadBatch.mockResolvedValue({ ok: true, job_id: 'batch-r', retry_of: 'batch-a', mode: 'retry_failed', count: 0, skipped: 1,
      items: [{ key: 'k9', index: 0, outcome: 'failed', action: 'skipped', reason: 'already_present' }] } as never);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    const retry = await screen.findByRole('button', { name: 'Retry 1 failed' });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-r', { status: 'success', job_status: 'success', finished_at: 3 }), 'success') as never);
    fireEvent.click(retry);
    expect(await screen.findByText(/1 album was not retried/)).toBeTruthy();
    const start = await screen.findByRole('button', { name: /Download next 1/ });
    confirm.mockReturnValue(false);
    fireEvent.click(start);
    expect(screen.getByText(/1 album was not retried/)).toBeTruthy();
    confirm.mockReturnValue(true);
    mocked.startAcquisitionDownloadAll.mockRejectedValue(Object.assign(new Error('server busy at /app/x.py'), { httpStatus: 503 }));
    fireEvent.click(start);
    expect(await screen.findByText(/The batch download could not be started\. Nothing was downloaded/)).toBeTruthy();
    expect(screen.queryByText(/server busy/)).toBeNull();
    expect(screen.getByText(/1 album was not retried/)).toBeTruthy();
    mocked.startAcquisitionDownloadAll.mockResolvedValue({ ok: true, job_id: 'batch-s' } as never);
    fireEvent.click(await screen.findByRole('button', { name: /Download next 1/ }));
    await waitFor(() => expect(screen.queryByText(/was not retried/)).toBeNull());
  });

  it('a failed poll after an idle batch is unknown: warning shown, Start disabled, until a read succeeds (round 5)', async () => {
    renderPanel();
    expect(await screen.findByRole('button', { name: /Download next 1/ })).toBeTruthy();
    mocked.getAcquisitionDownloadAllActive.mockRejectedValue(new Error('gateway timeout'));
    await act(async () => { await vi.advanceTimersByTimeAsync(BATCH_IDLE_POLL_MS + 100); });
    expect(await screen.findByText(/could not be read\. It may still be running/)).toBeTruthy();
    expect(screen.getByText('Batch status unknown')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Download next/ })).toBeNull();
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(BATCH_A, 'success') as never);
    await tick();
    const start = await screen.findByRole('button', { name: /Download next 1/ });
    expect((start as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByText(/could not be read/)).toBeNull();
    expect(screen.queryByText('Batch status unknown')).toBeNull();
  });

  it('a refused all-skipped retry shows its own block and keeps the earlier retry notice (round 5)', async () => {
    const done = batch('batch-a', { status: 'success', job_status: 'success', finished_at: 2,
      items: [item({ key: 'k9', artist: 'A', album: 'First', outcome: 'failed', stage: 'finished' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, failed: 1 }) as DownloadBatch['summary']['albums'] } });
    const second = batch('batch-r', { status: 'success', job_status: 'success', finished_at: 3,
      items: [item({ key: 'k8', artist: 'A', album: 'Second', outcome: 'failed', stage: 'finished' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, failed: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    mocked.retryAcquisitionDownloadBatch.mockResolvedValueOnce({ ok: true, job_id: 'batch-r', retry_of: 'batch-a', mode: 'retry_failed', count: 0, skipped: 1,
      items: [{ key: 'k9', index: 0, outcome: 'failed', action: 'skipped', reason: 'already_present' }] } as never);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    const firstRetry = await screen.findByRole('button', { name: 'Retry 1 failed' });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(second, 'success') as never);
    fireEvent.click(firstRetry);
    const earlier = await screen.findByRole('region', { name: 'Retry notice' });
    expect(within(earlier).getByText(/A – First/)).toBeTruthy();
    // batch-r is shown; its retry is refused with every album skipped.
    mocked.retryAcquisitionDownloadBatch.mockRejectedValueOnce(Object.assign(new Error('No rows of this batch can be retried'), {
      body: { ok: false, code: 'nothing_to_retry', error: 'No rows of this batch can be retried', retry_of: 'batch-r', mode: 'retry_failed', count: 0, skipped: 1,
        items: [{ key: 'k8', index: 0, outcome: 'failed', action: 'skipped', reason: 'library_ambiguous' }] },
    }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Retry 1 failed' })).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'Retry 1 failed' }));
    const refused = await screen.findByRole('region', { name: 'Refused retry' });
    expect(within(refused).getByText(/Nothing was retried: 1 album was skipped/)).toBeTruthy();
    expect(within(refused).getByText(/A – Second/)).toBeTruthy();
    expect(within(screen.getByRole('region', { name: 'Retry notice' })).getByText(/A – First/)).toBeTruthy();
    fireEvent.click(within(refused).getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByRole('region', { name: 'Refused retry' })).toBeNull();
    expect(screen.getByRole('region', { name: 'Retry notice' })).toBeTruthy();
    // A batch that actually starts replaces the earlier notice.
    mocked.startAcquisitionDownloadAll.mockResolvedValue({ ok: true, job_id: 'batch-s' } as never);
    fireEvent.click(await screen.findByRole('button', { name: /Download next 1/ }));
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Retry notice' })).toBeNull());
  });

  it('a partial import whose tracks could not be read back says so in plain words and is retryable (#889 tracks_unverified)', async () => {
    const done = batch('batch-a', { status: 'success', job_status: 'success', finished_at: 2,
      items: [item({ key: 'k1', artist: 'A', album: 'Unread', outcome: 'partial', stage: 'finished', reason_code: 'tracks_unverified' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, partial: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    expect(await screen.findByRole('button', { name: 'Retry 1 failed' })).toBeTruthy();
    fireEvent.click(screen.getByText('Details'));
    const list = screen.getByRole('list', { name: 'Albums in this batch' });
    expect(within(list).getByText(/A – Unread/).closest('li')?.textContent).toMatch(/The album's tracks could not be checked after the import\./);
  });

  it('a start refused with 409 (batch slot held) says another batch is running and shows it (#889)', async () => {
    renderPanel();
    const start = await screen.findByRole('button', { name: /Download next 1/ });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce(active(BATCH_A, 'success') as never);
    mocked.startAcquisitionDownloadAll.mockRejectedValue(Object.assign(new Error('An Acquire Download All job is already running'), {
      httpStatus: 409, body: { ok: false, error: 'An Acquire Download All job is already running' } }));
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-z', { items: [item({ stage: 'searching' })] })) as never);
    fireEvent.click(start);
    expect(await screen.findByText('Batch running')).toBeTruthy();
    expect(screen.queryByText(/could not be started/)).toBeNull();
  });

  it('a start refused with 409 before the running batch is visible says another batch is running (#889)', async () => {
    renderPanel();
    const start = await screen.findByRole('button', { name: /Download next 1/ });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    mocked.startAcquisitionDownloadAll.mockRejectedValue(Object.assign(new Error('An Acquire Download All job is already running'), {
      httpStatus: 409, body: { ok: false, error: 'An Acquire Download All job is already running' } }));
    fireEvent.click(start);
    expect(await screen.findByText(/Nothing was started: another Download All batch is running/)).toBeTruthy();
    expect(screen.queryByText(/could not be started/)).toBeNull();
  });

  it('a retry refused with 409 batch_running re-reads and shows the running batch (#889)', async () => {
    const done = batch('batch-a', { status: 'success', job_status: 'success', finished_at: 2, items: [item({ outcome: 'failed', stage: 'finished' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, failed: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    const retry = await screen.findByRole('button', { name: 'Retry 1 failed' });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce(active(done, 'success') as never);
    mocked.retryAcquisitionDownloadBatch.mockRejectedValue(Object.assign(new Error('A Download All batch is still running'), {
      httpStatus: 409, body: { ok: false, code: 'batch_running', error: 'A Download All batch is still running' } }));
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(batch('batch-z', { items: [item({ stage: 'searching' })] })) as never);
    fireEvent.click(retry);
    expect(await screen.findByText('Batch running')).toBeTruthy();
  });

  it('a start whose status read was overtaken by a newer failed poll sends nothing (round 6)', async () => {
    renderPanel();
    const start = await screen.findByRole('button', { name: /Download next 1/ });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    let releaseOld: (value: unknown) => void = () => undefined;
    mocked.getAcquisitionDownloadAllActive.mockReturnValueOnce(new Promise((resolve) => { releaseOld = resolve; }) as never);
    mocked.getAcquisitionDownloadAllActive.mockRejectedValue(new Error('gateway timeout'));
    fireEvent.click(start);
    // A newer poll fails while the start's own read is still out.
    await act(async () => { await vi.advanceTimersByTimeAsync(BATCH_IDLE_POLL_MS + 100); });
    expect(await screen.findByText(/could not be read\. It may still be running/)).toBeTruthy();
    await act(async () => { releaseOld(active(BATCH_A, 'success')); });
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(mocked.startAcquisitionDownloadAll).not.toHaveBeenCalled();
  });

  it('a retry whose status read was overtaken by a newer failed poll sends nothing (round 6)', async () => {
    const done = batch('batch-a', { status: 'success', job_status: 'success', finished_at: 2, items: [item({ outcome: 'failed', stage: 'finished' })],
      summary: { ...batch('x').summary, albums: albums({ total: 1, failed: 1 }) as DownloadBatch['summary']['albums'] } });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active(done, 'success') as never);
    renderPanel();
    const retry = await screen.findByRole('button', { name: 'Retry 1 failed' });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    let releaseOld: (value: unknown) => void = () => undefined;
    mocked.getAcquisitionDownloadAllActive.mockReturnValueOnce(new Promise((resolve) => { releaseOld = resolve; }) as never);
    mocked.getAcquisitionDownloadAllActive.mockRejectedValue(new Error('gateway timeout'));
    fireEvent.click(retry);
    await act(async () => { await vi.advanceTimersByTimeAsync(BATCH_IDLE_POLL_MS + 100); });
    expect(await screen.findByText(/could not be read\. It may still be running/)).toBeTruthy();
    await act(async () => { releaseOld(active(done, 'success')); });
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(mocked.retryAcquisitionDownloadBatch).not.toHaveBeenCalled();
  });

  it('a newly started batch shows no numbers from the batch before it', async () => {
    renderPanel();
    expect(await screen.findByText(/3 imported/)).toBeTruthy();
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    // The pre-start check reads batch-a (finished); after the start the server has not answered yet.
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce(active(BATCH_A, 'success') as never);
    mocked.getAcquisitionDownloadAllActive.mockReturnValue(new Promise(() => undefined) as never);
    fireEvent.click(await screen.findByRole('button', { name: /Download next 1/ }));
    expect(await screen.findByText(/Starting batch batch-b/)).toBeTruthy();
    expect(screen.queryByText(/3 imported/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'View in Jobs' }));
    expect(screen.getByTestId('location').textContent).toBe('/jobs?job=batch-b');
  });

  it('a batch that finishes refreshes the list once with after_download', async () => {
    const running = batch('batch-b', { items: [item({ stage: 'searching' })] });
    mocked.getAcquisitionDownloadAllActive.mockResolvedValueOnce(active(running) as never);
    mocked.getAcquisitionDownloadAllActive.mockResolvedValue(active({ ...running, status: 'success', job_status: 'success' }, 'success') as never);
    renderPanel();
    expect(await screen.findByText('Batch running')).toBeTruthy();
    await tick();
    await waitFor(() => expect(mocked.refreshAcquisitionQueue).toHaveBeenCalledWith(false, true));
    await tick();
    expect(mocked.refreshAcquisitionQueue.mock.calls.filter(([, after]) => after)).toHaveLength(1);
  });
});

describe('Find Music single-row job status (WB-01 review round 3)', () => {
  const json = (body: unknown, status = 200) => Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));
  const rowJob = (status: string) => ({ ok: true, job_id: 'row-1', label: 'Download', status, created_at: 1, log: [] });

  async function startRow(reads: Array<() => Promise<Response>>) {
    mocked.startAlbumDownload.mockResolvedValue({ ok: true, job_id: 'row-1' } as never);
    let call = 0;
    vi.spyOn(global, 'fetch').mockImplementation((input: RequestInfo | URL) => {
      if (String(input).includes('/api/jobs/row-1')) return reads[Math.min(call++, reads.length - 1)]();
      return json({ ok: true });
    });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'SLSKD + sources' }));
    await waitFor(() => expect(mocked.startAlbumDownload).toHaveBeenCalled());
  }
  const slskd = () => screen.getByRole('button', { name: 'SLSKD + sources' }) as HTMLButtonElement;
  const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

  // #890 QA round (F1-F9); the QAPROBE cases are QA's own probes, adopted as is.
  it('QAPROBE running row log path', async () => {
    await startRow([() => json({ ...rowJob('running'), log: ['[import] Starting Beets import/tag/move for /downloads/slskd/Artist - Album'] })]);
    await advance(100);
    expect(screen.queryByText(/\/downloads\/slskd/)).toBeNull();
  });
  it('QAPROBE success not imported row', async () => {
    await startRow([() => json({ ...rowJob('success'), result: { imported: false, staged_for_slot_gate: true }, log: ['  [slskd] OK 12 file(s) in /downloads/slskd/X'] })]);
    await advance(100);
    expect(screen.queryByText('Job complete')).toBeNull();
  });
  it('QAPROBE review chip label', async () => {
    await startRow([() => json({ ...rowJob('success'), result: { imported: false, queued_for_review: true } })]);
    expect(await screen.findByText('Waiting in Review')).toBeTruthy();
    expect(screen.queryByText('success')).toBeNull();
  });
  it('QAPROBE failed plus flag', async () => {
    await startRow([() => json({ ...rowJob('failed'), result: { queued_for_review: true }, state: { error_code: 'import_failed' } })]);
    expect(await screen.findByText('Job failed')).toBeTruthy();
    expect(screen.queryByText('Waiting in Review')).toBeNull();
  });
  it('QAPROBE jobError raw', async () => {
    await startRow([() => json({ ok: false, error: "KeyError: 'x' at /app/job_engine.py" }, 500)]);
    await advance(10_000);
    expect(await screen.findByText('Job status unknown')).toBeTruthy();
    expect(screen.queryByText(/job_engine\.py/)).toBeNull();
  });

  it('F1: running and finished rows never show a log line; the log stays behind View job', async () => {
    await startRow([() => json({ ...rowJob('running'), log: ['[slskd] Searching Artist 1 Album 1'] })]);
    expect(await screen.findByText('Job running')).toBeTruthy();
    expect(screen.queryByText(/Searching Artist 1/)).toBeNull();
    expect(screen.getByRole('link', { name: 'View job' }).getAttribute('href')).toContain('row-1');
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json({ ...rowJob('success'), result: { imported: true }, log: ['[import] Imported 12 tracks'] })]);
    expect(await screen.findByText('Job complete')).toBeTruthy();
    expect(screen.queryByText(/Imported 12 tracks/)).toBeNull();
  });

  it('F3: the row chip shows a plain status, never the raw job status', async () => {
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'no_results' } })]);
    expect(await screen.findByText('Job failed')).toBeTruthy();
    expect(screen.getByText('Failed')).toBeTruthy();
    expect(screen.queryByText('failed')).toBeNull();
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json({ ...rowJob('success'), result: { imported: true } })]);
    expect(await screen.findByText('Completed')).toBeTruthy();
    expect(screen.queryByText('success')).toBeNull();
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json(rowJob('killed'))]);
    expect(await screen.findByText('Cancelled')).toBeTruthy();
    expect(screen.queryByText('killed')).toBeNull();
  });

  it('F4: an unreadable job shows a fixed sentence, not the read error', async () => {
    await startRow([() => json({ ok: false, error: 'upstream said /srv/x' }, 502)]);
    await advance(10_000);
    expect(await screen.findByText('The job status could not be read. The download may still be running; check it in Jobs before starting it again.')).toBeTruthy();
    expect(screen.queryByText(/upstream said/)).toBeNull();
  });

  it('F4: a refused download start shows its code sentence, else a fixed sentence, never server text', async () => {
    mocked.startAlbumDownload.mockRejectedValue(Object.assign(new Error('download-rg-abc running (lock workflow:download-rg:abc)'),
      { httpStatus: 409, body: { ok: false, reason_code: 'already_downloading', error: 'download-rg-abc running (lock workflow:download-rg:abc)' } }));
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'SLSKD + sources' }));
    expect(await screen.findByText('This album is already being downloaded.')).toBeTruthy();
    expect(screen.queryByText(/workflow:/)).toBeNull();
    mocked.startAlbumDownload.mockRejectedValue(Object.assign(new Error("KeyError: 'mbid' at /app/routes_acquisition.py"), { httpStatus: 500, body: { ok: false, error: "KeyError: 'mbid'" } }));
    fireEvent.click(screen.getByRole('button', { name: 'SLSKD + sources' }));
    expect(await screen.findByText('The download could not be started. Nothing was downloaded. Try again, or check the Jobs page.')).toBeTruthy();
    expect(screen.queryByText(/KeyError|routes_acquisition/)).toBeNull();
  });

  it('F6: a successful job that did not import says "Downloaded, not imported" with its reason, never "Job complete"', async () => {
    await startRow([() => json({ ...rowJob('success'), result: { imported: false, staged_for_slot_gate: true } })]);
    expect(await screen.findByText('Downloaded, not imported')).toBeTruthy();
    expect(screen.getByText('Downloaded; the files wait for track verification before they are imported.')).toBeTruthy();
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json({ ...rowJob('success'), result: { imported: false } })]);
    expect(await screen.findByText('Downloaded, not imported')).toBeTruthy();
    expect(screen.getByText('The download finished, but the album did not reach the library.')).toBeTruthy();
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json({ ...rowJob('success'), result: { ok: false, reason_code: 'no_results' }, state: { error_code: 'no_results' } })]);
    expect(await screen.findByText('Download failed')).toBeTruthy();
    expect(screen.getByText('No download source had a usable copy of this album.')).toBeTruthy();
    expect(screen.queryByText(/Job complete|Downloaded, not imported/)).toBeNull();
  });

  it('#889 round 13: the row label and chip come from result.outcome and its reason_code first', async () => {
    // ok:false + outcome failed, code only on the result: a failure with the code's sentence.
    await startRow([() => json({ ...rowJob('success'), result: { ok: false, outcome: 'failed', reason_code: 'review_unavailable', imported: false } })]);
    expect(await screen.findByText('Download failed')).toBeTruthy();
    expect(screen.getByText('The requested tracks need a decision in Review, but the Review entry could not be created, so nothing was downloaded.')).toBeTruthy();
    expect(screen.getByText('Failed')).toBeTruthy();
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json({ ...rowJob('success'), result: { outcome: 'staged', reason_code: 'staged_for_slot_gate', imported: false } })]);
    expect(await screen.findByText('Downloaded, not imported')).toBeTruthy();
    expect(screen.getByText('Downloaded; the files wait for track verification before they are imported.')).toBeTruthy();
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json({ ...rowJob('success'), result: { outcome: 'not_imported', reason_code: 'tracks_missing', imported: false } })]);
    expect(await screen.findByText('Downloaded, not imported')).toBeTruthy();
    expect(screen.getByText('Some tracks were added, but the album is still missing tracks.')).toBeTruthy();
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json({ ...rowJob('success'), result: { outcome: 'review', reason_code: 'queued_for_review', imported: false } })]);
    expect(await screen.findByText('Waiting in Review')).toBeTruthy();
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    // outcome wins over a stale legacy flag.
    await startRow([() => json({ ...rowJob('success'), result: { outcome: 'already_complete', reason_code: 'already_complete', imported: true, staged_for_slot_gate: true } })]);
    expect(await screen.findByText('Already in your library — nothing downloaded')).toBeTruthy();
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json({ ...rowJob('success'), result: { outcome: 'imported', reason_code: '', imported: true } })]);
    expect(await screen.findByText('Job complete')).toBeTruthy();
    expect(screen.getByText('Completed')).toBeTruthy();
  });

  it('F7: the row never shows the album folder path', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(response({ items: [{
      key: 'k1', artist: 'Artist 1', album: 'Album 1', year: '2001', mbid: MBID, sources: ['beets'], sort_key: 'a1',
      actions: { can_download: true }, wanted: null, local: { album_id: 3, aldir: '/music/Artist 1/Album 1', track_count: 5 },
    }] } as never));
    renderPanel();
    expect(await screen.findByText(/Artist 1 - Album 1/)).toBeTruthy();
    expect(screen.queryByText(/\/music\//)).toBeNull();
  });

  it('F9: a known code wins over free text in error_summary', async () => {
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'no_results', error_summary: 'Soulseek peer pa55 went away' } })]);
    expect(await screen.findByText('No download source had a usable copy of this album.')).toBeTruthy();
    expect(screen.queryByText(/pa55/)).toBeNull();
  });

  it('a missing-track failure shows the backend sentence that names the track', async () => {
    const sentence = "None of the 27 Soulseek results for this album had 'Jr. Gong the Dreadful'. "
      + 'Fallback sources (YouTube, SoundCloud) are off for this download, so they were not tried.';
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'no_peer_has_track', error_summary: sentence } })]);
    expect(await screen.findByText(sentence)).toBeTruthy();
  });

  it('a partly imported missing-track download says what was imported and what is missing', async () => {
    const sentence = "1 of 2 requested tracks was imported; 'Second Song' is still missing. "
      + 'The downloaded copy did not match, so it was not imported. YouTube was also tried.';
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'tracks_partly_imported', error_summary: sentence } })]);
    expect(await screen.findByText(sentence)).toBeTruthy();
  });

  it('a missing-track verification failure names the track, not the album', async () => {
    const sentence = "The downloaded files did not match 'The Big Blue', so they were not imported.";
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'verification_failed', error_summary: sentence } })]);
    expect(await screen.findByText(sentence)).toBeTruthy();
  });

  it('a missing-track code with free text after the template falls back to the fixed sentence', async () => {
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'no_peer_has_track', error_summary: "No Soulseek result for this album had 'x'. peer pa55 /music/a" } })]);
    expect(await screen.findByText('No Soulseek result for this album had the requested track(s).')).toBeTruthy();
    expect(screen.queryByText(/pa55/)).toBeNull();
  });

  it('F2: a second failure in a row on the same album refreshes the list again', async () => {
    let n = 0;
    const events: string[] = [];
    mocked.refreshAcquisitionQueue.mockImplementation(async () => { events.push('refresh'); return { ok: true, job_id: 'q1', already_running: false } as never; });
    mocked.startAlbumDownload.mockImplementation(async () => ({ ok: true, job_id: `row-${++n}` }) as never);
    vi.spyOn(global, 'fetch').mockImplementation((input: RequestInfo | URL) => {
      const m = String(input).match(/\/api\/jobs\/(row-\d+)/);
      if (m) { events.push(m[1]); return json({ ...rowJob('failed'), job_id: m[1], state: { error_code: 'partly_present' } }); }
      return json({ ok: true });
    });
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'SLSKD + sources' }));
    expect(await screen.findByText('Job failed')).toBeTruthy();
    await waitFor(() => expect(mocked.refreshAcquisitionQueue).toHaveBeenCalledTimes(1));
    await advance(2000);
    expect(mocked.refreshAcquisitionQueue).toHaveBeenCalledTimes(1);
    fireEvent.click(slskd());
    await waitFor(() => expect(mocked.startAlbumDownload).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(mocked.refreshAcquisitionQueue).toHaveBeenCalledTimes(2));
    await advance(5000);
    expect(mocked.refreshAcquisitionQueue).toHaveBeenCalledTimes(2);
    // The second refresh follows row-2's failed read; it is not a replay of row-1.
    expect(events.slice(events.indexOf('row-2')), events.join(',')).toContain('refresh');
  });

  it('a failed first job read is "Job status unknown", not running, and the row can act again', async () => {
    await startRow([() => json({ ok: false, error: 'gateway timeout' }, 502)]);
    await advance(10_000);
    expect(await screen.findByText('Job status unknown')).toBeTruthy();
    expect(screen.queryByText('Job running')).toBeNull();
    expect(slskd().disabled).toBe(false);
  });

  it('a job that read "running" and then 404s is unknown, and does not lock the row', async () => {
    await startRow([() => json(rowJob('running')), () => json({ ok: false, error: 'Job not found' }, 404)]);
    expect(await screen.findByText('Job running')).toBeTruthy();
    expect(slskd().disabled).toBe(true);
    await advance(4_000);
    expect(await screen.findByText('Job status unknown')).toBeTruthy();
    expect(screen.queryByText('Job running')).toBeNull();
    expect(slskd().disabled).toBe(false);
  });

  it('cancelled and recovery_required jobs get their own labels, never "Job running"', async () => {
    await startRow([() => json(rowJob('cancelled'))]);
    expect(await screen.findByText('Job cancelled')).toBeTruthy();
    expect(screen.queryByText('Job running')).toBeNull();
    expect(slskd().disabled).toBe(false);
    cleanup();
    vi.mocked(global.fetch).mockRestore();
    await startRow([() => json(rowJob('recovery_required'))]);
    expect(await screen.findByText('Job recovery required')).toBeTruthy();
    expect(screen.queryByText('Job running')).toBeNull();
  });
  it('a failed single download with no code shows the generic sentence, never its log line, even a plain one (#890 QA F9)', async () => {
    const reason = "The album's MusicBrainz release group could not be resolved, so the one-download-per-album check cannot run; nothing was downloaded.";
    await startRow([() => json({ ...rowJob('failed'), log: ['Searching slskd…', `ERROR: ${reason}`] })]);
    expect(await screen.findByText('Job failed')).toBeTruthy();
    expect(await screen.findByText('The download did not finish. The job log has the details.')).toBeTruthy();
    expect(screen.queryByText(reason)).toBeNull();
    expect(screen.queryByText(/ERROR:/)).toBeNull();
    expect(slskd().disabled).toBe(false);
  });
  it('a failed single download shows a plain sentence for its error_code, never the raw lock line (QA F1, #889 codes)', async () => {
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'partly_present' },
      log: ['ERROR: download-import-rg-abc is already running (lock workflow:download-rg:abc)'] })]);
    expect(await screen.findByText(/Part of this album is now in the library, so nothing was downloaded/)).toBeTruthy();
    expect(screen.queryByText(/lock workflow|already running/)).toBeNull();
    expect(screen.getByRole('link', { name: 'View job' }).getAttribute('href')).toContain('row-1');
  });

  it('a failed single download with a technical ERROR line and no code shows a generic sentence (QA F1)', async () => {
    await startRow([() => json({ ...rowJob('failed'),
      log: ["ERROR: [Errno 13] Permission denied: '/music/A/B/01 Intro.flac'"] })]);
    expect(await screen.findByText('The download did not finish. The job log has the details.')).toBeTruthy();
    expect(screen.queryByText(/Errno|\/music\//)).toBeNull();
  });

  describe('Search Lidarr reports what was and was not sent (#889 round 11)', () => {
    const withLidarr = () => mocked.getAcquisitionQueue.mockResolvedValue(response({ items: [{
      key: 'k1', artist: 'Artist 1', album: 'Album 1', year: '2001', mbid: MBID, sources: ['lidarr'], sort_key: 'a1',
      actions: { can_download: true }, wanted: { monitored: true, mb_albumid: MBID, lidarr_id: 42 }, local: null,
    }] } as never));
    const complete = 'This album is already complete in the library, so nothing was downloaded.';

    it('a 200 where every album was skipped as already complete says so, not "search queued"', async () => {
      withLidarr();
      mocked.runLidarrAlbumSearch.mockResolvedValue({ ok: true, searched: [], skipped: [{ album_id: 42, reason_code: 'already_complete', reason: complete }] } as never);
      renderPanel();
      fireEvent.click(await screen.findByRole('button', { name: 'Search Lidarr' }));
      expect(await screen.findByText(`Lidarr was not asked to search. ${complete}`)).toBeTruthy();
      expect(screen.queryByText(/search queued/i)).toBeNull();
    });

    it('a 409 shows the plain reason nothing was sent', async () => {
      withLidarr();
      const reason = 'This album is already being downloaded.';
      mocked.runLidarrAlbumSearch.mockRejectedValue(Object.assign(new Error(reason), { httpStatus: 409,
        body: { ok: false, reason_code: 'already_downloading', reason, error: reason } }));
      renderPanel();
      fireEvent.click(await screen.findByRole('button', { name: 'Search Lidarr' }));
      expect(await screen.findByText(`Lidarr was not asked to search. ${reason}`)).toBeTruthy();
    });

    it('a mixed answer says what was searched and why the rest was not', async () => {
      withLidarr();
      mocked.runLidarrAlbumSearch.mockResolvedValue({ ok: true, searched: [42], command_id: 9, skipped: [
        { album_id: 43, reason_code: 'already_downloading', reason: 'This album is already being downloaded.' },
        { album_id: 44, reason_code: 'lidarr_unavailable', reason: 'Lidarr could not return this album, so it was not searched.' }] } as never);
      renderPanel();
      fireEvent.click(await screen.findByRole('button', { name: 'Search Lidarr' }));
      expect(await screen.findByText('Lidarr search queued: command 9. Not searched: This album is already being downloaded. Lidarr could not return this album, so it was not searched.')).toBeTruthy();
    });

    it('a 400 (an id Lidarr does not accept) says plainly that nothing was sent, without server text', async () => {
      withLidarr();
      mocked.runLidarrAlbumSearch.mockRejectedValue(Object.assign(new Error('Search at most 100 albums at a time'), { httpStatus: 400,
        body: { ok: false, error: 'Search at most 100 albums at a time' } }));
      renderPanel();
      fireEvent.click(await screen.findByRole('button', { name: 'Search Lidarr' }));
      expect(await screen.findByText('Lidarr was not asked to search. The request was not accepted. Refresh the list and try again.')).toBeTruthy();
      expect(screen.queryByText(/albumIds|Search at most/)).toBeNull();
    });

    it('a 502 (Lidarr failed) is a fixed sentence, never the provider text (#889 round 13)', async () => {
      withLidarr();
      mocked.runLidarrAlbumSearch.mockRejectedValue(Object.assign(new Error('Lidarr request failed'), { httpStatus: 502,
        body: { ok: false, error: 'Lidarr request failed' } }));
      renderPanel();
      fireEvent.click(await screen.findByRole('button', { name: 'Search Lidarr' }));
      expect(await screen.findByText('The Lidarr search could not be sent. Nothing was searched. Try again, or check Lidarr on the System page.')).toBeTruthy();
    });

    it('a search that was sent says it was queued', async () => {
      withLidarr();
      mocked.runLidarrAlbumSearch.mockResolvedValue({ ok: true, searched: [42], skipped: [], command_id: 7, status: 'queued' } as never);
      renderPanel();
      fireEvent.click(await screen.findByRole('button', { name: 'Search Lidarr' }));
      expect(await screen.findByText('Lidarr search queued: command 7.')).toBeTruthy();
    });
  });

  it("a failed single download prefers the backend's error_summary over its code's sentence", async () => {
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'download_failed', error_summary: 'This job stopped when Web Manager restarted.' } })]);
    expect(await screen.findByText('This job stopped when Web Manager restarted.')).toBeTruthy();
    expect(screen.queryByText(/The job log has the details/)).toBeNull();
  });

  it('a single download sent to Review says so, links the Review queue, refreshes the list, and is not an error or "already in your library" (#889 round 12)', async () => {
    const reads = mocked.getAcquisitionQueue.mock.calls.length;
    await startRow([() => json({ ...rowJob('success'), result: { imported: false, already_complete: false, queued_for_review: true, reason_code: 'queued_for_review' } })]);
    expect(await screen.findByText('Waiting in Review')).toBeTruthy();
    expect(screen.getByText('The download is waiting in Review for a decision.')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open Review queue' }).getAttribute('href')).toBe('/import?tab=review');
    expect(screen.queryByText(/Already in your library|Job complete|Job failed/)).toBeNull();
    await waitFor(() => expect(mocked.getAcquisitionQueue.mock.calls.length).toBeGreaterThan(reads + 1));
  });

  it('a single download refused as identity_unproven on an existing album shows its sentence and refreshes the list (#889 round 12)', async () => {
    const reads = mocked.getAcquisitionQueue.mock.calls.length;
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'identity_unproven' }, log: ['ERROR: x'] })]);
    expect(await screen.findByText("The album's MusicBrainz release group could not be confirmed, so nothing was downloaded.")).toBeTruthy();
    await waitFor(() => expect(mocked.getAcquisitionQueue.mock.calls.length).toBeGreaterThan(reads + 1));
  });

  it('a single download refused as partly_present refreshes the Find Music list so the next click fetches only the missing tracks (QA F5, #889 QA)', async () => {
    const reads = mocked.getAcquisitionQueue.mock.calls.length;
    await startRow([() => json({ ...rowJob('failed'), state: { error_code: 'partly_present' }, log: ['ERROR: x'] })]);
    expect(await screen.findByText('Job failed')).toBeTruthy();
    await waitFor(() => expect(mocked.getAcquisitionQueue.mock.calls.length).toBeGreaterThan(reads + 1));
  });

  it('a single download of an album already complete says nothing was downloaded, not a generic success (#889 round 8)', async () => {
    await startRow([() => json({ ...rowJob('success'), result: { imported: true, already_complete: true, files: 0, existing_album_id: 7 },
      log: ['[import] The album is already complete in the library (album 7); nothing to download'] })]);
    expect(await screen.findByText('Already in your library — nothing downloaded')).toBeTruthy();
    expect(screen.queryByText('Job complete')).toBeNull();
  });
});

describe('Find Music Lidarr status (WB-01 T1.2)', () => {
  it('shows an unavailable Lidarr count as unknown, not 0, and offers a Lidarr-only retry', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(response({
      counts: { all: 1, beets: 1, lidarr: null, merged: null, unmonitored: null },
      lidarr: { state: 'unavailable', wanted_count: null, error: 'Connection refused', age_seconds: null, retryable: true, last_good: null },
    }));
    renderPanel();
    expect(await screen.findByText('Lidarr wanted: unknown')).toBeTruthy();
    expect(screen.queryByText(/0 wanted/)).toBeNull();
    expect(screen.getByText(/Lidarr could not be reached\. Wanted albums are unknown, not zero/)).toBeTruthy();
    expect(screen.queryByText(/Connection refused/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Retry Lidarr' }));
    await waitFor(() => expect(mocked.retryLidarrWanted).toHaveBeenCalledTimes(1));
  });

  it('says a partly read Lidarr list is partial and resumes, with how much was read', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(response({
      counts: { all: 1, beets: 1, lidarr: null, merged: null, unmonitored: null },
      lidarr: { state: 'unavailable', wanted_count: null, error: 'over budget', age_seconds: null, retryable: true, last_good: null,
        rows_from_last_good: true, partial: { rows: 49000, total: 68000 } },
    }));
    renderPanel();
    expect(await screen.findByText(new RegExp(`only partly read: ${(49000).toLocaleString()} of ${(68000).toLocaleString()} wanted albums so far`))).toBeTruthy();
    expect(screen.getByText(/reading resumes in the background where it stopped/)).toBeTruthy();
    expect(screen.queryByText(/last good list,/)).toBeNull();
  });

  it('says how old a stale Lidarr list is', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(response({
      lidarr: { state: 'stale', wanted_count: 4, error: 'timeout', age_seconds: 7200, retryable: true, last_good: null },
    }));
    renderPanel();
    expect(await screen.findByText(/Lidarr wanted list is from 2 h ago/)).toBeTruthy();
  });
});

describe('Find Music list status (WB-01 Q1-D12)', () => {
  it('never says "List updated" before a list was built', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(response({
      cache: { ...response().cache!, state: 'ready', built_at: null, age_seconds: null, refreshing: true } as AcquisitionQueueResponse['cache'],
    }));
    renderPanel();
    expect(await screen.findByText(/Building the Find Music list/)).toBeTruthy();
    expect(screen.queryByText(/List updated/)).toBeNull();
  });

  it('hides the SLSKD-not-configured warning when another method is chosen', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(response({
      download_sources: { slskd_configured: false, slskd_error: 'slskd is not configured (SLSKD_API_KEY)', fallback_chain: [], fallbacks: {} } as unknown as AcquisitionQueueResponse['download_sources'],
    }));
    renderPanel();
    expect(await screen.findByText(/SLSKD downloads cannot start/)).toBeTruthy();
    fireEvent.change(screen.getByRole('combobox', { name: /Method/ }), { target: { value: 'ytdlp' } });
    expect(screen.queryByText(/SLSKD downloads cannot start/)).toBeNull();
  });

  it('names what the refresh button is updating', async () => {
    mocked.getAcquisitionQueue.mockResolvedValue(response({ cache: { ...response().cache!, refreshing: true } as AcquisitionQueueResponse['cache'] }));
    renderPanel();
    expect(await screen.findByRole('button', { name: 'Updating list…' })).toBeTruthy();
  });
});
