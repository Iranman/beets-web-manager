import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiJson, syncPlaylists } from '../src/api/client';
import { apiPost } from '../src/lib/api';
import { beginIdempotentRequest, followedJobStart, idempotencyErrorMessage } from '../src/lib/jobStart';
import { buildJobFeed, formatJobStatus, interruptedJobText, jobInReview, reviewQueueText } from '../src/lib/jobFeed';
import {
  MusicBrainzUnavailableNotice,
  acoustidNotCheckedText,
  fingerprintNotCheckedLabel,
} from '../src/components/MusicBrainzUnavailableNotice';
import { PlaylistSyncSummary, playlistSyncStatusLabel } from '../src/features/playlists/PlaylistSyncSummary';
import { versionLabel } from '../src/views/System';
import { rollbackSuccessMessage } from '../src/views/LibraryChanges';
import type { Job } from '../src/types/api';

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('job start idempotency (#344)', () => {
  it('sends an Idempotency-Key the backend accepts on mutating requests', async () => {
    const fetchSpy = vi.spyOn(global, 'fetch').mockResolvedValue(jsonResponse(200, { ok: true, job_id: 'j1' }));
    await syncPlaylists();
    const headers = new Headers(fetchSpy.mock.calls[0][1]?.headers);
    expect(headers.get('Idempotency-Key')).toMatch(/^[A-Za-z0-9._:-]{8,128}$/);
  });

  it('does not send a key on GET', async () => {
    const fetchSpy = vi.spyOn(global, 'fetch').mockResolvedValue(jsonResponse(200, { ok: true }));
    await apiJson('/api/x');
    expect(new Headers(fetchSpy.mock.calls[0][1]?.headers).has('Idempotency-Key')).toBe(false);
  });

  it('reuses the key when the same action is retried after a network failure', async () => {
    const fetchSpy = vi.spyOn(global, 'fetch')
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true, job_id: 'j1' }))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true, job_id: 'j2' }));
    await expect(syncPlaylists(['A'])).rejects.toThrow();
    await syncPlaylists(['A']);
    await syncPlaylists(['A']);
    const key = (i: number) => new Headers(fetchSpy.mock.calls[i][1]?.headers).get('Idempotency-Key');
    expect(key(1)).toBe(key(0));
    // A delivered request settles the action; the next click is a new action.
    expect(key(2)).not.toBe(key(1));
  });

  it('gives a fresh key per action', () => {
    const a = beginIdempotentRequest('POST', '/api/a', '{}');
    const b = beginIdempotentRequest('POST', '/api/b', '{}');
    expect(a.key).not.toBe(b.key);
    a.settle();
    b.settle();
  });

  it('scopes a multipart key to the upload fields and file metadata (H9)', () => {
    const file = new File(['abc'], 'one.flac', { type: 'audio/flac', lastModified: 123 });
    const first = new FormData();
    first.append('file', file);
    const same = new FormData();
    same.append('file', new File(['abc'], 'one.flac', { type: 'audio/flac', lastModified: 123 }));
    const different = new FormData();
    different.append('file', new File(['abcd'], 'two.flac', { type: 'audio/flac', lastModified: 456 }));

    const a = beginIdempotentRequest('POST', '/api/upload-scope', first);
    const b = beginIdempotentRequest('POST', '/api/upload-scope', same);
    const c = beginIdempotentRequest('POST', '/api/upload-scope', different);
    expect(b.key).toBe(a.key);
    expect(c.key).not.toBe(a.key);
    a.settle();
    c.settle();
  });

  it('keeps the multipart key after a 5xx and settles after a 4xx', async () => {
    const form = new FormData();
    form.append('file', new File(['abc'], 'retry.flac', { type: 'audio/flac', lastModified: 123 }));
    const fetchSpy = vi.spyOn(global, 'fetch')
      .mockResolvedValueOnce(jsonResponse(500, { error: 'boom' }))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }))
      .mockResolvedValueOnce(jsonResponse(500, { error: 'boom' }))
      .mockResolvedValueOnce(jsonResponse(400, { error: 'bad request' }))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }));
    const key = (i: number) => new Headers(fetchSpy.mock.calls[i][1]?.headers).get('Idempotency-Key');

    await expect(apiJson('/api/upload-retry', { method: 'POST', body: form })).rejects.toThrow();
    await apiJson('/api/upload-retry', { method: 'POST', body: form });
    expect(key(1)).toBe(key(0)); // 5xx keeps the action open

    await expect(apiJson('/api/upload-retry', { method: 'POST', body: form })).rejects.toThrow();
    expect(key(2)).not.toBe(key(1)); // the 200 settled the first action

    await expect(apiJson('/api/upload-retry', { method: 'POST', body: form })).rejects.toThrow();
    await apiJson('/api/upload-retry', { method: 'POST', body: form });
    expect(key(4)).not.toBe(key(3)); // a 4xx is definitive, so the next upload is new
  });

  it('follows the running job on 409 job_already_running (both clients)', async () => {
    vi.spyOn(global, 'fetch').mockImplementation(async () =>
      jsonResponse(409, { ok: false, code: 'job_already_running', job_id: 'run-1', status: 'running', replay: false }));
    await expect(syncPlaylists()).resolves.toMatchObject({ ok: true, job_id: 'run-1', already_running: true });
    await expect(apiPost('/api/jobs/x', {})).resolves.toMatchObject({ job_id: 'run-1', already_running: true });
  });

  it('follows job_already_started replays and ignores other 409s', () => {
    expect(followedJobStart(409, { code: 'job_already_started', job_id: 'j', replay: true })).toMatchObject({ job_id: 'j', replay: true });
    expect(followedJobStart(409, { code: 'not_cancellable' })).toBeNull();
    expect(followedJobStart(409, { code: 'job_already_running' })).toBeNull();
    expect(followedJobStart(200, { code: 'job_already_running', job_id: 'j' })).toBeNull();
  });

  it('explains 422 idempotency_key_reused and 400 invalid_idempotency_key', async () => {
    vi.spyOn(global, 'fetch').mockResolvedValueOnce(jsonResponse(422, { ok: false, code: 'idempotency_key_reused', job_id: 'j' }));
    await expect(syncPlaylists()).rejects.toThrow(idempotencyErrorMessage('idempotency_key_reused'));
    vi.spyOn(global, 'fetch').mockResolvedValueOnce(jsonResponse(400, { ok: false, code: 'invalid_idempotency_key' }));
    await expect(apiPost('/api/x', {})).rejects.toThrow(/request key/);
    expect(idempotencyErrorMessage('other')).toBe('');
  });
});

