// QA of PR #891, round 5, and the external review of 8d584783.
// HIGH-1: an import whose outcome is unknown keeps its item out of the queue
//         until reconciliation proves the job ended (no duplicate import).
// K2:     a reconciliation that hands over to a new poller does not release
//         the new poller's guard; pollers for one item never overlap.
// K3:     a held refinement for an item that a reload no longer lists is
//         dropped, so the same id coming back starts fresh.
// R3:     the apply dialog shows the Release Group, Release, files and
//         destination that the request then submits.
// R4:     AI provider and Find Match failures are shown in plain words; raw
//         provider text never reaches the page.
// Probes 891e/891f (QA): a held refinement never alters a confirmed
//         submission, and replays onto its own item after a cursor move.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ReviewItem } from '../src/api/types';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getReviewQueue: vi.fn(),
    getLibraryMissingMbIds: vi.fn(),
    suggestFolder: vi.fn(),
    suggestAlbum: vi.fn(),
    previewImportTarget: vi.fn(),
    validateManualMusicBrainzId: vi.fn(),
    deletePendingReview: vi.fn(),
    getFolderStats: vi.fn(),
    decideImportReviewRemote: vi.fn(),
    matchAlbum: vi.fn(),
    importWithId: vi.fn(),
    getJob: vi.fn(),
    reconcileImportJob: vi.fn(),
  };
});

vi.mock('../src/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/lib/api')>();
  return { ...actual, apiGet: vi.fn(() => new Promise(() => undefined)) };
});

import * as client from '../src/api/client';
import { apiGet } from '../src/lib/api';
import { ImportReviewPage } from '../src/features/importReview/ImportReviewPage';

const mocked = vi.mocked(client);
const RG = '11111111-2222-4333-8444-555555555555';
const REL = '66666666-7777-4888-9999-aaaaaaaaaaaa';
const FOLDER = '/downloads/Artist/First Album';
const TRACK = `${FOLDER}/01.flac`;
const DESTINATION = '/music/Artist/First Album (2000)';
// Stands in for a credential quoted in a provider body; must never reach the
// page. Deliberately not key-shaped, so the repo secret scan stays strict.
const FAKE_KEY = 'Bearer FAKE-PROVIDER-CREDENTIAL-91c4e2';

function pendingItem(album: string, extra: Record<string, unknown> = {}): ReviewItem {
  return {
    id: `pending:/downloads/Artist/${album}`,
    type: 'pending_ai',
    path: `/downloads/Artist/${album}`,
    album,
    artist: 'Artist',
    ...extra,
  } as unknown as ReviewItem;
}

const FIRST = pendingItem('First Album');
const WITH_CANDIDATE = {
  evidence: { top_candidates: [{ mb_albumid: REL, mb_releasegroupid: RG, album: 'Cand One', artist: 'Artist', score: 0.9, tracks: 1 }] },
};

function libraryAlbum(): ReviewItem {
  return {
    id: 'library:7', type: 'library_no_mb', target_kind: 'album', album_id: 7, title: 'An Album', album: 'An Album',
    artist: 'Artist', path: '/music/Artist/An Album', mb_releasegroupid: RG, mb_albumid: REL, identity_validated: true,
    evidence: WITH_CANDIDATE.evidence,
  } as unknown as ReviewItem;
}

function match(rg: string, rel: string, track: string) {
  return {
    release_group_id: rg, representative_release_id: rel, artist: 'Artist', album: 'First Album', year: '2000',
    track_mapping: [{ num: 1, status: 'matched', source_path: track, local_title: 't1', mb_title: 'T1', mb_trackid: '' }],
    preflight_status: 'passed', preflight_reason: '', is_release_group_usable: true, is_partial_import: false,
    identity_validated: true, source: 'manual', confidence_level: 'high', confidence_score: 0.97,
    is_importable: true, auto_fix_eligible: true, preflight_ok: true,
  };
}

