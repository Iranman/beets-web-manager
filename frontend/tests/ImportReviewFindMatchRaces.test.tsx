// QA of PR #891 (WB-01 PD-01).
// F1: a Find Match result must never change the status of a mutation (Remove,
//     Delete Folder, Apply/Match album) the user started while it was running,
//     and must not apply its match to an item with a mutation in flight.
// F3: counts say when they are being refreshed or may be out of date.
// F4: "AI pick" only when AI actually produced the selection.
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
    deletePendingReview: vi.fn(),
    deleteReviewFolder: vi.fn(),
    getFolderStats: vi.fn(),
    decideImportReviewRemote: vi.fn(),
    matchAlbum: vi.fn(),
    getJob: vi.fn(),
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
const OTHER_RG = '99999999-1111-4111-8111-999999999999';
const OTHER_REL = '88888888-1111-4111-8111-888888888888';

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

function libraryAlbum(): ReviewItem {
  return {
    id: 'library:7',
    type: 'library_no_mb',
    target_kind: 'album',
    album_id: 7,
    title: 'An Album',
    album: 'An Album',
    artist: 'Artist',
    path: '/music/Artist/An Album',
    mb_releasegroupid: RG,
    mb_albumid: REL,
    identity_validated: true,
  } as unknown as ReviewItem;
}

/** A Find Match answer that, if applied, would replace the selected match. */
const MATCH_ANSWER = {
  ok: true,
  suggestion: { mb_valid: true, mb_albumid: OTHER_REL, mb_releasegroupid: OTHER_RG, confidence: 'high' },
};

/** The late answer is on the page when its release or Release Group is (text or link). */
const lateMatchShown = () => [OTHER_RG, OTHER_REL].some((id) => document.body.innerHTML.includes(id));

function deferred() {
  let resolve: (value: unknown) => void = () => undefined;
  const promise = new Promise((r) => { resolve = r; });
  return { promise, resolve };
}

function renderPage(mode?: 'missing_ids') {
  return render(<MemoryRouter><ImportReviewPage active mode={mode} /></MemoryRouter>);
}

async function settle() {
  await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
}

const dismissButton = () => screen.getByTestId('review-dismiss-button') as HTMLButtonElement;