describe('interrupted jobs and Review Queue pointer', () => {
  const base: Job = { job_id: 'j', label: 'Import', status: 'success', created_at: 1 };

  it('labels recovery_required and explains an interrupted job', () => {
    expect(formatJobStatus('recovery_required')).toBe('Recovery required');
    expect(interruptedJobText({ status: 'recovery_required', interrupted: true })).toMatch(/Library Changes/);
    expect(interruptedJobText({ status: 'failed', interrupted: true })).toMatch(/changed nothing/);
    expect(interruptedJobText({ status: 'failed' })).toBe('');
    const feed = buildJobFeed({ ...base, status: 'recovery_required', interrupted: true });
    expect(feed.summary.status).toBe('warning');
    expect(feed.summary.resultTitle).toMatch(/interrupted and needs recovery/);
  });

  it('points as-is refusals and unmatched folders at the Review Queue', () => {
    const job = { ...base, result: { albums_imported: 2, asis_refused: 1, not_matched: 3 } };
    expect(reviewQueueText(job)).toMatch(/1 not imported as-is, 3 with no confident match.*Review Queue/);
    const feed = buildJobFeed(job);
    expect(feed.summary.needsAttention).toBe(true);
    expect(feed.items.find((i) => i.id === 'final-j')?.detail).toMatch(/Review Queue/);
    expect(reviewQueueText({ result: { albums_imported: 2, asis_refused: 0 } })).toBe('');
  });
});