const TRACKLIST = {
  ok: true, mb_track_count: 1, local_track_count: 1, matched_count: 1, extra_count: 0, preflight: { ok: true },
  comparison: [{ num: 1, status: 'matched', source_path: TRACK, local_title: 't1', mb_title: 'T1' }],
};

function deferred() {
  let resolve: (value: unknown) => void = () => undefined;
  let reject: (reason: unknown) => void = () => undefined;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function httpError(status: number, message: string) {
  return Object.assign(new Error(message), { httpStatus: status });
}

function queue(items: ReviewItem[]) {
  return { ok: true, items, total: items.length, counts: { all: items.length, pending_ai: items.length } } as never;
}

function renderPage(mode?: 'missing_ids') {
  return render(<MemoryRouter><ImportReviewPage active mode={mode} /></MemoryRouter>);
}

async function settle() {
  await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
}

/** Past one poll interval (2.5 s), with fake timers. */
async function nextPoll() {
  await act(async () => { await vi.advanceTimersByTimeAsync(2600); });
}

const safePreview = {
  ok: true, safe: true, status: 'safe', blocked_reasons: [], warnings: [], album_path: DESTINATION,
  tracks_to_import_count: 1, real_conflict_count: 0, tracks: [{ source_path: TRACK }],
};

async function validateId(value: string) {
  fireEvent.change(screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/), { target: { value } });
  fireEvent.click(screen.getByRole('button', { name: 'Validate ID' }));
  await settle();
}

function seedUnknownJob(item: ReviewItem, jobId: string) {
  localStorage.setItem('importReview_backgroundJobs', JSON.stringify({
    [item.id]: { jobId, status: 'status_unknown', label: 'Import', requestKind: 'import', message: 'Status unknown — reconciliation needed.', item, retryCount: 3 },
  }));
  localStorage.setItem('importReview_submittedIds', JSON.stringify([item.id]));
}

async function confirmRemove() {
  fireEvent.click(screen.getByTestId('review-dismiss-button'));
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(Array.from(dialog.querySelectorAll('button')).filter((b) => !/cancel/i.test(b.textContent || '')).pop()!);
  await waitFor(() => expect(mocked.deletePendingReview).toHaveBeenCalledTimes(1));
}

function holdTracklist() {
  const tracks = deferred();
  vi.mocked(apiGet).mockImplementation(((url: string) => (
    url.startsWith('/api/candidates/') ? tracks.promise : new Promise(() => undefined)
  )) as never);
  return tracks;
}

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(JSON.stringify({ ok: true, items: [] }), { status: 200 }))));
  mocked.getReviewQueue.mockResolvedValue(queue([FIRST, pendingItem('Second Album')]));
  mocked.previewImportTarget.mockResolvedValue(safePreview as never);
  mocked.getFolderStats.mockResolvedValue({ ok: true, exists: true, audio_count: 2, total_count: 3 } as never);
  mocked.decideImportReviewRemote.mockResolvedValue({ ok: true, decisions: [{ can_apply: true }] } as never);
  mocked.getJob.mockReturnValue(new Promise(() => undefined) as never);
  mocked.reconcileImportJob.mockReturnValue(new Promise(() => undefined) as never);
  mocked.matchAlbum.mockReturnValue(new Promise(() => undefined) as never);
  mocked.importWithId.mockReturnValue(new Promise(() => undefined) as never);
  mocked.validateManualMusicBrainzId.mockResolvedValue({
    ok: true, message: 'Release group validated.', release_group_id: RG, representative_release_id: REL,
    selected_match: match(RG, REL, TRACK),
  } as never);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('HIGH-1: an import with an unknown outcome stays protected', () => {
  it('lost connection, failed reconciliation, Refresh: the item cannot be imported a second time', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocked.getReviewQueue.mockResolvedValue(queue([FIRST]));
    mocked.importWithId.mockResolvedValue({ ok: true, job_id: 'job-1' } as never);
    mocked.getJob.mockRejectedValue(new Error('Failed to fetch'));
    mocked.reconcileImportJob.mockRejectedValue(new Error('Failed to fetch'));
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    const importButton = await screen.findByRole('button', { name: 'Complete Verified Import' });
    await waitFor(() => expect((importButton as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(importButton);
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.importWithId).toHaveBeenCalledTimes(1));
    // Three lost polls, then reconciliation fails too.
    await nextPoll();
    await nextPoll();
    await nextPoll();
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    await screen.findByRole('button', { name: 'Retry status' });

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(mocked.getReviewQueue.mock.calls.length).toBeGreaterThan(1));
    await settle();
    // The item is still out of the queue, and its row cannot be dismissed.
    expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Complete Verified Import' })).toBeNull();
    expect(screen.queryByTitle('Dismiss')).toBeNull();
    expect(screen.getByRole('button', { name: 'Retry status' })).toBeTruthy();
    // Clear queue keeps it too.
    fireEvent.click(screen.getByRole('button', { name: 'Clear queue' }));
    await settle();
    expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull();
    expect(mocked.importWithId).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/checking whether the import finished/)).toBeTruthy();
  }, 20000);

  it('Retry status that proves the job failed returns the item to the queue', async () => {
    seedUnknownJob(FIRST, 'job-1');
    mocked.getReviewQueue.mockResolvedValue(queue([FIRST]));
    mocked.reconcileImportJob.mockResolvedValue({ ok: true, status: 'failed', note: 'Import job failed.' } as never);
    renderPage();
    await screen.findByRole('button', { name: 'Retry status' });
    expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Retry status' }));
    await screen.findByRole('heading', { level: 2, name: /First Album/ });
  });
});

