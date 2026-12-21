// QA of PR #891 at f0d8f557 (round 6).
// F-R3: every confirmation dialog shows exactly the request it sends: the same
//       MusicBrainz ids, the same file subset, and a plain note when the whole
//       folder or the library album is used (N1).
// F-R1: an import whose outcome stays unknown has a visible way forward (Open
//       job, Retry status, Return to review anyway with a confirmation); an
//       unhandled reconciliation answer stays unknown (N4); a start request
//       that got no answer is an unknown outcome (N5); a resumed poller keeps
//       keepReviewAfterSuccess (N3); a superseded status check writes nothing (N2).
// F-R4: no failure on this page shows raw server text.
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
    suggestItem: vi.fn(),
    previewImportTarget: vi.fn(),
    validateManualMusicBrainzId: vi.fn(),
    deletePendingReview: vi.fn(),
    getFolderStats: vi.fn(),
    decideImportReviewRemote: vi.fn(),
    matchAlbum: vi.fn(),
    importWithId: vi.fn(),
    attachRecording: vi.fn(),
    confirmAttachRecording: vi.fn(),
    getJob: vi.fn(),
    reconcileImportJob: vi.fn(),
    revalidateImportReview: vi.fn(),
  };
});

vi.mock('../src/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/lib/api')>();
  return { ...actual, apiGet: vi.fn(() => new Promise(() => undefined)) };
});

import * as client from '../src/api/client';
import { ImportReviewPage } from '../src/features/importReview/ImportReviewPage';

const mocked = vi.mocked(client);
const RG = '11111111-2222-4333-8444-555555555555';
const REL = '66666666-7777-4888-9999-aaaaaaaaaaaa';
const REC = '12121212-3434-4545-8656-787878787878';
const FOLDER = '/downloads/Artist/First Album';
const TRACK = `${FOLDER}/01.flac`;
const DESTINATION = '/music/Artist/First Album (2000)';
// Text a server or provider might return; none of it may reach the page.
const RAW = 'Traceback (most recent call last): File "/app/backend/routes_import.py", line 9, Error: boom <html>{"detail":"x"}</html> Bearer FAKE-PROVIDER-CREDENTIAL-91c4e2';
const RAW_MARKERS = ['Traceback', '/app/backend', 'Error: boom', '<html', '{"detail"', 'FAKE-PROVIDER-CREDENTIAL'];
const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g;

function pendingItem(album: string): ReviewItem {
  return {
    id: `pending:/downloads/Artist/${album}`, type: 'pending_ai', path: `/downloads/Artist/${album}`, album, artist: 'Artist',
  } as unknown as ReviewItem;
}
const FIRST = pendingItem('First Album');

function libraryAlbum(): ReviewItem {
  return {
    id: 'library:7', type: 'library_no_mb', target_kind: 'album', album_id: 7, title: 'An Album', album: 'An Album',
    artist: 'Artist', path: '/music/Artist/An Album', mb_releasegroupid: RG, mb_albumid: REL, identity_validated: true,
  } as unknown as ReviewItem;
}

function libraryTrack(): ReviewItem {
  return {
    id: 'library:item:5', type: 'library_no_mb', target_kind: 'item', item_id: 5, title: 'A Track', album: 'An Album',
    artist: 'Artist', path: '/music/Artist/An Album/01 A Track.flac', mb_trackid: REC,
  } as unknown as ReviewItem;
}

function match(extra: Record<string, unknown> = {}) {
  return {
    release_group_id: RG, representative_release_id: REL, artist: 'Artist', album: 'First Album', year: '2000',
    track_mapping: [{ num: 1, status: 'matched', source_path: TRACK, local_title: 't1', mb_title: 'T1', mb_trackid: '' }],
    preflight_status: 'passed', preflight_reason: '', is_release_group_usable: true, is_partial_import: false,
    identity_validated: true, source: 'manual', confidence_level: 'high', confidence_score: 0.97,
    is_importable: true, auto_fix_eligible: true, preflight_ok: true,
    ...extra,
  };
}

