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
    reimportDisk: vi.fn(),
    albumAddMbids: vi.fn(),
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
  it('Complete Verified Import: ids and files equal the import body; preview.album_path is not shown as the destination', async () => {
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
    expect(text).not.toContain(DESTINATION);
    expect(text).toContain('the folder your Beets path template gives this album');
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

  it('Match album with a Release Group only: sends its URL and says the server picks the edition', async () => {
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
    expect(text).toMatch(/the server picks the first Official release from this Release Group/);
  });

  it('Confirm match & import: the file subset comes from the snapshot and equals the body; preview.album_path is not shown as the destination', async () => {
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
    expect(dialog.textContent).not.toContain(DESTINATION);
    expect(dialog.textContent).toContain('the folder your Beets path template gives this album');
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
    expect(dialog.textContent).toMatch(/may still be running or may already have completed/);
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
    // N-B: the returned item is marked until the user dismisses the warning.
    expect(screen.getByTestId('possibly-imported').textContent).toMatch(/Possibly already imported.*check the Library/i);
    expect(localStorage.getItem('importReview_possiblyImported')).toContain(FIRST.id);
    fireEvent.click(within(screen.getByTestId('possibly-imported')).getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByTestId('possibly-imported')).toBeNull();
    expect(localStorage.getItem('importReview_possiblyImported')).toBeNull();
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
    // N-C: one status check runs on its own right away; nothing is resubmitted.
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    expect(mocked.reconcileImportJob.mock.calls[0][0]).toBe('');
    expect(screen.getByText(/Outcome unknown:/)).toBeTruthy();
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

// Round 7 (QA of bf6ecd84): B1 typed IDs are validated before the dialog;
// B2 an unknown start of a non-folder job is never returned to review on a
// path lookup; N-A..N-F and the non-terminal job status.
const TYPED_RG = '3129a4a4-2c01-4376-ad01-8b10036a8663';
const PICKED_REL = '44444444-5555-4666-8777-888888888888';
const TYPED_REL = '65ae6618-5153-40bd-a1d7-cfcc2609caca';
const ITS_RG = '77777777-8888-4999-8aaa-bbbbbbbbbbbb';
const OTHER_RG = '99999999-1111-4111-8111-999999999999';

function bareAlbum(extra: Record<string, unknown> = {}): ReviewItem {
  return {
    id: 'library:8', type: 'library_no_mb', target_kind: 'album', album_id: 8, title: 'Slaughter', album: 'The Slaughter Tape',
    artist: '21 Savage', path: '/music/21 Savage/The Slaughter Tape', ...extra,
  } as unknown as ReviewItem;
}

function libraryQueue(items: ReviewItem[]) {
  mocked.getLibraryMissingMbIds.mockResolvedValue({
    ok: true, items, total: items.length, counts: { all: items.length, album: items.length, item: 0 },
  } as never);
}

/** Which entity the dialog labels this id as. */
function shownEntity(dialog: HTMLElement, id: string): string[] {
  return Array.from(dialog.querySelectorAll('[data-mbid-entity]'))
    .filter((row) => (row.textContent || '').includes(id))
    .map((row) => row.getAttribute('data-mbid-entity') || '');
}

async function typeAndMatch(value: string) {
  renderPage('missing_ids');
  await screen.findAllByText(/Slaughter/);
  await settle();
  fireEvent.change(screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/), { target: { value } });
  await settle();
  fireEvent.click(screen.getByRole('button', { name: 'Match album' }));
  await settle();
}

const NETWORK_DOWN = () => Object.assign(new Error(RAW), { httpStatus: 0, isNetworkError: true });

describe('B1: a typed, unvalidated ID is validated before its dialog opens (QA probe 891i)', () => {
  it('a typed Release Group: validated first; the Release Group and the release actually sent are labelled truthfully', async () => {
    libraryQueue([bareAlbum()]);
    mocked.validateManualMusicBrainzId.mockResolvedValue({
      ok: true, entity_type: 'release-group', release_group_id: TYPED_RG, representative_release_id: PICKED_REL,
      selected_match: match({ release_group_id: TYPED_RG, representative_release_id: PICKED_REL }),
    } as never);
    await typeAndMatch(TYPED_RG);
    expect(mocked.validateManualMusicBrainzId).toHaveBeenCalledTimes(1);
    expect(mocked.validateManualMusicBrainzId.mock.calls[0][0].musicbrainz_id).toBe(TYPED_RG);
    const dialog = await screen.findByRole('dialog');
    expect(shownEntity(dialog, TYPED_RG)).toEqual(['release-group']);
    expect(shownEntity(dialog, PICKED_REL)).toEqual(['release']);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    expect(mocked.matchAlbum.mock.calls[0][1]).toBe(PICKED_REL);
  });

  it('a typed bare Release: shown as a Release with the Release Group it belongs to, never as a Release Group', async () => {
    libraryQueue([bareAlbum()]);
    mocked.validateManualMusicBrainzId.mockResolvedValue({
      ok: true, entity_type: 'release', release_group_id: ITS_RG, representative_release_id: TYPED_REL,
      selected_match: match({ release_group_id: ITS_RG, representative_release_id: TYPED_REL }),
    } as never);
    await typeAndMatch(TYPED_REL);
    const dialog = await screen.findByRole('dialog');
    expect(shownEntity(dialog, TYPED_REL)).toEqual(['release']);
    expect(shownEntity(dialog, ITS_RG)).toEqual(['release-group']);
    expect(dialog.textContent).not.toMatch(new RegExp(`Release Group ID \\(canonical album identity\\):?\\s*${TYPED_REL}`));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    expect(mocked.matchAlbum.mock.calls[0][1]).toBe(TYPED_REL);
  });

  it('a typed ID that fails validation: the plain invalid-ID sentence, no dialog, nothing sent', async () => {
    libraryQueue([bareAlbum()]);
    mocked.validateManualMusicBrainzId.mockRejectedValue(httpError(400));
    await typeAndMatch('not-an-id-at-all');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getAllByText(/This is not a valid MusicBrainz UUID or URL\./).length).toBeGreaterThan(0);
    expect(mocked.matchAlbum).not.toHaveBeenCalled();
    expectNoRawText();
  });

  it('a Release Group is shown next to a sent Release only when it is that Release\'s own group', async () => {
    // The stored release has no paired group; a preflight group on the page is unrelated.
    libraryQueue([bareAlbum({ mb_albumid: REL, evidence: { preflight: { release_group: OTHER_RG } } })]);
    renderPage('missing_ids');
    fireEvent.click(await screen.findByRole('button', { name: 'Match album' }));
    const dialog = await screen.findByRole('dialog');
    expect(shownEntity(dialog, REL)).toEqual(['release']);
    expect(dialog.textContent).not.toContain(OTHER_RG);
    expect(mocked.validateManualMusicBrainzId).not.toHaveBeenCalled();
  });
});

describe('B2: an unknown start of a non-folder job stays protected', () => {
  const missing = { ok: true, job_id: '', status: 'import_job_missing', reconciled: true, note: 'Job missing — returned to review.' };

  async function expectProtected(heading: RegExp) {
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.getByText(/can't confirm this automatically/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Return to review anyway' })).toBeTruthy();
    expect(screen.queryByText(/returned to review/i)).toBeNull();
    // Retry status gets the same answer: still protected.
    fireEvent.click(screen.getByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(2));
    await settle();
    expect(screen.getByText(/can't confirm this automatically/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await settle();
    expect(screen.queryByRole('heading', { level: 2, name: heading })).toBeNull();
    expectNoRawText();
  }

  it('Match album', async () => {
    libraryQueue([libraryAlbum()]);
    mocked.matchAlbum.mockRejectedValue(NETWORK_DOWN());
    mocked.reconcileImportJob.mockResolvedValue(missing as never);
    renderPage('missing_ids');
    fireEvent.click(await screen.findByRole('button', { name: 'Match album' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    await expectProtected(/An Album/);
    expect(mocked.matchAlbum).toHaveBeenCalledTimes(1);
  });

  it('reimport (repair into an existing album)', async () => {
    const repair = { ...FIRST, existing_album_id: 3, mb_releasegroupid: RG } as unknown as ReviewItem;
    mocked.getReviewQueue.mockResolvedValue(queue([repair]));
    mocked.reimportDisk.mockRejectedValue(NETWORK_DOWN());
    mocked.reconcileImportJob.mockResolvedValue(missing as never);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Repair with ID' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.reimportDisk).toHaveBeenCalledTimes(1));
    await expectProtected(/First Album/);
    expect(mocked.reimportDisk).toHaveBeenCalledTimes(1);
  });

  it('attach Recording ID', async () => {
    mocked.getLibraryMissingMbIds.mockResolvedValue({ ok: true, items: [libraryTrack()], total: 1, counts: { all: 1, album: 0, item: 1 } } as never);
    mocked.attachRecording.mockRejectedValue(NETWORK_DOWN());
    mocked.reconcileImportJob.mockResolvedValue(missing as never);
    renderPage('missing_ids');
    fireEvent.click(await screen.findByRole('button', { name: 'Attach recording ID' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.attachRecording).toHaveBeenCalledTimes(1));
    await expectProtected(/A Track/);
    expect(mocked.attachRecording).toHaveBeenCalledTimes(1);
  });

  it('N-D: a 2xx start answer without a job id is an unknown outcome', async () => {
    mocked.importWithId.mockResolvedValue({ ok: true } as never);
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    const button = await screen.findByRole('button', { name: 'Complete Verified Import' });
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(button);
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.importWithId).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.getByText(/Outcome unknown:/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Complete Verified Import' })).toBeNull();
    expect(screen.queryByText(/did not return a job id/i)).toBeNull();
  });
});

describe('Poller: non-terminal endings and superseded holders', () => {
  it('a job that ends as recovery_required is an unknown outcome, not "failed"', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    seedJob(FIRST, { jobId: 'job-6', status: 'running', requestKind: 'import' });
    mocked.getJob.mockResolvedValue({ job_id: 'job-6', status: 'recovery_required', log: [RAW] } as never);
    renderPage();
    await settle();
    await nextPoll();
    await waitFor(() => expect(mocked.getJob).toHaveBeenCalled());
    await settle();
    expect(screen.queryByText(/The job failed/)).toBeNull();
    expect(screen.getByText(/Outcome still unknown/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Return to review anyway' })).toBeTruthy();
    expectNoRawText();
  }, 20000);

  it('N-F: a superseded poller never deletes the pending entry when its status check says success', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    seedJob(FIRST, { jobId: 'job-7', status: 'running', requestKind: 'import' });
    mocked.getJob.mockRejectedValue(NETWORK_DOWN());
    const late = deferred();
    mocked.reconcileImportJob.mockReturnValue(late.promise as never);
    mocked.deletePendingReview.mockResolvedValue({ ok: true } as never);
    renderPage();
    await settle();
    for (let i = 0; i < 3; i += 1) await nextPoll();
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    fireEvent.click(await screen.findByRole('button', { name: 'Return to review anyway' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Return to review' }));
    await screen.findByRole('heading', { level: 2, name: /First Album/ });
    await act(async () => { late.resolve({ ok: true, job_id: 'job-7', status: 'success', reconciled: true }); });
    await settle();
    expect(mocked.deletePendingReview).not.toHaveBeenCalled();
    expect(screen.queryByText(/complete\./)).toBeNull();
  }, 20000);
});

describe('N-E: the dialog lists every file the request sends', () => {
  it('twelve files: all twelve are listed in a scrollable list', async () => {
    const files = Array.from({ length: 12 }, (_, i) => `${FOLDER}/${String(i + 1).padStart(2, '0')}.flac`);
    const mapping = files.map((path, i) => ({ num: i + 1, status: 'matched', source_path: path, local_title: `t${i}`, mb_title: `T${i}`, mb_trackid: '' }));
    mocked.validateManualMusicBrainzId.mockResolvedValue({
      ok: true, release_group_id: RG, representative_release_id: REL, selected_match: match({ track_mapping: mapping }),
    } as never);
    mocked.previewImportTarget.mockResolvedValue({ ...safePreview, tracks_to_import_count: 12, tracks: files.map((source_path) => ({ source_path })) } as never);
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    const button = await screen.findByRole('button', { name: 'Complete Verified Import' });
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(button);
    const list = within(await screen.findByRole('dialog')).getByTestId('submission-files');
    expect(list.querySelectorAll('li')).toHaveLength(12);
    for (const file of files) expect(list.textContent).toContain(file);
    expect(list.getAttribute('tabindex')).toBe('0');
    expect(screen.queryByText(/and \d+ more/)).toBeNull();
  });
});

describe('N-A: the Add MBIDs dialog speaks plainly', () => {
  async function openAddMbids() {
    libraryQueue([bareAlbum()]);
    renderPage('missing_ids');
    fireEvent.click(await screen.findByRole('button', { name: 'Add MBIDs' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText(/Album Artist MBID/), { target: { value: ITS_RG } });
    fireEvent.change(within(dialog).getByLabelText(/Release Group MBID/), { target: { value: RG } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply MBIDs' }));
    return dialog;
  }

  it('a failed job: plain words and Open job, never its raw log line', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocked.albumAddMbids.mockResolvedValue({ ok: true, job_id: 'job-m1' } as never);
    mocked.getJob.mockResolvedValue({ job_id: 'job-m1', status: 'failed', log: [RAW] } as never);
    const dialog = await openAddMbids();
    await act(async () => { await vi.advanceTimersByTimeAsync(2100); });
    await waitFor(() => expect(within(dialog).getByText(/The job failed\. Open the job/)).toBeTruthy());
    expect(within(dialog).getByRole('link', { name: 'Open job' }).getAttribute('href')).toBe('/jobs?job=job-m1');
    expectNoRawText();
  }, 20000);

  it('a job still running after the wait: "still running, open the job", not an error', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocked.albumAddMbids.mockResolvedValue({ ok: true, job_id: 'job-m2' } as never);
    mocked.getJob.mockResolvedValue({ job_id: 'job-m2', status: 'running', log: [RAW] } as never);
    const dialog = await openAddMbids();
    await act(async () => { await vi.advanceTimersByTimeAsync(61000); });
    await waitFor(() => expect(within(dialog).getByText(/Still running\. Open the job/)).toBeTruthy());
    expect(within(dialog).queryByText(/Timed out/)).toBeNull();
    expect(within(dialog).getByRole('link', { name: 'Open job' })).toBeTruthy();
    expectNoRawText();
  }, 20000);

  it('the start request fails: plain words, no raw error text', async () => {
    mocked.albumAddMbids.mockRejectedValue(httpError(500));
    const dialog = await openAddMbids();
    await waitFor(() => expect(within(dialog).getByText(/Adding the MusicBrainz IDs failed with a server error \(HTTP 500\)/)).toBeTruthy());
    expectNoRawText();
  });
});

// Round 8 (QA of ae5595d6): C1 an answer about another job is not proof for a
// non-folder request; C3 Add MBIDs offers no second Apply while waiting;
// N-H suggestion releases are labelled Releases; N-I stale auto-validation
// answers are dropped; N-J Match album waits for validation.
describe('C1: a reconciliation answer about another job is not proof', () => {
  it('unknown-start reimport: an earlier Import job found by folder (success) leaves the item protected', async () => {
    const repair = { ...FIRST, existing_album_id: 3, mb_releasegroupid: RG } as unknown as ReviewItem;
    mocked.getReviewQueue.mockResolvedValue(queue([repair]));
    mocked.reimportDisk.mockRejectedValue(NETWORK_DOWN());
    mocked.reconcileImportJob.mockResolvedValue({
      ok: true, job_id: 'import-folder-old', status: 'success', step: 'job_store', reconciled: true, note: 'Import job success.',
    } as never);
    mocked.deletePendingReview.mockResolvedValue({ ok: true } as never);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Repair with ID' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.getByText(/can't confirm this automatically/)).toBeTruthy();
    expect(screen.queryByText(/complete\.|Completed/)).toBeNull();
    expect(mocked.deletePendingReview).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await settle();
    expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull();
  });

  it('a stored non-folder job: an answer for a different job id or a path-only answer is not proof', async () => {
    seedJob(libraryAlbum(), { jobId: 'job-match-1', status: 'status_unknown', requestKind: 'match_album' });
    // The Missing IDs page keeps its own job list.
    localStorage.setItem('libraryMissingIds_backgroundJobs', localStorage.getItem('importReview_backgroundJobs') || '{}');
    libraryQueue([libraryAlbum()]);
    mocked.reconcileImportJob
      .mockResolvedValueOnce({ ok: true, job_id: 'job-other', status: 'failed', step: 'job_store', reconciled: true } as never)
      .mockResolvedValueOnce({ ok: true, job_id: 'job-match-1', status: 'returned_to_review', reconciled: true } as never)
      .mockResolvedValueOnce({ ok: true, job_id: 'job-match-1', status: 'success', step: 'job_store', reconciled: true } as never);
    renderPage('missing_ids');
    fireEvent.click(await screen.findByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.getByText(/can't confirm this automatically/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(2));
    await settle();
    expect(screen.getByText(/can't confirm this automatically/)).toBeTruthy();
    // Its own job, found by id: that is proof.
    fireEvent.click(screen.getByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(3));
    await settle();
    expect(screen.queryByText(/can't confirm this automatically/)).toBeNull();
  });
});

describe('C3: Add MBIDs never offers a second Apply while the outcome is open', () => {
  async function fillAndApply() {
    libraryQueue([bareAlbum()]);
    renderPage('missing_ids');
    fireEvent.click(await screen.findByRole('button', { name: 'Add MBIDs' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText(/Album Artist MBID/), { target: { value: ITS_RG } });
    fireEvent.change(within(dialog).getByLabelText(/Release Group MBID/), { target: { value: RG } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply MBIDs' }));
    return dialog;
  }
  function applyEnabled(dialog: HTMLElement) {
    const apply = within(dialog).queryByRole('button', { name: 'Apply MBIDs' }) as HTMLButtonElement | null;
    return Boolean(apply && !apply.disabled);
  }

  it('after the wait times out: no enabled Apply, only Open job and Close', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocked.albumAddMbids.mockResolvedValue({ ok: true, job_id: 'job-m3' } as never);
    mocked.getJob.mockResolvedValue({ job_id: 'job-m3', status: 'running', log: [] } as never);
    const dialog = await fillAndApply();
    await act(async () => { await vi.advanceTimersByTimeAsync(61000); });
    await waitFor(() => expect(within(dialog).getByText(/Still running/)).toBeTruthy());
    expect(applyEnabled(dialog)).toBe(false);
    expect(within(dialog).getByRole('link', { name: 'Open job' })).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Close' })).toBeTruthy();
    expect(mocked.albumAddMbids).toHaveBeenCalledTimes(1);
  }, 20000);

  it('a start request with no answer: waiting, Open Jobs, no second Apply', async () => {
    mocked.albumAddMbids.mockRejectedValue(NETWORK_DOWN());
    const dialog = await fillAndApply();
    await waitFor(() => expect(within(dialog).getByText(/may have started/)).toBeTruthy());
    expect(applyEnabled(dialog)).toBe(false);
    expect(within(dialog).getByRole('link', { name: 'Open Jobs' }).getAttribute('href')).toBe('/jobs');
    expectNoRawText();
  });
});

describe('N-H, N-I, N-J: typed IDs and validation timing', () => {
  it('N-H: a typed Find Match release that is not the selected match is validated and labelled a Release', async () => {
    libraryQueue([bareAlbum()]);
    mocked.validateManualMusicBrainzId.mockResolvedValue({
      ok: true, entity_type: 'release', release_group_id: ITS_RG, representative_release_id: TYPED_REL,
      selected_match: match({ release_group_id: ITS_RG, representative_release_id: TYPED_REL }),
    } as never);
    // The selected match is a different candidate; the suggestion still names TYPED_REL.
    mocked.suggestAlbum.mockResolvedValue({
      ok: true, selected_match: match(),
      suggestion: { mb_valid: true, mb_albumid: TYPED_REL, mb_releasegroupid: ITS_RG, confidence: 'high', reason: 'x' },
    } as never);
    renderPage('missing_ids');
    await screen.findAllByText(/Slaughter/);
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestAlbum).toHaveBeenCalledTimes(1));
    await settle();
    fireEvent.change(screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/), { target: { value: TYPED_REL } });
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'Match album' }));
    const dialog = await screen.findByRole('dialog');
    expect(mocked.validateManualMusicBrainzId).toHaveBeenCalledTimes(1);
    expect(shownEntity(dialog, TYPED_REL)).toEqual(['release']);
    expect(shownEntity(dialog, ITS_RG)).toEqual(['release-group']);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    expect(mocked.matchAlbum.mock.calls[0][1]).toBe(TYPED_REL);
  });

  it('N-I: an answer for an ID the user has since edited opens nothing and changes nothing', async () => {
    libraryQueue([bareAlbum()]);
    const answer = deferred();
    mocked.validateManualMusicBrainzId.mockReturnValue(answer.promise as never);
    await typeAndMatch(TYPED_REL);
    expect(mocked.validateManualMusicBrainzId).toHaveBeenCalledTimes(1);
    fireEvent.change(screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/), { target: { value: TYPED_RG } });
    await settle();
    await act(async () => {
      answer.resolve({
        ok: true, entity_type: 'release', release_group_id: ITS_RG, representative_release_id: TYPED_REL,
        selected_match: match({ release_group_id: ITS_RG, representative_release_id: TYPED_REL }),
      });
    });
    await settle();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect((screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/) as HTMLInputElement).value).toBe(TYPED_RG);
    expect(mocked.matchAlbum).not.toHaveBeenCalled();
  });

  it('N-I: an answer that lands after the user moved to another item opens nothing', async () => {
    libraryQueue([bareAlbum(), { ...libraryAlbum(), id: 'library:9', album_id: 9, album: 'Other Album', title: 'Other Album' } as unknown as ReviewItem]);
    const answer = deferred();
    mocked.validateManualMusicBrainzId.mockReturnValue(answer.promise as never);
    await typeAndMatch(TYPED_REL);
    fireEvent.keyDown(window, { key: ']' });
    await waitFor(() => expect(screen.getByRole('heading', { level: 2, name: /Other Album/ })).toBeTruthy());
    await act(async () => {
      answer.resolve({
        ok: true, entity_type: 'release', release_group_id: ITS_RG, representative_release_id: TYPED_REL,
        selected_match: match({ release_group_id: ITS_RG, representative_release_id: TYPED_REL }),
      });
    });
    await settle();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(mocked.matchAlbum).not.toHaveBeenCalled();
  });

  it('N-J: Match album is disabled while the typed ID is being validated', async () => {
    libraryQueue([bareAlbum()]);
    const answer = deferred();
    mocked.validateManualMusicBrainzId.mockReturnValue(answer.promise as never);
    await typeAndMatch(TYPED_REL);
    expect((screen.getByRole('button', { name: 'Match album' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Match album' }));
    expect(mocked.validateManualMusicBrainzId).toHaveBeenCalledTimes(1);
  });
});

// Round 9 (QA of 884b09af): E1 Add MBIDs keeps a pending start per album;
// E2 explicit validation drops answers the user has typed past; E3 a stale
// answer never clears a newer request's state; legacy import records.
describe('E1: an Add MBIDs start stays visible across closing and reopening', () => {
  async function openDialog() {
    fireEvent.click(await screen.findByRole('button', { name: 'Add MBIDs' }));
    return screen.findByRole('dialog');
  }
  async function fillAndApply(dialog: HTMLElement) {
    fireEvent.change(within(dialog).getByLabelText(/Album Artist MBID/), { target: { value: ITS_RG } });
    fireEvent.change(within(dialog).getByLabelText(/Release Group MBID/), { target: { value: RG } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply MBIDs' }));
  }

  it('Escape while the start is in flight does not close it; a reopened dialog shows the start, not a fresh Apply', async () => {
    libraryQueue([bareAlbum()]);
    const start = deferred();
    mocked.albumAddMbids.mockReturnValue(start.promise as never);
    renderPage('missing_ids');
    const dialog = await openDialog();
    await fillAndApply(dialog);
    await waitFor(() => expect(mocked.albumAddMbids).toHaveBeenCalledTimes(1));
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await settle();
    expect(screen.queryByRole('dialog')).not.toBeNull();
    // The start request gets no answer: the outcome stays open.
    await act(async () => { start.resolve(Promise.reject(NETWORK_DOWN())); });
    await settle();
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    const reopened = await openDialog();
    expect(within(reopened).queryByRole('button', { name: 'Apply MBIDs' })).toBeNull();
    expect(within(reopened).getByText(/may have started/)).toBeTruthy();
    expect(within(reopened).getByRole('button', { name: 'Close' })).toBeTruthy();
    expect(mocked.albumAddMbids).toHaveBeenCalledTimes(1);
  });

  it('a definite failure is not kept: reopening offers Apply again', async () => {
    libraryQueue([bareAlbum()]);
    mocked.albumAddMbids.mockRejectedValue(httpError(500));
    renderPage('missing_ids');
    const dialog = await openDialog();
    await fillAndApply(dialog);
    await waitFor(() => expect(within(dialog).getByText(/failed with a server error/)).toBeTruthy());
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    const reopened = await openDialog();
    expect(within(reopened).getByRole('button', { name: 'Apply MBIDs' })).toBeTruthy();
    expect(within(reopened).queryByText(/failed with a server error/)).toBeNull();
  });
});

describe('E2, E3: validation answers belong to the request that asked', () => {
  const answerFor = (rg: string, rel: string) => ({
    ok: true, entity_type: 'release', release_group_id: rg, representative_release_id: rel,
    selected_match: match({ release_group_id: rg, representative_release_id: rel }),
  });

  it('E2: a late Validate ID answer does not overwrite text typed since', async () => {
    libraryQueue([bareAlbum()]);
    const late = deferred();
    mocked.validateManualMusicBrainzId.mockReturnValue(late.promise as never);
    renderPage('missing_ids');
    await screen.findAllByText(/Slaughter/);
    await settle();
    const field = () => screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/) as HTMLInputElement;
    fireEvent.change(field(), { target: { value: TYPED_REL } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate ID' }));
    await waitFor(() => expect(mocked.validateManualMusicBrainzId).toHaveBeenCalledTimes(1));
    fireEvent.change(field(), { target: { value: TYPED_RG } });
    await settle();
    await act(async () => { late.resolve(answerFor(ITS_RG, TYPED_REL)); });
    await settle();
    expect(field().value).toBe(TYPED_RG);
    expect(screen.queryByText(/Valid MusicBrainz|validated/i)).toBeNull();
  });

  it('E2: a late answer for "Use this release" does not overwrite text typed since', async () => {
    const withAlt = {
      ...FIRST,
      alt_candidates: {
        best_verified_release_group_id: ITS_RG,
        auto_import: { eligible: false, reasons: ['needs_human_confirmation'] },
        candidates: [{
          release_group_id: ITS_RG, representative_release_id: TYPED_REL, deterministic_rank: 1, ai_rank: null, score: 0.97,
          action_allowed: true, review_reasons: [], conflicts: [], coverage: { local_tracks_verified: 1, local_tracks_total: 1 },
          sources: ['musicbrainz'], edition_match: ['track_count'], is_best_verified: true, per_track: [],
          mb_release_url: `https://musicbrainz.org/release/${TYPED_REL}`, mb_release_group_url: `https://musicbrainz.org/release-group/${ITS_RG}`,
        }],
      },
    } as unknown as ReviewItem;
    mocked.getReviewQueue.mockResolvedValue(queue([withAlt]));
    const late = deferred();
    mocked.validateManualMusicBrainzId.mockReturnValue(late.promise as never);
    renderPage();
    await screen.findAllByText('First Album');
    await settle();
    fireEvent.click(screen.getAllByRole('button', { name: /Use this release/i })[0]);
    await waitFor(() => expect(mocked.validateManualMusicBrainzId).toHaveBeenCalledTimes(1));
    const field = screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/) as HTMLInputElement;
    fireEvent.change(field, { target: { value: TYPED_RG } });
    await settle();
    await act(async () => { late.resolve(answerFor(ITS_RG, TYPED_REL)); });
    await settle();
    expect(field.value).toBe(TYPED_RG);
  });

  it('E3: an older answer arriving after a newer request started neither applies nor clears the newer one', async () => {
    libraryQueue([bareAlbum()]);
    const first = deferred();
    const second = deferred();
    mocked.validateManualMusicBrainzId.mockReturnValueOnce(first.promise as never).mockReturnValueOnce(second.promise as never);
    renderPage('missing_ids');
    await screen.findAllByText(/Slaughter/);
    await settle();
    const field = () => screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/) as HTMLInputElement;
    fireEvent.change(field(), { target: { value: TYPED_REL } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate ID' }));
    fireEvent.change(field(), { target: { value: TYPED_RG } });
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'Validate ID' }));
    await waitFor(() => expect(mocked.validateManualMusicBrainzId).toHaveBeenCalledTimes(2));
    expect(screen.getAllByText(/Checking MusicBrainz ID/).length).toBeGreaterThan(0);
    await act(async () => { first.resolve(answerFor(ITS_RG, TYPED_REL)); });
    await settle();
    // The newer request still owns the state: still checking, nothing applied.
    expect(screen.getAllByText(/Checking MusicBrainz ID/).length).toBeGreaterThan(0);
    expect(field().value).toBe(TYPED_RG);
    await act(async () => { second.resolve(answerFor(TYPED_RG, PICKED_REL)); });
    await settle();
    expect(screen.queryByText(/Checking MusicBrainz ID/)).toBeNull();
  });
});

describe('Legacy background-job records', () => {
  it('a record with no kind for a pending folder is an import: its folder answer returns it to review', async () => {
    seedJob(FIRST, { jobId: '', status: 'status_unknown' });
    mocked.reconcileImportJob.mockResolvedValue({
      ok: true, job_id: '', status: 'returned_to_review', reconciled: true, pending_review_exists: true, note: 'Job missing — returned to review.',
    } as never);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    await screen.findByRole('heading', { level: 2, name: /First Album/ });
    expect(screen.queryByText(/can't confirm this automatically/)).toBeNull();
  });

  it('a record with no kind for a repair (existing album) stays protected on a folder answer', async () => {
    const repair = { ...FIRST, existing_album_id: 3 } as unknown as ReviewItem;
    mocked.getReviewQueue.mockResolvedValue(queue([repair]));
    seedJob(repair, { jobId: '', status: 'status_unknown' });
    mocked.reconcileImportJob.mockResolvedValue({ ok: true, job_id: '', status: 'returned_to_review', reconciled: true } as never);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.getByText(/can't confirm this automatically/)).toBeTruthy();
    expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull();
  });
});

describe('W1: reopening a waiting Add MBIDs start checks how it ended', () => {
  async function openDialog() {
    fireEvent.click(await screen.findByRole('button', { name: 'Add MBIDs' }));
    return screen.findByRole('dialog');
  }
  async function waitAndClose(jobStatus: string) {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    libraryQueue([bareAlbum()]);
    mocked.albumAddMbids.mockResolvedValue({ ok: true, job_id: 'job-w' } as never);
    mocked.getJob.mockResolvedValue({ job_id: 'job-w', status: 'running', log: [] } as never);
    renderPage('missing_ids');
    const dialog = await openDialog();
    fireEvent.change(within(dialog).getByLabelText(/Album Artist MBID/), { target: { value: ITS_RG } });
    fireEvent.change(within(dialog).getByLabelText(/Release Group MBID/), { target: { value: RG } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply MBIDs' }));
    await act(async () => { await vi.advanceTimersByTimeAsync(61000); });
    await waitFor(() => expect(within(dialog).getByText(/Still running/)).toBeTruthy());
    mocked.getJob.mockClear();
    mocked.getJob.mockResolvedValue({ job_id: 'job-w', status: jobStatus, log: [] } as never);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    return openDialog();
  }

  it('a job that failed after the wait: reopening asks once and offers Apply again', async () => {
    const reopened = await waitAndClose('failed');
    await waitFor(() => expect(within(reopened).getByRole('button', { name: 'Apply MBIDs' })).toBeTruthy());
    expect(mocked.getJob).toHaveBeenCalledTimes(1);
    expect(mocked.getJob).toHaveBeenCalledWith('job-w');
    expect(mocked.albumAddMbids).toHaveBeenCalledTimes(1);
  }, 30000);

  it('a job that succeeded after the wait: reopening finishes it', async () => {
    const reopened = await waitAndClose('success');
    expect(within(reopened).getByRole('button', { name: 'Close' })).toBeTruthy();
    // Success closes the dialog and takes the album off the list, as a watched success does.
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(mocked.getJob).toHaveBeenCalledTimes(1);
    expect(mocked.albumAddMbids).toHaveBeenCalledTimes(1);
  }, 30000);

  it('a job still running: reopening keeps it locked, with no restart offered', async () => {
    const reopened = await waitAndClose('running');
    await waitFor(() => expect(mocked.getJob).toHaveBeenCalledTimes(1));
    await settle();
    expect(within(reopened).queryByRole('button', { name: 'Apply MBIDs' })).toBeNull();
    expect(within(reopened).queryByRole('button', { name: /start again/ })).toBeNull();
    expect(within(reopened).getByText(/Still running/)).toBeTruthy();
  }, 30000);

  it('a start with no answer offers an explicit "I checked Jobs — start again" that brings Apply back', async () => {
    libraryQueue([bareAlbum()]);
    mocked.albumAddMbids.mockRejectedValue(NETWORK_DOWN());
    renderPage('missing_ids');
    const dialog = await openDialog();
    fireEvent.change(within(dialog).getByLabelText(/Album Artist MBID/), { target: { value: ITS_RG } });
    fireEvent.change(within(dialog).getByLabelText(/Release Group MBID/), { target: { value: RG } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply MBIDs' }));
    await waitFor(() => expect(within(dialog).getByText(/may have started/)).toBeTruthy());
    expect(within(dialog).queryByRole('button', { name: 'Apply MBIDs' })).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: 'I checked Jobs — start again' }));
    expect(within(dialog).getByRole('button', { name: 'Apply MBIDs' })).toBeTruthy();
    expect(within(dialog).queryByText(/may have started/)).toBeNull();
    expect(mocked.getJob).not.toHaveBeenCalled();
  });
});

describe('J1: a legacy record for a recovery folder is never a plain import', () => {
  it('a recovery carrier with no existing_album_id stays protected on an answer about another job', async () => {
    const recovery = {
      ...FIRST,
      evidence: { ...(FIRST as { evidence?: object }).evidence, recovery_carrier: { recovery: true, mb_releasegroupid: RG } },
    } as unknown as ReviewItem;
    mocked.getReviewQueue.mockResolvedValue(queue([recovery]));
    seedJob(recovery, { jobId: 'job-legacy-r', status: 'status_unknown' });
    mocked.reconcileImportJob.mockResolvedValue({ ok: true, job_id: 'import-old', status: 'success', step: 'job_store', reconciled: true } as never);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry status' }));
    await waitFor(() => expect(mocked.reconcileImportJob).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.getByText(/can't confirm this automatically/)).toBeTruthy();
  });
});

describe('Reopen checks belong to the start that asked (QA_INSTALL r2)', () => {
  async function openDialog() {
    fireEvent.click(await screen.findByRole('button', { name: 'Add MBIDs' }));
    return screen.findByRole('dialog');
  }
  function fill(dialog: HTMLElement) {
    fireEvent.change(within(dialog).getByLabelText(/Album Artist MBID/), { target: { value: ITS_RG } });
    fireEvent.change(within(dialog).getByLabelText(/Release Group MBID/), { target: { value: RG } });
  }
  async function closeDialog() {
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  }

  it('a stale check that answers late never touches a newer start', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    libraryQueue([bareAlbum()]);
    mocked.albumAddMbids.mockResolvedValueOnce({ ok: true, job_id: 'job-old' } as never);
    mocked.getJob.mockResolvedValue({ job_id: 'job-old', status: 'running', log: [] } as never);
    renderPage('missing_ids');
    const first = await openDialog();
    fill(first);
    fireEvent.click(within(first).getByRole('button', { name: 'Apply MBIDs' }));
    await act(async () => { await vi.advanceTimersByTimeAsync(61000); });
    await waitFor(() => expect(within(first).getByText(/Still running/)).toBeTruthy());
    await closeDialog();
    // Reopen: its check stays pending. Close and reopen: that check says failed.
    const stale = deferred();
    mocked.getJob.mockReturnValueOnce(stale.promise as never);
    await openDialog();
    await closeDialog();
    mocked.getJob.mockResolvedValueOnce({ job_id: 'job-old', status: 'failed', log: [] } as never);
    const third = await openDialog();
    await waitFor(() => expect(within(third).getByRole('button', { name: 'Apply MBIDs' })).toBeTruthy());
    // A new start, still running.
    mocked.albumAddMbids.mockResolvedValueOnce({ ok: true, job_id: 'job-new' } as never);
    mocked.getJob.mockResolvedValue({ job_id: 'job-new', status: 'running', log: [] } as never);
    fill(third);
    fireEvent.click(within(third).getByRole('button', { name: 'Apply MBIDs' }));
    await waitFor(() => expect(mocked.albumAddMbids).toHaveBeenCalledTimes(2));
    // The first check answers now.
    await act(async () => { stale.resolve({ job_id: 'job-old', status: 'success', log: [] }); });
    await settle();
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).queryByRole('button', { name: 'Apply MBIDs' }) === null
      || (within(dialog).getByRole('button', { name: 'Apply MBIDs' }) as HTMLButtonElement).disabled).toBe(true);
    expect(within(dialog).queryByText(/MBIDs applied and album moved/)).toBeNull();
    // The album was not dismissed: its row and the dialog for the new start remain.
    expect(within(dialog).getByText(/The Slaughter Tape|Slaughter/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Add MBIDs' })).toBeTruthy();
  }, 40000);

  it('a check that says running clears an earlier start-again offer', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    libraryQueue([bareAlbum()]);
    mocked.albumAddMbids.mockResolvedValue({ ok: true, job_id: 'job-u' } as never);
    mocked.getJob.mockResolvedValue({ job_id: 'job-u', status: 'mystery', log: [] } as never);
    renderPage('missing_ids');
    const dialog = await openDialog();
    fill(dialog);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply MBIDs' }));
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    await waitFor(() => expect(within(dialog).getByRole('button', { name: /start again/ })).toBeTruthy());
    await closeDialog();
    mocked.getJob.mockResolvedValue({ job_id: 'job-u', status: 'running', log: [] } as never);
    const reopened = await openDialog();
    await waitFor(() => expect(within(reopened).getByText(/Still running/)).toBeTruthy());
    expect(within(reopened).queryByRole('button', { name: /start again/ })).toBeNull();
  }, 30000);

  it('a 2xx start with no job_id: may have started, Open Jobs, explicit start again, never getJob("")', async () => {
    libraryQueue([bareAlbum()]);
    mocked.albumAddMbids.mockResolvedValue({ ok: true } as never);
    renderPage('missing_ids');
    const dialog = await openDialog();
    fill(dialog);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Apply MBIDs' }));
    await waitFor(() => expect(within(dialog).getByText(/may have started/)).toBeTruthy());
    expect(within(dialog).getByRole('link', { name: 'Open Jobs' }).getAttribute('href')).toBe('/jobs');
    expect(within(dialog).queryByRole('button', { name: 'Apply MBIDs' })).toBeNull();
    await settle();
    expect(mocked.getJob).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'I checked Jobs — start again' }));
    expect(within(dialog).getByRole('button', { name: 'Apply MBIDs' })).toBeTruthy();
    expect(mocked.albumAddMbids).toHaveBeenCalledTimes(1);
  });
});