describe('K2: a reconciliation hands its guard to the poller it starts', () => {
  it('the old reconciliation settling does not release the new poller; no second reconciliation overlaps it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    seedUnknownJob(FIRST, 'job-1');
    const second = deferred();
    mocked.reconcileImportJob
      .mockResolvedValueOnce({ ok: true, status: 'running', job_id: 'job-2', note: 'Import job is running.' } as never)
      .mockReturnValueOnce(second.promise as never);
    mocked.getJob.mockRejectedValue(new Error('Failed to fetch'));
    renderPage();
    await screen.findByRole('button', { name: 'Retry status' });
    fireEvent.click(screen.getByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    await settle();
    // The new poller for job-2 loses its connection and starts its own reconciliation.
    await nextPoll();
    await nextPoll();
    await nextPoll();
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(2));
    expect(mocked.reconcileImportJob.mock.calls[1][0]).toBe('job-2');
    // That reconciliation is still running, so the item is still in flight:
    // another Retry status is refused.
    fireEvent.click(await screen.findByRole('button', { name: 'Retry status' }));
    fireEvent.click(screen.getByRole('button', { name: 'Reconcile all' }));
    await settle();
    expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(2);
    expect(mocked.getJob.mock.calls.every(([id]) => id === 'job-2')).toBe(true);
    expect(mocked.getJob).toHaveBeenCalledTimes(3);
  }, 20000);
});

describe('K3: held refinements do not outlive their item', () => {
  it('a reload without the item drops its held refinement; the same id coming back gets nothing stale', async () => {
    const tracks = holdTracklist();
    mocked.getReviewQueue.mockResolvedValue(queue([pendingItem('First Album', WITH_CANDIDATE), pendingItem('Second Album')]));
    const remove = deferred();
    mocked.deletePendingReview.mockReturnValue(remove.promise as never);
    renderPage();
    await screen.findAllByText(/Cand One/);
    await waitFor(() => expect(vi.mocked(apiGet)).toHaveBeenCalledWith(expect.stringContaining('/api/candidates/'), expect.anything()));
    await confirmRemove();
    // The tracklist refinement arrives while Remove runs: it is held.
    await act(async () => { tracks.resolve(TRACKLIST); });
    await settle();
    // A reload no longer lists the item.
    mocked.getReviewQueue.mockResolvedValue(queue([pendingItem('Second Album')]));
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await screen.findByRole('heading', { level: 2, name: /Second Album/ });
    await act(async () => { remove.reject(new Error('remove failed: nope')); });
    await settle();
    // The same id comes back, now with no candidate of its own.
    mocked.previewImportTarget.mockClear();
    mocked.getReviewQueue.mockResolvedValue(queue([FIRST, pendingItem('Second Album')]));
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await screen.findByText(/2 of 2 shown/);
    // Let the reload settle first, or the cursor key can land on the old list (CI flake).
    await settle();
    fireEvent.keyDown(window, { key: '[' });
    await screen.findByRole('heading', { level: 2, name: /First Album/ });
    await settle();
    expect(JSON.stringify(mocked.previewImportTarget.mock.calls)).not.toContain(RG);
    expect(screen.queryByText(RG)).toBeNull();
  });
});