function deferred() {
  let resolve: (value: unknown) => void = () => undefined;
  const promise = new Promise((res) => { resolve = res; });
  return { promise, resolve };
}

function httpError(status: number, message = RAW, body?: Record<string, unknown>) {
  return Object.assign(new Error(message), { httpStatus: status, body });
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

async function nextPoll() {
  await act(async () => { await vi.advanceTimersByTimeAsync(2600); });
}

async function validateId(value: string) {
  fireEvent.change(screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/), { target: { value } });
  fireEvent.click(screen.getByRole('button', { name: 'Validate ID' }));
  await settle();
}

function seedJob(item: ReviewItem, job: Record<string, unknown>) {
  localStorage.setItem('importReview_backgroundJobs', JSON.stringify({
    [item.id]: { label: 'Import', message: 'Status unknown — reconciliation needed.', item, retryCount: 3, ...job },
  }));
  localStorage.setItem('importReview_submittedIds', JSON.stringify([item.id]));
}

/** The MusicBrainz ids the dialog shows. */
function shownIds(dialog: HTMLElement): Set<string> {
  return new Set(Array.from(dialog.querySelectorAll('[data-mbid-entity]')).flatMap((row) => row.textContent?.match(UUID) ?? []));
}

/** The MusicBrainz ids a request sends (a release-group URL counts as its id). */
function sentIds(request: unknown): Set<string> {
  const { track_mapping: _t, ai_suggestion: _a, ...rest } = (typeof request === 'object' && request ? request : { value: request }) as Record<string, unknown>;
  return new Set(JSON.stringify(rest).match(UUID) ?? []);
}

function expectNoRawText() {
  const text = document.body.textContent || '';
  for (const marker of RAW_MARKERS) expect(text).not.toContain(marker);
}