describe('a failed job shows its own ERROR line as the reason (#889 fail-closed downloads)', () => {
  it('uses the last ERROR: line even when its text has no "error"/"failed" word', () => {
    const msg = 'Album 12 is no longer in the library; nothing was downloaded.';
    const job: Job = { job_id: 'j', label: 'Download', status: 'failed', created_at: 1,
      log: ['[import] Missing-track mode: 2 track(s) will be downloaded', 'Search failed for one source, trying next', `ERROR: ${msg}`] };
    expect(buildJobFeed(job).summary.friendlyReason).toBe(msg);
  });

  const failed = (log: string[], metadata?: Job['metadata']): Job =>
    ({ job_id: 'j', label: 'Job', status: 'failed', created_at: 1, log, metadata });
  const plex = { type: 'playlist-pipeline', action: 'sync_plex', name: 'Gym' };

  it('a non-Plex job keeps its own connection error instead of a Plex message', () => {
    expect(buildJobFeed(failed(['ERROR: Library connection failed'])).summary.friendlyReason).toBe('Library connection failed.');
  });

  it('a Plex sync job still gets the Plex wording for its connection and no-tracks failures', () => {
    expect(buildJobFeed(failed(['ERROR: connection refused'], plex)).summary.friendlyReason).toBe('Plex sync failed while connecting to Plex.');
    expect(buildJobFeed(failed(['ERROR: No Beets library tracks are available to sync to Plex'], plex)).summary.friendlyReason)
      .toBe('No matching Beets library tracks were available for the Plex playlist sync.');
  });

  it('a non-playlist job keeps underscores and Plex words in its own reason verbatim', () => {
    const msg = 'Could not read album My_Album (library_unavailable); No Beets library tracks are available to sync to Plex.';
    expect(buildJobFeed(failed([`ERROR: ${msg}`])).summary.friendlyReason).toBe(msg);
  });

  it('a technical ERROR line is not shown as the reason; the generic sentence is (QA F2)', () => {
    const generic = 'The backend reported a failure. Open raw log for the technical details.';
    for (const line of [
      'ERROR: download-import-rg-0f3a is already running (lock workflow:download-rg:0f3a)',
      "ERROR: [Errno 13] Permission denied: '/music/Artist/Album/01 Intro.flac'",
      "ERROR: 'mb_albumid'",
      "ERROR: KeyError: 'mb_albumid'",
      'ERROR: Traceback (most recent call last):',
    ]) expect(buildJobFeed(failed([line])).summary.friendlyReason, line).toBe(generic);
    expect(buildJobFeed(failed(['ERROR: x'], undefined)).summary.friendlyReason).toBe('X.');
  });

  it('a playlist job still gets its friendly wording', () => {
    expect(buildJobFeed(failed(['ERROR: playlist-pipeline step write_m3u failed'], { type: 'playlist-pipeline', action: 'export', name: 'Gym' }))
      .summary.friendlyReason).toBe('Playlist job step write m3u failed.');
  });
});