describe('R3: the apply dialog shows what the request submits', () => {
  it('shows the Release Group, Release, files and destination; the request sends exactly those', async () => {
    mocked.getReviewQueue.mockResolvedValue(queue([FIRST]));
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    const importButton = await screen.findByRole('button', { name: 'Complete Verified Import' });
    await waitFor(() => expect((importButton as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(importButton);
    const shown = within(await screen.findByTestId('apply-submission'));
    expect(shown.getByText(RG)).toBeTruthy();
    expect(shown.getByText(REL)).toBeTruthy();
    expect(shown.getByText(/Release ID \(edition imported\)/)).toBeTruthy();
    expect(shown.getByText(/Artist – First Album \(2000\)/)).toBeTruthy();
    expect(shown.getByText(TRACK)).toBeTruthy();
    // preview.album_path is Web Manager's layout, not Beets' paths: config;
    // the dialog must never present it as where Beets writes.
    expect(shown.queryByText(DESTINATION)).toBeNull();
    expect(shown.getByText(/the folder your Beets path template gives this album/)).toBeTruthy();
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.importWithId).toHaveBeenCalledTimes(1));
    const sent = mocked.importWithId.mock.calls[0][0];
    expect(sent.mb_releasegroupid).toBe(RG);
    expect(sent.mb_albumid).toBe(REL);
    expect(sent.selected_source_files).toEqual([TRACK]);
  });
});

describe('R4: provider and Find Match failures are shown in plain words', () => {
  async function runFindMatch() {
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    await settle();
  }

  it('AI provider HTTP 402 with a provider body: plain reason, raw body and key never shown', async () => {
    const reason = `OpenRouter HTTP 402: {"error":{"message":"Insufficient credits for key ${FAKE_KEY}"}}`;
    mocked.suggestFolder.mockResolvedValue({
      ok: true, ai_available: false, ai_unavailable_reason: reason,
      suggestion: { mb_valid: true, mb_albumid: REL, mb_releasegroupid: RG, confidence: 'high', ai_available: false, ai_unavailable_reason: reason },
    } as never);
    await runFindMatch();
    await screen.findByText(/AI ranking was not used/);
    expect(document.body.textContent).not.toContain(FAKE_KEY);
    expect(document.body.textContent).not.toContain('Insufficient credits');
    expect(screen.getByText(/out of credit or over its quota\./)).toBeTruthy();
    expect(document.body.textContent).not.toContain('HTTP 402');
  });

  it('an unclassified HTTP 503 from Find Match: plain message, raw response text never shown', async () => {
    mocked.suggestFolder.mockRejectedValue(httpError(503, `<html>upstream connect error ref=${FAKE_KEY}</html>`));
    await runFindMatch();
    expect(document.body.textContent).not.toContain(FAKE_KEY);
    expect(document.body.textContent).not.toContain('upstream connect error');
    expect(screen.getByText(/matching service is unavailable\./)).toBeTruthy();
    expect(document.body.textContent).not.toContain('HTTP 503');
  });

  it('a Find Match HTTP 402 whose message quotes the provider and a key: plain message only', async () => {
    mocked.suggestFolder.mockRejectedValue(httpError(402, `provider said: payment required for ${FAKE_KEY}`));
    await runFindMatch();
    expect(document.body.textContent).not.toContain(FAKE_KEY);
    expect(document.body.textContent).not.toContain('provider said');
    expect(screen.getByText(/AI provider is out of credit\./)).toBeTruthy();
    expect(document.body.textContent).not.toContain('HTTP 402');
  });

  it('a successful Find Match whose reason quotes a provider body and a key: only fixed sentences are shown', async () => {
    const reason = `Ranked by provider: {"choices":[{"message":"pick 1"}],"key":"${FAKE_KEY}"} HTTP 503 upstream`;
    mocked.suggestFolder.mockResolvedValue({
      ok: true, ai_available: true,
      suggestion: { mb_valid: true, mb_albumid: REL, mb_releasegroupid: RG, confidence: 'high', ai_available: true, reason },
    } as never);
    await runFindMatch();
    await screen.findByText(/Verify the release-group ID before applying/);
    expect(document.body.textContent).not.toContain(FAKE_KEY);
    expect(document.body.textContent).not.toContain('Ranked by provider');
    expect(document.body.textContent).not.toContain('HTTP 503');
  });

  it('nothing matched (AI available): says no match was found, never "verify the release-group ID"', async () => {
    mocked.suggestFolder.mockResolvedValue({
      ok: true, ai_available: true,
      suggestion: { candidate_index: -1, mb_valid: false, mb_albumid: '', confidence: 'low', ai_available: true, reason: `raw reason ${FAKE_KEY}` },
    } as never);
    await runFindMatch();
    await screen.findByText(/No MusicBrainz match was found\. Enter a MusicBrainz ID by hand/);
    expect(screen.queryByText(/Verify the release-group ID/)).toBeNull();
    expect(document.body.textContent).not.toContain(FAKE_KEY);
    expect(screen.queryByRole('link', { name: 'Open on Discogs' })).toBeNull();
  });

  it('nothing matched with a Discogs candidate: fixed wording with its names and a discogs.com link only', async () => {
    const reason = `No MusicBrainz release candidates were found, but a possible match exists on Discogs: raw ${FAKE_KEY}`;
    const discogs = { artist: '21 Savage', album: 'The Slaughter Tape', discogs_url: 'https://www.discogs.com/release/123-The-Slaughter-Tape' };
    mocked.suggestFolder.mockResolvedValue({
      ok: true, ai_available: true,
      suggestion: { candidate_index: -1, mb_valid: false, mb_albumid: '', confidence: 'low', ai_available: true, reason, discogs_candidate: discogs },
    } as never);
    await runFindMatch();
    await screen.findByText(/No MusicBrainz match was found/);
    expect(screen.getByText(/Discogs lists a possible one: 21 Savage – The Slaughter Tape\./)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open on Discogs' }).getAttribute('href')).toBe(discogs.discogs_url);
    expect(document.body.textContent).not.toContain(FAKE_KEY);
    expect(document.body.textContent).not.toContain('possible match exists on Discogs');
  });

  it('MusicBrainz unavailable with a Discogs candidate: only the unavailable notice, no Discogs hint', async () => {
    const discogs = { artist: '21 Savage', album: 'The Slaughter Tape', discogs_url: 'https://www.discogs.com/release/123' };
    mocked.suggestFolder.mockResolvedValue({
      ok: true, ai_available: true, musicbrainz_unavailable: true,
      suggestion: { candidate_index: -1, mb_valid: false, mb_albumid: '', confidence: 'low', ai_available: true, discogs_candidate: discogs },
    } as never);
    await runFindMatch();
    await screen.findAllByText(/MusicBrainz was unavailable/);
    expect(screen.queryByText(/Discogs lists a possible one/)).toBeNull();
    expect(screen.queryByText(/Consider adding it to MusicBrainz/)).toBeNull();
    expect(screen.queryByRole('link', { name: 'Open on Discogs' })).toBeNull();
  });

  it('a Discogs candidate whose URL is not discogs.com is named but not linked', async () => {
    mocked.suggestFolder.mockResolvedValue({
      ok: true, ai_available: true,
      suggestion: {
        candidate_index: -1, mb_valid: false, mb_albumid: '', confidence: 'low', ai_available: true,
        discogs_candidate: { artist: 'A', album: 'B', discogs_url: 'javascript:alert(1)' },
      },
    } as never);
    await runFindMatch();
    await screen.findByText(/Discogs lists a possible one: A – B\./);
    expect(screen.queryByRole('link', { name: 'Open on Discogs' })).toBeNull();
  });
});

describe('Held refinements around a confirmed submission (QA probes 891e, 891f)', () => {
  it('a refinement held across a confirmed Match album never alters the submission, and replays after it fails', async () => {
    const tracks = holdTracklist();
    mocked.getLibraryMissingMbIds.mockResolvedValue({
      ok: true, items: [libraryAlbum()], total: 1, counts: { all: 1, album: 1, item: 0 },
    } as never);
    const matchCall = deferred();
    mocked.matchAlbum.mockReturnValue(matchCall.promise as never);
    renderPage('missing_ids');
    await screen.findAllByText(/Cand One/);
    await waitFor(() => expect(vi.mocked(apiGet)).toHaveBeenCalledWith(expect.stringContaining('/api/candidates/'), expect.anything()));
    fireEvent.click(screen.getByRole('button', { name: 'Match album' }));
    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain(RG);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    const submitted = JSON.stringify(mocked.matchAlbum.mock.calls[0]) + JSON.stringify(mocked.decideImportReviewRemote.mock.calls[0]?.[0]);
    mocked.previewImportTarget.mockClear();
    // The tracklist returns while the mutation runs: held, not applied.
    await act(async () => { tracks.resolve(TRACKLIST); });
    await settle();
    expect(mocked.previewImportTarget).not.toHaveBeenCalled();
    expect((screen.getByRole('button', { name: 'Match album' }) as HTMLButtonElement).disabled).toBe(true);
    await act(async () => { matchCall.reject(new Error('match failed: boom')); });
    await settle();
    await settle();
    expect(mocked.matchAlbum).toHaveBeenCalledTimes(1);
    expect(JSON.stringify(mocked.matchAlbum.mock.calls[0]) + JSON.stringify(mocked.decideImportReviewRemote.mock.calls[0]?.[0])).toBe(submitted);
    expect(screen.getByText(/Starting the job failed/)).toBeTruthy();
  });

  it('a held refinement replays onto its own item even when another item is active', async () => {
    const tracks = holdTracklist();
    mocked.getReviewQueue.mockResolvedValue(queue([pendingItem('First Album', WITH_CANDIDATE), pendingItem('Second Album')]));
    const remove = deferred();
    mocked.deletePendingReview.mockReturnValue(remove.promise as never);
    renderPage();
    await screen.findAllByText(/Cand One/);
    await waitFor(() => expect(vi.mocked(apiGet)).toHaveBeenCalledWith(expect.stringContaining('/api/candidates/'), expect.anything()));
    await confirmRemove();
    await act(async () => { tracks.resolve(TRACKLIST); });
    await settle();
    fireEvent.keyDown(window, { key: ']' });
    await screen.findByRole('heading', { level: 2, name: /Second Album/ });
    mocked.previewImportTarget.mockClear();
    await act(async () => { remove.reject(new Error('remove failed: nope')); });
    await settle();
    await settle();
    // Nothing about First's candidate lands on Second.
    const secondPreviews = mocked.previewImportTarget.mock.calls.filter(([p]) => JSON.stringify(p).includes('Second Album'));
    expect(secondPreviews.some(([p]) => JSON.stringify(p).includes(RG))).toBe(false);
    fireEvent.keyDown(window, { key: '[' });
    await screen.findByRole('heading', { level: 2, name: /First Album/ });
    await waitFor(() => expect(mocked.previewImportTarget).toHaveBeenCalled());
    expect(mocked.previewImportTarget.mock.calls.at(-1)![0].release_group_id).toBe(RG);
  });
});