const safePreview = {
  ok: true, safe: true, status: 'safe', blocked_reasons: [], warnings: [], album_path: DESTINATION,
  tracks_to_import_count: 1, real_conflict_count: 0, tracks: [{ source_path: TRACK }],
};

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(JSON.stringify({ ok: true, items: [] }), { status: 200 }))));
  mocked.getReviewQueue.mockResolvedValue(queue([FIRST]));
  mocked.previewImportTarget.mockResolvedValue(safePreview as never);
  mocked.getFolderStats.mockResolvedValue({ ok: true, exists: true, audio_count: 2, total_count: 3 } as never);
  mocked.decideImportReviewRemote.mockResolvedValue({ ok: true, decisions: [{ can_apply: true }] } as never);
  mocked.getJob.mockReturnValue(new Promise(() => undefined) as never);
  mocked.reconcileImportJob.mockReturnValue(new Promise(() => undefined) as never);
  mocked.matchAlbum.mockReturnValue(new Promise(() => undefined) as never);
  mocked.importWithId.mockReturnValue(new Promise(() => undefined) as never);
  mocked.attachRecording.mockReturnValue(new Promise(() => undefined) as never);
  mocked.confirmAttachRecording.mockReturnValue(new Promise(() => undefined) as never);
  mocked.validateManualMusicBrainzId.mockResolvedValue({
    ok: true, message: 'Release group validated.', release_group_id: RG, representative_release_id: REL, selected_match: match(),
  } as never);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('F-R3: each confirmation dialog shows exactly the request it sends', () => {
  it('Complete Verified Import: ids, files and destination equal the import body', async () => {
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    const button = await screen.findByRole('button', { name: 'Complete Verified Import' });
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(button);
    const dialog = await screen.findByRole('dialog');
    const shown = shownIds(dialog);
    const text = dialog.textContent || '';
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.importWithId).toHaveBeenCalledTimes(1));
    const body = mocked.importWithId.mock.calls[0][0];
    expect(shown).toEqual(sentIds(body));
    expect(body.selected_source_files).toEqual([TRACK]);
    for (const file of body.selected_source_files ?? []) expect(text).toContain(file);
    expect(text).toContain(DESTINATION);
  });

  it('Match album with a stored Release Group: the dialog shows the stored Release that is sent (QA probe 891g)', async () => {
    mocked.getLibraryMissingMbIds.mockResolvedValue({ ok: true, items: [libraryAlbum()], total: 1, counts: { all: 1, album: 1, item: 0 } } as never);
    renderPage('missing_ids');
    fireEvent.click(await screen.findByRole('button', { name: 'Match album' }));
    const dialog = await screen.findByRole('dialog');
    const shown = shownIds(dialog);
    const text = dialog.textContent || '';
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    const [, mbId] = mocked.matchAlbum.mock.calls[0];
    expect(mbId).toBe(REL);
    expect(shown.has(REL)).toBe(true);
    expect(text).not.toMatch(/Beets picks the release/);
    // N1: no file list; the dialog says plainly what is matched and where it goes.
    expect(text).toMatch(/Every track of this library album is matched again/);
    expect(text).toMatch(/Destination:/);
  });

  it('Match album with a Release Group only: sends its URL and says Beets picks the edition', async () => {
    const item = { ...libraryAlbum(), mb_albumid: '' } as unknown as ReviewItem;
    mocked.getLibraryMissingMbIds.mockResolvedValue({ ok: true, items: [item], total: 1, counts: { all: 1, album: 1, item: 0 } } as never);
    renderPage('missing_ids');
    fireEvent.click(await screen.findByRole('button', { name: 'Match album' }));
    const dialog = await screen.findByRole('dialog');
    const shown = shownIds(dialog);
    const text = dialog.textContent || '';
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    const [, mbId] = mocked.matchAlbum.mock.calls[0];
    expect(mbId).toContain(`/release-group/${RG}`);
    expect(shown).toEqual(sentIds(mbId));
    expect(text).toMatch(/Beets picks the release/);
  });

  it('Confirm match & import: the file subset and destination come from the snapshot and equal the body', async () => {
    mocked.validateManualMusicBrainzId.mockResolvedValue({
      ok: true, message: 'Release group validated.', release_group_id: RG, representative_release_id: REL,
      selected_match: match({ is_importable: false, manual_import_allowed: true }),
    } as never);
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    fireEvent.click(await screen.findByTestId('review-confirm-import-button'));
    const dialog = await screen.findByRole('dialog');
    const shown = shownIds(dialog);
    expect(dialog.textContent).toContain(TRACK);
    expect(dialog.textContent).toContain(DESTINATION);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm match & import' }));
    await waitFor(() => expect(mocked.importWithId).toHaveBeenCalledTimes(1));
    const body = mocked.importWithId.mock.calls[0][0];
    expect(shown).toEqual(sentIds(body));
    expect(body.selected_source_files).toEqual([TRACK]);
  });

  it('Attach recording ID and its review confirmation: the shown Recording ID is the one sent', async () => {
    mocked.getLibraryMissingMbIds.mockResolvedValue({ ok: true, items: [libraryTrack()], total: 1, counts: { all: 1, album: 0, item: 1 } } as never);
    mocked.attachRecording.mockRejectedValue(Object.assign(new Error('Review required.'), {
      body: { ok: false, code: 'review_confirmation_required', candidate: { mb_trackid: REC, decision_version: 'v1' } },
      httpStatus: 409,
    }));
    renderPage('missing_ids');
    fireEvent.click(await screen.findByRole('button', { name: 'Attach recording ID' }));
    const first = await screen.findByRole('dialog');
    const firstShown = shownIds(first);
    fireEvent.click(within(first).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.attachRecording).toHaveBeenCalledTimes(1));
    expect(firstShown).toEqual(sentIds(mocked.attachRecording.mock.calls[0][1]));
    const review = await screen.findByRole('dialog', { name: /Confirm Recording ID/ });
    const reviewShown = shownIds(review);
    fireEvent.change(within(review).getByLabelText(/Confirmation reason/), { target: { value: 'Checked by ear.' } });
    fireEvent.click(Array.from(review.querySelectorAll('button')).filter((b) => !/cancel/i.test(b.textContent || '')).pop()!);
    await waitFor(() => expect(mocked.confirmAttachRecording).toHaveBeenCalledTimes(1));
    expect(reviewShown).toEqual(sentIds(mocked.confirmAttachRecording.mock.calls[0][1]));
  });
});