describe('a job whose result waits in Review is not "completed" (#889 round 12)', () => {
  const base: Job = { job_id: 'j', label: 'Download', status: 'success', created_at: 1 };
  it('reads queued_for_review from the full result or the list summary, for any job type', () => {
    for (const job of [{ ...base, result: { queued_for_review: true } },
      { ...base, metadata: { type: 'anything-else' }, result_summary: { type: 'dict', scalars: { queued_for_review: true } } }] as Job[]) {
      expect(jobInReview(job)).toBe(true);
      const { summary } = buildJobFeed(job);
      expect(summary.statusLabel).toBe('Waiting in Review');
      expect(summary.inReview).toBe(true);
      expect(summary.resultTitle).toMatch(/waiting in Review for a decision/);
      expect(summary.resultTitle).not.toMatch(/completed/i);
    }
    expect(jobInReview({ ...base, result: { queued_for_review: false } })).toBe(false);
    expect(jobInReview({ ...base, status: 'failed', result: { queued_for_review: true } })).toBe(false);
    expect(buildJobFeed(base).summary.statusLabel).toBe('Completed');
  });

  it("reads outcome 'review' from the full result or the list summary (#889 round 13)", () => {
    expect(jobInReview({ ...base, result: { outcome: 'review' } })).toBe(true);
    expect(jobInReview({ ...base, result_summary: { type: 'dict', scalars: { outcome: 'review' } } } as Job)).toBe(true);
    expect(jobInReview({ ...base, result: { outcome: 'failed', queued_for_review: true } })).toBe(false);
  });

  it.each([
    ['failed', 'no_results', 'error', 'Download failed', 'No download source had a usable copy of this album.'],
    ['staged', 'staged_for_slot_gate', 'warning', 'Downloaded, not imported', 'Downloaded; the files wait for track verification before they are imported.'],
    ['not_imported', 'tracks_missing', 'warning', 'Downloaded, not imported', 'Some tracks were added, but the album is still missing tracks.'],
    ['already_complete', 'already_complete', 'success', 'Already in your library', 'This album is already complete in the library, so nothing was downloaded.'],
    ['review', 'queued_for_review', 'warning', 'Waiting in Review', /waiting in Review for a decision/],
    ['imported', '', 'success', 'Completed', /completed/],
  ])('a download with outcome %s (%s) has its own status, label and result in both shapes (#890 QA B1)', (outcome, code, tone, label, title) => {
    for (const job of [{ ...base, result: { outcome, reason_code: code } },
      { ...base, result_summary: { type: 'dict', scalars: { outcome, reason_code: code } } }] as Job[]) {
      const { summary, items } = buildJobFeed(job);
      expect(summary.status).toBe(tone);
      expect(summary.statusLabel).toBe(label);
      expect(summary.resultTitle).toMatch(title);
      const final = items.find((item) => item.id === 'final-j');
      expect(final?.status).toBe(tone);
      expect(final?.title).toMatch(title);
      if (outcome !== 'imported') {
        expect(summary.statusLabel).not.toBe('Completed');
        expect(`${summary.resultTitle} ${final?.title}`).not.toMatch(/completed/i);
      }
    }
  });

  it('a Find Music build whose Lidarr list ran out of time is Partial, never a plain success (F6)', () => {
    const scalars = { ok: true, degraded: true, outcome: 'partial', reason_code: 'lidarr_over_budget', lidarr_pages: 68,
      lidarr_rows: 17000, lidarr_total: 40000, lidarr_deadline_seconds: 600, lidarr_last_good_at: null };
    for (const job of [{ ...base, result: scalars }, { ...base, result_summary: { type: 'dict', scalars } }] as Job[]) {
      const { summary, items } = buildJobFeed(job);
      expect(summary.status).toBe('warning');
      expect(summary.statusLabel).toBe('Partial');
      expect(summary.resultTitle).toBe(`Partial: the Lidarr wanted list stopped at the 10-minute limit after 68 pages (${(17000).toLocaleString()} of ${(40000).toLocaleString()} wanted albums). Find Music lists library albums only.`);
      expect(items.find((item) => item.id === 'final-j')?.title).toBe(summary.resultTitle);
    }
    const failed = buildJobFeed({ ...base, result: { outcome: 'partial', reason_code: 'lidarr_wanted_failed' } });
    expect(failed.summary.resultTitle).toBe('Partial: the Lidarr wanted list could not be read. Find Music lists library albums only.');
    const shown = buildJobFeed({ ...base, result: { outcome: 'partial', reason_code: 'lidarr_wanted_failed', lidarr_rows_shown: 1200 } });
    expect(shown.summary.resultTitle).toBe(`Partial: the Lidarr wanted list could not be read. Find Music lists library albums and ${(1200).toLocaleString()} Lidarr albums from an earlier, incomplete read.`);
    const kept = buildJobFeed({ ...base, result: { outcome: 'partial', reason_code: 'lidarr_wanted_failed', lidarr_rows_shown: 1200, lidarr_last_good_at: 1_700_000_000 } });
    expect(kept.summary.resultTitle).toContain('Lidarr albums read so far or kept from the last good list; the last complete Lidarr list is from ');
    const partRead = buildJobFeed({ ...base, result: { outcome: 'partial', reason_code: 'lidarr_wanted_failed', lidarr_rows_shown: 1200, lidarr_pages: 3 } });
    expect(partRead.summary.resultTitle).toContain('Lidarr albums read so far.');
    expect(partRead.summary.resultTitle).not.toMatch(/last good/);
  });

  it('a running Lidarr fetch shows its page progress (F6)', () => {
    const job: Job = { ...base, status: 'running', state: { phase: 'lidarr', done: 750, total: 1000,
      current_task: 'Reading the Lidarr wanted list: page 3, 750 of 1,000 wanted albums' } };
    const { summary } = buildJobFeed(job);
    expect(summary.progressText).toBe(`750 / ${(1000).toLocaleString()} (75%)`);
  });
});