async function confirmRemove() {
  fireEvent.click(dismissButton());
  const dialog = await screen.findByRole('dialog');
  const confirm = Array.from(dialog.querySelectorAll('button')).filter((b) => !/cancel/i.test(b.textContent || '')).pop()!;
  fireEvent.click(confirm);
  await waitFor(() => expect(mocked.deletePendingReview).toHaveBeenCalledTimes(1));
}

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(JSON.stringify({ ok: true, items: [] }), { status: 200 }))));
  mocked.getReviewQueue.mockResolvedValue({
    ok: true,
    items: [pendingItem('First Album'), pendingItem('Second Album')],
    total: 2,
    counts: { all: 2, pending_ai: 2 },
  } as never);
  mocked.previewImportTarget.mockReturnValue(new Promise(() => undefined) as never);
  mocked.getFolderStats.mockResolvedValue({ ok: true, exists: true, audio_count: 2, total_count: 3 } as never);
  mocked.decideImportReviewRemote.mockResolvedValue({ ok: true, decisions: [{ can_apply: true }] } as never);
  mocked.getJob.mockReturnValue(new Promise(() => undefined) as never);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('F1: a Find Match result never overrides a mutation started meanwhile', () => {
  it('a running Remove stays disabled with its status when Find Match settles (QA probe)', async () => {
    const suggest = deferred();
    mocked.suggestFolder.mockReturnValue(suggest.promise as never);
    mocked.deletePendingReview.mockReturnValue(new Promise(() => undefined) as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    await confirmRemove();
    await waitFor(() => expect(dismissButton().disabled).toBe(true));
    expect(screen.getByText(/Removing review item/)).toBeTruthy();

    await act(async () => { suggest.resolve(MATCH_ANSWER); });
    await settle();
    expect(dismissButton().disabled).toBe(true);
    expect(screen.getByText(/Removing review item/)).toBeTruthy();
    // The late match is not applied to an item that is being removed.
    expect(lateMatchShown()).toBe(false);
  });

  it('a Remove that settles first is not undone by a later Find Match result', async () => {
    const suggest = deferred();
    mocked.suggestFolder.mockReturnValue(suggest.promise as never);
    const remove = deferred();
    mocked.deletePendingReview.mockReturnValue(remove.promise as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    await confirmRemove();
    // The reload after a successful remove no longer lists the first item.
    mocked.getReviewQueue.mockResolvedValue({
      ok: true, items: [pendingItem('Second Album')], total: 1, counts: { all: 1, pending_ai: 1 },
    } as never);
    await act(async () => { remove.resolve({ ok: true }); });
    await waitFor(() => expect(screen.getByRole('heading', { level: 2, name: /Second Album/ })).toBeTruthy());

    await act(async () => { suggest.resolve(MATCH_ANSWER); });
    await settle();
    expect(screen.getByRole('heading', { level: 2, name: /Second Album/ })).toBeTruthy();
    expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull();
    expect(lateMatchShown()).toBe(false);
    expect((screen.getByRole('button', { name: 'Find Match' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('a running Delete Folder stays disabled with its status when Find Match settles', async () => {
    const suggest = deferred();
    mocked.suggestFolder.mockReturnValue(suggest.promise as never);
    mocked.deleteReviewFolder.mockReturnValue(new Promise(() => undefined) as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    const deleteButton = () => screen.getByRole('button', { name: 'Delete Folder' }) as HTMLButtonElement;
    fireEvent.click(deleteButton());
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete Folder' }));
    await waitFor(() => expect(mocked.deleteReviewFolder).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(deleteButton().disabled).toBe(true));
    expect(screen.getByText(/Deleting source folder/)).toBeTruthy();

    await act(async () => { suggest.resolve(MATCH_ANSWER); });
    await settle();
    expect(deleteButton().disabled).toBe(true);
    expect(screen.getByText(/Deleting source folder/)).toBeTruthy();
    expect(lateMatchShown()).toBe(false);
  });

  it('a running Match album (apply) stays disabled and keeps its match when Find Match settles', async () => {
    mocked.getLibraryMissingMbIds.mockResolvedValue({
      ok: true, items: [libraryAlbum()], total: 1, counts: { all: 1, album: 1, item: 0 },
    } as never);
    const suggest = deferred();
    mocked.suggestAlbum.mockReturnValue(suggest.promise as never);
    mocked.matchAlbum.mockReturnValue(new Promise(() => undefined) as never);
    renderPage('missing_ids');
    const matchButton = await screen.findByRole('button', { name: 'Match album' }) as HTMLButtonElement;
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestAlbum).toHaveBeenCalledTimes(1));
    fireEvent.click(matchButton);
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    await waitFor(() => expect((screen.getByRole('button', { name: 'Match album' }) as HTMLButtonElement).disabled).toBe(true));

    await act(async () => { suggest.resolve(MATCH_ANSWER); });
    await settle();
    expect((screen.getByRole('button', { name: 'Match album' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/Starting backend job/)).toBeTruthy();
    // The in-flight import's identity is not replaced by the late match.
    expect(document.body.textContent).not.toContain(OTHER_RG);
    expect(mocked.matchAlbum).toHaveBeenCalledTimes(1);
  });
});

describe('F3: counts while reloading', () => {
  it('shows "Updating…" with the old counts while a reload runs', async () => {
    renderPage();
    await screen.findAllByText('First Album');
    mocked.getReviewQueue.mockReturnValue(new Promise(() => undefined) as never);
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await settle();
    expect(screen.getByText('Updating…')).toBeTruthy();
    expect(screen.getByText('2 total')).toBeTruthy();
  });

  it('says the counts may be out of date after a failed reload', async () => {
    renderPage();
    await screen.findAllByText('First Album');
    mocked.getReviewQueue.mockRejectedValue(new Error('Could not reach Beets Web Manager.'));
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await screen.findByText('Counts may be out of date');
    expect(screen.queryByText('Updating…')).toBeNull();
  });
});

describe('F4: "AI pick" only when AI made the selection', () => {
  const candidates = [{ mb_albumid: REL, mb_releasegroupid: RG, album: 'Cand One', artist: 'Artist', score: 0.9 }];

  it('a stored candidate that matches the entered ID is "Selected", not "AI pick"', async () => {
    mocked.getReviewQueue.mockResolvedValue({
      ok: true,
      items: [pendingItem('First Album', { mb_releasegroupid: RG, evidence: { top_candidates: candidates } })],
      total: 1,
      counts: { all: 1, pending_ai: 1 },
    } as never);
    renderPage();
    await screen.findAllByText(/Cand One/);
    expect(screen.queryByText('AI pick')).toBeNull();
    expect(screen.getByText('Selected')).toBeTruthy();
  });

  it('a Find Match result is "AI pick" only when AI ranking was used', async () => {
    const answer = (aiAvailable: boolean) => ({
      ok: true,
      ai_available: aiAvailable,
      mb_candidates: candidates,
      suggestion: { mb_valid: true, mb_albumid: REL, mb_releasegroupid: RG, confidence: 'high', ai_available: aiAvailable },
    });
    mocked.suggestFolder.mockResolvedValueOnce(answer(false) as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await screen.findAllByText(/Cand One/);
    await settle();
    expect(screen.queryByText('AI pick')).toBeNull();

    mocked.suggestFolder.mockResolvedValueOnce(answer(true) as never);
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await screen.findByText('AI pick');
  });
});


// QA probes (round 2): a failed mutation releases the late result to its own
// item, a moved cursor never misroutes it, and a withheld result says so.
describe('Find Match results after a mutation or cursor move', () => {
  it('mutation fails first: late result applies to the original item; nothing stranded', async () => {
    const suggest = deferred();
    mocked.suggestFolder.mockReturnValue(suggest.promise as never);
    const remove = deferred();
    mocked.deletePendingReview.mockReturnValue(remove.promise as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    await confirmRemove();
    // The remove fails.
    await act(async () => { remove.resolve(Promise.reject(new Error('Remove failed: server said no'))); });
    // Shown in plain words, not the raw error text.
    await screen.findByText(/Removing the review item failed/);
    expect(dismissButton().disabled).toBe(false);
    await act(async () => { suggest.resolve(MATCH_ANSWER); });
    await settle();
    expect(lateMatchShown()).toBe(true);
    expect(screen.getByText(/Removing the review item failed/)).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Find Match' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('cursor moved away: result lands on the clicked item, not the visible one', async () => {
    const suggest = deferred();
    mocked.suggestFolder.mockReturnValue(suggest.promise as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    fireEvent.keyDown(window, { key: ']' });
    await waitFor(() => expect(screen.getByRole('heading', { level: 2, name: /Second Album/ })).toBeTruthy());
    expect((screen.getByRole('button', { name: 'Find Match' }) as HTMLButtonElement).disabled).toBe(false);
    await act(async () => { suggest.resolve(MATCH_ANSWER); });
    await settle();
    expect(lateMatchShown()).toBe(false);
    fireEvent.keyDown(window, { key: '[' });
    await waitFor(() => expect(screen.getByRole('heading', { level: 2, name: /First Album/ })).toBeTruthy());
    expect(lateMatchShown()).toBe(true);
    expect((screen.getByRole('button', { name: 'Find Match' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('withheld result: Find Match re-enabled and the retry message shown', async () => {
    const suggest = deferred();
    mocked.suggestFolder.mockReturnValue(suggest.promise as never);
    mocked.deletePendingReview.mockReturnValue(new Promise(() => undefined) as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    await confirmRemove();
    await act(async () => { suggest.resolve(MATCH_ANSWER); });
    await settle();
    expect(screen.getByText(/its result was not applied/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Finding match/ })).toBeNull();
  });
});