describe('F-R1: an unknown outcome has a way forward', () => {
  it('persistent reconciliation failure: visible entry with Open job, Retry status and Return to review anyway; no raw text (QA probe 891h)', async () => {
    seedJob(FIRST, { jobId: 'job-9', status: 'status_unknown' });
    mocked.reconcileImportJob.mockRejectedValue(httpError(400, 'HTTP 400: Source path is not allowed: /downloads/Artist/First Album (traceback: KeyError)'));
    renderPage();
    for (let i = 0; i < 3; i += 1) {
      fireEvent.click(await screen.findByRole('button', { name: 'Retry status' }));
      await settle();
    }
    expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(3);
    expect(screen.getByText(/Outcome unknown:/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open job' }).getAttribute('href')).toBe('/jobs?job=job-9');
    expect(screen.getByRole('button', { name: 'Return to review anyway' })).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/traceback|not allowed|KeyError/i);
    expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull();
  });

  it('Return to review anyway asks first, sends no import, and only then shows the item', async () => {
    seedJob(FIRST, { jobId: 'job-9', status: 'status_unknown' });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Return to review anyway' }));
    let dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toMatch(/may have completed/);
    expect(dialog.textContent).toMatch(/Check the Library/);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await settle();
    expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Return to review anyway' }));
    dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Return to review' }));
    await screen.findByRole('heading', { level: 2, name: /First Album/ });
    expect(mocked.importWithId).not.toHaveBeenCalled();
    expect(mocked.matchAlbum).not.toHaveBeenCalled();
  });

  it('N4: a reconciliation answer the page does not handle leaves the outcome unknown', async () => {
    seedJob(FIRST, { jobId: 'job-9', status: 'status_unknown' });
    mocked.reconcileImportJob.mockResolvedValue({ ok: true, job_id: 'job-9', status: 'queued', reconciled: true } as never);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull();
    expect(screen.queryByText(/returned to review/i)).toBeNull();
    expect(screen.getByText(/Outcome still unknown/)).toBeTruthy();
  });

  it('N5: a start request that got no answer is an unknown outcome, not an actionable item', async () => {
    mocked.importWithId.mockRejectedValue(Object.assign(new Error(RAW), { httpStatus: 0, isNetworkError: true }));
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    const button = await screen.findByRole('button', { name: 'Complete Verified Import' });
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(button);
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.importWithId).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.queryByRole('button', { name: 'Complete Verified Import' })).toBeNull();
    expectNoRawText();
    expect(screen.getByText(/may have started/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Retry status' })).toBeTruthy();
    mocked.getReviewQueue.mockClear();
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(mocked.getReviewQueue).toHaveBeenCalled());
    await settle();
    expect(screen.queryByRole('button', { name: 'Complete Verified Import' })).toBeNull();
    expect(mocked.importWithId).toHaveBeenCalledTimes(1);
  });

  it('N3: a resumed poller keeps keepReviewAfterSuccess (a partial import stays in review)', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    seedJob(FIRST, { jobId: 'job-3', status: 'running', keepReviewAfterSuccess: true });
    mocked.getJob.mockResolvedValue({ job_id: 'job-3', status: 'success', log: [] } as never);
    mocked.deletePendingReview.mockResolvedValue({ ok: true } as never);
    renderPage();
    await settle();
    await nextPoll();
    await waitFor(() => expect(mocked.getJob).toHaveBeenCalled());
    await screen.findByText(/complete\./);
    expect(mocked.deletePendingReview).not.toHaveBeenCalled();
  }, 20000);

  it('N2: a status check superseded by Return to review writes nothing when it resolves late', async () => {
    seedJob(FIRST, { jobId: 'job-9', status: 'status_unknown' });
    const late = deferred();
    mocked.reconcileImportJob.mockReturnValue(late.promise as never);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: 'Return to review anyway' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Return to review' }));
    await screen.findByRole('heading', { level: 2, name: /First Album/ });
    await act(async () => { late.resolve({ ok: true, job_id: 'job-9', status: 'running', reconciled: true }); });
    await settle();
    // No poller started and no strip entry came back.
    expect(mocked.getJob).not.toHaveBeenCalled();
    expect(screen.queryByText(/Import job is running/)).toBeNull();
    expect(screen.getByRole('heading', { level: 2, name: /First Album/ })).toBeTruthy();
  });
});