describe('not checked is never no match (#252 NF-4)', () => {
  it('maps AcoustID failures to not-checked notices', () => {
    expect(acoustidNotCheckedText('not_configured')).toMatch(/ACOUSTID_API_KEY/);
    expect(acoustidNotCheckedText('auth_failed')).toMatch(/rejected/);
    expect(acoustidNotCheckedText('lookup_failed')).toMatch(/not checked/);
    expect(acoustidNotCheckedText('no_result')).toBe('');
    expect(acoustidNotCheckedText('')).toBe('');
    expect(fingerprintNotCheckedLabel('unavailable', 'rate limited')).toBe('Not checked (rate limited)');
    expect(fingerprintNotCheckedLabel('auth_failed')).toBe('Not checked (auth failed)');
    expect(fingerprintNotCheckedLabel('no_result')).toBeNull();
  });

  it('renders the AcoustID notice next to the MusicBrainz one', () => {
    render(<MusicBrainzUnavailableNotice acoustidStatus="auth_failed" />);
    expect(screen.getByRole('status').textContent).toMatch(/AcoustID rejected the API key/);
  });
});

describe('playlist sync summary (#343)', () => {
  it('shows totals, next run and failures in the status line', () => {
    const label = playlistSyncStatusLabel({
      ok: true, enabled: true, interval: 3600, running: false, last_run: 1_700_000_000, next_run_at: 1_700_003_600,
      last_result: { playlists_updated: 2, playlists_failed: 1, playlists_skipped_busy: 1, plex_writes: 4, pending: 3 },
    });
    expect(label).toMatch(/Auto every 60 min/);
    expect(label).toMatch(/Next /);
    expect(label).toMatch(/1 failed · 1 skipped \(busy\) · 4 Plex writes · 3 pending/);
  });

  it('lists failed, busy and pending playlists with reasons, and the legacy import notice', () => {
    render(<PlaylistSyncSummary status={{
      ok: true, enabled: false, interval: 0, running: false,
      last_result: {
        legacy_imported: ['Old Mix'],
        details: [
          { name: 'Broken', updated: false, error: 'sync_failed', error_type: 'OSError' },
          { name: 'Busy', updated: false, skipped_reason: 'pipeline_running' },
          { name: 'Partly', updated: true, pending_count: 1, pending: [{ artist: 'A', title: 'T', reason: 'not in the Beets library' }] },
          { name: 'Fine', updated: true, pending_count: 0 },
        ],
      },
    }} />);
    expect(screen.getByText(/older playlists folder \(Old Mix\)/)).toBeTruthy();
    expect(screen.getByText(/Sync failed \(OSError\)/)).toBeTruthy();
    expect(screen.getByText(/download or import job for this playlist was running/)).toBeTruthy();
    expect(screen.getByText(/A - T: not in the Beets library/)).toBeTruthy();
    expect(screen.queryByText(/Fine/)).toBeNull();
  });
});

describe('System, transactions and qBittorrent', () => {
  it('shows a short revision next to the version', () => {
    expect(versionLabel('0.4.0', '0123456789abcdef')).toBe('Version 0.4.0 (0123456)');
    expect(versionLabel('0.4.0', 'unknown')).toBe('Version 0.4.0');
    expect(versionLabel('0.4.0')).toBe('Version 0.4.0');
  });

  it('reports restored and adopted rollback counts', () => {
    expect(rollbackSuccessMessage({ restored: 5, adopted: 2 })).toMatch(/5 items restored \(2 were already back/);
    expect(rollbackSuccessMessage({ restored: 1 })).toBe('Rollback finished: 1 item restored.');
    expect(rollbackSuccessMessage({ job_id: 'j' })).toBe('Rollback job started: j');
    expect(rollbackSuccessMessage({})).toBe('Rollback finished.');
  });

});