describe('F-R4: no failure shows raw server text', () => {
  it('queue load failure', async () => {
    mocked.getReviewQueue.mockRejectedValue(httpError(500));
    renderPage();
    await waitFor(() => expect(mocked.getReviewQueue).toHaveBeenCalled());
    await settle();
    expectNoRawText();
    expect(screen.getByText(/Loading the review queue failed with a server error \(HTTP 500\)/)).toBeTruthy();
  });

  it('Remove failure, and a known code with server text', async () => {
    mocked.deletePendingReview.mockRejectedValue(httpError(500));
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByTestId('review-dismiss-button'));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(Array.from(dialog.querySelectorAll('button')).filter((b) => !/cancel/i.test(b.textContent || '')).pop()!);
    await waitFor(() => expect(mocked.deletePendingReview).toHaveBeenCalled());
    await settle();
    expectNoRawText();
    expect(screen.getByText(/Removing the review item failed with a server error/)).toBeTruthy();
  });

  it('manual-ID validation failure', async () => {
    mocked.validateManualMusicBrainzId.mockRejectedValue(httpError(400));
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    expectNoRawText();
    expect(screen.getAllByText(/This is not a valid MusicBrainz UUID or URL\. Paste a release/).length).toBeGreaterThan(0);
  });

  it('Find Match busy with server text, and an unclassified failure', async () => {
    mocked.suggestFolder.mockRejectedValueOnce(httpError(503, RAW, { ok: false, code: 'suggest_busy', error: RAW }));
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalled());
    await settle();
    expectNoRawText();
    expect(screen.getByText(/already running for other items/)).toBeTruthy();
  });

  it('a failed job: its log stays behind Open job', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    seedJob(FIRST, { jobId: 'job-4', status: 'running' });
    mocked.getJob.mockResolvedValue({ job_id: 'job-4', status: 'failed', log: [RAW] } as never);
    mocked.reconcileImportJob.mockResolvedValue({ ok: true, job_id: 'job-4', status: 'failed', reconciled: true } as never);
    renderPage();
    await settle();
    await nextPoll();
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalled());
    await settle();
    expectNoRawText();
    expect(screen.getByText(/The job failed\. Open the job/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open job' })).toBeTruthy();
  }, 20000);

  it('a running job: its log line is not shown inline', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    seedJob(FIRST, { jobId: 'job-5', status: 'running' });
    mocked.getJob.mockResolvedValue({ job_id: 'job-5', status: 'running', log: [RAW] } as never);
    renderPage();
    await settle();
    await nextPoll();
    await waitFor(() => expect(mocked.getJob).toHaveBeenCalled());
    await settle();
    expectNoRawText();
    expect(screen.getByText(/Open the job to follow its log/)).toBeTruthy();
  }, 20000);

  it('revalidation failure', async () => {
    mocked.revalidateImportReview.mockRejectedValue(httpError(502));
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: /Revalidate & Import/ }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(Array.from(dialog.querySelectorAll('button')).filter((b) => !/cancel/i.test(b.textContent || '')).pop()!);
    await waitFor(() => expect(mocked.revalidateImportReview).toHaveBeenCalled());
    await settle();
    expectNoRawText();
    expect(screen.getByText(/Revalidation failed with a server error \(HTTP 502\)/)).toBeTruthy();
  });
});
