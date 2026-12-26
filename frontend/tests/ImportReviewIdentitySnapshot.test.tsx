// QA of PR #891, round 3 (WB-01 PD-01).
// G1: a confirmation submits exactly the identity its dialog showed. A Find
//     Match result that lands while the dialog is open is not applied and
//     cannot change what Confirm submits (apply, Complete Verified Import,
//     confirmed import, confirmed attach).
// G2: a running mutation keeps its status when its item leaves the loaded page.
// G3: manual-ID validation never overwrites a running mutation's status.
// G4: silent reloads show "Updating…", and "Counts may be out of date" stays
//     until a reload succeeds.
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
    deleteReviewFolder: vi.fn(),
    getFolderStats: vi.fn(),
    decideImportReviewRemote: vi.fn(),
    matchAlbum: vi.fn(),
    importWithId: vi.fn(),
    attachRecording: vi.fn(),
    confirmAttachRecording: vi.fn(),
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
const REC = '12121212-3434-4545-8656-787878787878';
const OTHER_REC = '23232323-4545-4656-8767-898989898989';
const FOLDER = '/downloads/Artist/First Album';
const TRACK = `${FOLDER}/01.flac`;
const OTHER_TRACK = `${FOLDER}/99 Other.flac`;

function pendingItem(album: string): ReviewItem {
  return {
    id: `pending:/downloads/Artist/${album}`,
    type: 'pending_ai',
    path: `/downloads/Artist/${album}`,
    album,
    artist: 'Artist',
  } as unknown as ReviewItem;
}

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

function match(rg: string, rel: string, track: string, extra: Record<string, unknown> = {}) {
  return {
    release_group_id: rg, representative_release_id: rel, artist: 'Artist', album: 'First Album', year: '2000',
    track_mapping: [{ num: 1, status: 'matched', source_path: track, local_title: 't1', mb_title: 'T1', mb_trackid: '' }],
    preflight_status: 'passed', preflight_reason: '', is_release_group_usable: true, is_partial_import: false,
    identity_validated: true, source: 'manual', confidence_level: 'high', confidence_score: 0.97,
    ...extra,
  };
}

const VERIFIED = { is_importable: true, auto_fix_eligible: true, preflight_ok: true };
const MANUAL_CONFIRM = { is_importable: false, manual_import_allowed: true };

/** A late Find Match answer that, if applied, would swap the identity. */
const LATE_ALBUM_ANSWER = {
  ok: true,
  selected_match: match(OTHER_RG, OTHER_REL, OTHER_TRACK, VERIFIED),
  suggestion: { mb_valid: true, mb_albumid: OTHER_REL, mb_releasegroupid: OTHER_RG, confidence: 'high', reason: 'Late match.' },
};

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

const safePreview = {
  ok: true, safe: true, status: 'safe', blocked_reasons: [], warnings: [],
  tracks_to_import_count: 1, real_conflict_count: 0, tracks: [{ source_path: TRACK }],
};

async function validateId(value: string) {
  fireEvent.change(screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/), { target: { value } });
  fireEvent.click(screen.getByRole('button', { name: 'Validate ID' }));
  await settle();
}

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(JSON.stringify({ ok: true, items: [] }), { status: 200 }))));
  mocked.getReviewQueue.mockResolvedValue({
    ok: true, items: [pendingItem('First Album'), pendingItem('Second Album')], total: 2, counts: { all: 2, pending_ai: 2 },
  } as never);
  mocked.previewImportTarget.mockResolvedValue(safePreview as never);
  mocked.getFolderStats.mockResolvedValue({ ok: true, exists: true, audio_count: 2, total_count: 3 } as never);
  mocked.decideImportReviewRemote.mockResolvedValue({ ok: true, decisions: [{ can_apply: true }] } as never);
  mocked.getJob.mockReturnValue(new Promise(() => undefined) as never);
  mocked.matchAlbum.mockReturnValue(new Promise(() => undefined) as never);
  mocked.importWithId.mockReturnValue(new Promise(() => undefined) as never);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('G1: a confirmation submits the identity its dialog showed', () => {
  it('Missing IDs Match album: a late Find Match result does not change the submitted identity (QA probe 3)', async () => {
    mocked.getLibraryMissingMbIds.mockResolvedValue({
      ok: true, items: [libraryAlbum()], total: 1, counts: { all: 1, album: 1, item: 0 },
    } as never);
    const suggest = deferred();
    mocked.suggestAlbum.mockReturnValue(suggest.promise as never);
    renderPage('missing_ids');
    const matchButton = await screen.findByRole('button', { name: 'Match album' });
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestAlbum).toHaveBeenCalledTimes(1));
    fireEvent.click(matchButton);
    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain(RG);
    await act(async () => { suggest.resolve(LATE_ALBUM_ANSWER); });
    await settle();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.decideImportReviewRemote).toHaveBeenCalledTimes(1));
    const entry = JSON.stringify(mocked.decideImportReviewRemote.mock.calls[0][0]);
    expect(entry).not.toContain(OTHER_RG);
    expect(entry).not.toContain(OTHER_REL);
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    expect(JSON.stringify(mocked.matchAlbum.mock.calls[0])).not.toMatch(new RegExp(`${OTHER_RG}|${OTHER_REL}`));
    expect(screen.getByText(/result was not applied/)).toBeTruthy();
  });

  it('pending folder Complete Verified Import submits the validated identity, not a late Find Match', async () => {
    mocked.validateManualMusicBrainzId.mockResolvedValue({
      ok: true, message: 'Release group validated.', release_group_id: RG, representative_release_id: REL,
      selected_match: match(RG, REL, TRACK, VERIFIED),
    } as never);
    const suggest = deferred();
    mocked.suggestFolder.mockReturnValue(suggest.promise as never);
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    const importButton = await screen.findByRole('button', { name: 'Complete Verified Import' });
    await waitFor(() => expect((importButton as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    fireEvent.click(importButton);
    const dialog = await screen.findByRole('dialog');
    await act(async () => { suggest.resolve(LATE_ALBUM_ANSWER); });
    await settle();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.importWithId).toHaveBeenCalledTimes(1));
    expect(JSON.stringify(mocked.decideImportReviewRemote.mock.calls[0][0])).not.toMatch(new RegExp(`${OTHER_RG}|${OTHER_REL}|99 Other`));
    const body = mocked.importWithId.mock.calls[0][0];
    expect(body.mb_releasegroupid).toBe(RG);
    expect(body.mb_albumid).toBe(REL);
    expect(body.selected_source_files).toEqual([TRACK]);
  });

  it('Confirm match & import submits the validated identity and files, not a late Find Match', async () => {
    const original = match(RG, REL, TRACK, MANUAL_CONFIRM);
    mocked.validateManualMusicBrainzId.mockResolvedValue({
      ok: true, message: 'Release group validated.', release_group_id: RG, representative_release_id: REL,
      selected_match: original,
    } as never);
    const suggest = deferred();
    mocked.suggestFolder.mockReturnValue(suggest.promise as never);
    renderPage();
    await screen.findAllByText('First Album');
    await validateId(RG);
    const confirmButton = await screen.findByTestId('review-confirm-import-button');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    fireEvent.click(confirmButton);
    const dialog = await screen.findByRole('dialog');
    await act(async () => {
      suggest.resolve({ ...LATE_ALBUM_ANSWER, selected_match: match(RG, REL, OTHER_TRACK, MANUAL_CONFIRM) });
    });
    await settle();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm match & import' }));
    await waitFor(() => expect(mocked.importWithId).toHaveBeenCalledTimes(1));
    expect(mocked.importWithId).toHaveBeenCalledWith({
      path: FOLDER,
      mb_albumid: REL,
      mb_releasegroupid: RG,
      selected_source_files: [TRACK],
      track_mapping: original.track_mapping,
      queue_review: true,
    });
  });

  it('confirmed Recording ID attach submits the reviewed recording; a late Find Match is not applied', async () => {
    mocked.getLibraryMissingMbIds.mockResolvedValue({
      ok: true, items: [libraryTrack()], total: 1, counts: { all: 1, album: 0, item: 1 },
    } as never);
    const suggest = deferred();
    mocked.suggestItem.mockReturnValue(suggest.promise as never);
    mocked.attachRecording.mockRejectedValue(Object.assign(new Error('Review required.'), {
      body: { ok: false, code: 'review_confirmation_required', candidate: { mb_trackid: REC, decision_version: 'v1' } },
      httpStatus: 409,
    }));
    mocked.confirmAttachRecording.mockReturnValue(new Promise(() => undefined) as never);
    renderPage('missing_ids');
    const attachButton = await screen.findByRole('button', { name: 'Attach recording ID' });
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestItem).toHaveBeenCalledTimes(1));
    fireEvent.click(attachButton);
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.attachRecording).toHaveBeenCalledTimes(1));
    const dialog = await screen.findByRole('dialog', { name: /Confirm Recording ID/ });
    await act(async () => {
      suggest.resolve({ ok: true, suggestions: { mb_trackid: OTHER_REC, reason: 'Late recording.' } });
    });
    await settle();
    fireEvent.change(within(dialog).getByLabelText(/Confirmation reason/), { target: { value: 'Checked by ear.' } });
    const confirm = Array.from(dialog.querySelectorAll('button')).filter((b) => !/cancel/i.test(b.textContent || '')).pop()!;
    fireEvent.click(confirm);
    await waitFor(() => expect(mocked.confirmAttachRecording).toHaveBeenCalledTimes(1));
    expect(mocked.confirmAttachRecording.mock.calls[0][1]).toBe(REC);
    const values = Array.from(document.querySelectorAll('input')).map((el) => (el as HTMLInputElement).value);
    expect(values).not.toContain(OTHER_REC);
    expect(screen.queryByText('Late recording.')).toBeNull();
  });
});

describe('G2: a running mutation survives its item leaving the loaded page', () => {
  it('Remove keeps its status, and a late Find Match is not applied, after a reload drops and restores the item', async () => {
    const suggest = deferred();
    mocked.suggestFolder.mockReturnValue(suggest.promise as never);
    mocked.deletePendingReview.mockReturnValue(new Promise(() => undefined) as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByTestId('review-dismiss-button'));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(Array.from(dialog.querySelectorAll('button')).filter((b) => !/cancel/i.test(b.textContent || '')).pop()!);
    await waitFor(() => expect(mocked.deletePendingReview).toHaveBeenCalledTimes(1));

    // A reload (filter, page change, refresh) that no longer lists the item.
    mocked.getReviewQueue.mockResolvedValue({
      ok: true, items: [pendingItem('Second Album')], total: 1, counts: { all: 1, pending_ai: 1 },
    } as never);
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(screen.queryByRole('heading', { level: 2, name: /First Album/ })).toBeNull());
    await act(async () => { suggest.resolve(LATE_ALBUM_ANSWER); });
    await settle();

    // The item comes back while its Remove is still in flight.
    mocked.getReviewQueue.mockResolvedValue({
      ok: true, items: [pendingItem('First Album'), pendingItem('Second Album')], total: 2, counts: { all: 2, pending_ai: 2 },
    } as never);
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await screen.findByText('2 total');
    // Only the active item's card renders; step back to the first item. The
    // button's onClick is the committed render's handler, so it cannot act on
    // the list as it was before the reload. The window '[' shortcut is
    // re-attached by an effect after the commit, so a key press the moment
    // "2 total" appears could still reach the 1-item list's handler and do
    // nothing (that was this test's flake under full-suite load).
    const prev = screen.getByRole('button', { name: 'Previous item' });
    await waitFor(() => expect((prev as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(prev);
    await waitFor(() => expect(screen.getByRole('heading', { level: 2, name: /First Album/ })).toBeTruthy());
    await settle();
    expect((screen.getByTestId('review-dismiss-button') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/Removing review item/)).toBeTruthy();
    expect(screen.queryByText('Late match.')).toBeNull();
  });

  it('[ pressed the moment a reload shows a new list moves within that list, not the previous one', async () => {
    mocked.getReviewQueue.mockResolvedValue({
      ok: true, items: [pendingItem('Second Album')], total: 1, counts: { all: 1, pending_ai: 1 },
    } as never);
    renderPage();
    await screen.findByText('1 total');
    await settle();
    mocked.getReviewQueue.mockResolvedValue({
      ok: true, items: [pendingItem('First Album'), pendingItem('Second Album')], total: 2, counts: { all: 2, pending_ai: 2 },
    } as never);
    // A MutationObserver callback runs right after the commit that shows the
    // new list, before React's passive effects: the moment a fast key press lands.
    let pressed = false;
    const observer = new MutationObserver(() => {
      if (pressed || !screen.queryByText('2 total')) return;
      pressed = true;
      window.dispatchEvent(new KeyboardEvent('keydown', { key: '[' }));
    });
    observer.observe(document.body, { subtree: true, childList: true, characterData: true });
    try {
      fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
      await waitFor(() => expect(pressed).toBe(true));
    } finally {
      observer.disconnect();
    }
    await settle();
    expect(screen.getByRole('heading', { level: 2, name: /First Album/ })).toBeTruthy();
  });
});

describe('G3: manual-ID validation never overwrites a running mutation', () => {
  it('a validation that lands during Remove leaves Remove disabled with its status', async () => {
    const validation = deferred();
    mocked.validateManualMusicBrainzId.mockReturnValue(validation.promise as never);
    mocked.deletePendingReview.mockReturnValue(new Promise(() => undefined) as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.change(screen.getByLabelText(/MusicBrainz Release or Release Group ID\/URL/), { target: { value: RG } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate ID' }));
    await waitFor(() => expect(mocked.validateManualMusicBrainzId).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByTestId('review-dismiss-button'));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(Array.from(dialog.querySelectorAll('button')).filter((b) => !/cancel/i.test(b.textContent || '')).pop()!);
    await waitFor(() => expect(mocked.deletePendingReview).toHaveBeenCalledTimes(1));
    await act(async () => {
      validation.resolve({
        ok: true, message: 'Release group validated.', release_group_id: RG, representative_release_id: REL,
        selected_match: match(RG, REL, TRACK, VERIFIED),
      });
    });
    await settle();
    expect((screen.getByTestId('review-dismiss-button') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/Removing review item/)).toBeTruthy();
  });
});

describe('G4: reload indicators', () => {
  it('a silent reload (after Delete Folder) shows "Updating…"', async () => {
    mocked.deleteReviewFolder.mockResolvedValue({ ok: true, files_removed: 1, deleted: [TRACK], quarantined: [] } as never);
    renderPage();
    await screen.findAllByText('First Album');
    mocked.getReviewQueue.mockReturnValue(new Promise(() => undefined) as never);
    fireEvent.click(screen.getByRole('button', { name: 'Delete Folder' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete Folder' }));
    await waitFor(() => expect(mocked.deleteReviewFolder).toHaveBeenCalledTimes(1));
    await screen.findByText('Updating…');
  });

  it('"Counts may be out of date" stays until a reload succeeds', async () => {
    renderPage();
    await screen.findAllByText('First Album');
    mocked.getReviewQueue.mockRejectedValue(new Error('Could not reach Beets Web Manager.'));
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await screen.findByText('Counts may be out of date');
    const reload = deferred();
    mocked.getReviewQueue.mockReturnValue(reload.promise as never);
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await settle();
    expect(screen.getByText('Updating…')).toBeTruthy();
    expect(screen.getByText('Counts may be out of date')).toBeTruthy();
    await act(async () => {
      reload.resolve({ ok: true, items: [pendingItem('First Album')], total: 1, counts: { all: 1, pending_ai: 1 } });
    });
    await waitFor(() => expect(screen.queryByText('Counts may be out of date')).toBeNull());
    expect(screen.getByText('1 total')).toBeTruthy();
  });
});


function missingIds() {
  mocked.getLibraryMissingMbIds.mockResolvedValue({
    ok: true, items: [libraryAlbum()], total: 1, counts: { all: 1, album: 1, item: 0 },
  } as never);
}
async function openMatch() {
  fireEvent.click(screen.getByRole('button', { name: 'Match album' }));
  return screen.findByRole('dialog');
}
async function cancel(dialog: HTMLElement) {
  fireEvent.click(within(dialog).getByRole('button', { name: /cancel/i }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  await settle();
}
const findBtn = () => screen.getByRole('button', { name: /Find Match|Finding match/ }) as HTMLButtonElement;

// QA probes (round 4): cancelling, reopening and a second dialog each submit
// exactly what that dialog showed, and cancelling unblocks Find Match.
describe('Confirm dialogs: cancel, reopen and sequence', () => {
  it('cancel clears the guard: a Find Match result after cancel is applied and Find Match is usable', async () => {
    missingIds();
    const suggest = deferred();
    mocked.suggestAlbum.mockReturnValue(suggest.promise as never);
    renderPage('missing_ids');
    await screen.findByRole('button', { name: 'Match album' });
    await settle();
    fireEvent.click(findBtn());
    await waitFor(() => expect(mocked.suggestAlbum).toHaveBeenCalledTimes(1));
    await cancel(await openMatch());
    await act(async () => { suggest.resolve(LATE_ALBUM_ANSWER); });
    await settle();
    expect(screen.queryByText(/result was not applied/)).toBeNull();
    expect(findBtn().disabled).toBe(false);
    expect(findBtn().textContent).toBe('Find Match');
  });

  it('withheld during dialog, cancel, reopen and confirm: second dialog and submit agree', async () => {
    missingIds();
    const suggest = deferred();
    mocked.suggestAlbum.mockReturnValue(suggest.promise as never);
    renderPage('missing_ids');
    await screen.findByRole('button', { name: 'Match album' });
    await settle();
    fireEvent.click(findBtn());
    await waitFor(() => expect(mocked.suggestAlbum).toHaveBeenCalledTimes(1));
    const d1 = await openMatch();
    await act(async () => { suggest.resolve(LATE_ALBUM_ANSWER); });
    await settle();
    await cancel(d1);
    expect(findBtn().disabled).toBe(false);
    const d2 = await openMatch();
    const shown = d2.textContent || '';
    fireEvent.click(within(d2).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.matchAlbum).toHaveBeenCalledTimes(1));
    const sent = JSON.stringify(mocked.decideImportReviewRemote.mock.calls[0][0]) + JSON.stringify(mocked.matchAlbum.mock.calls[0]);
    expect(shown.includes(OTHER_RG)).toBe(/99999999-1111/.test(sent));
    expect(/88888888/.test(sent)).toBe(shown.includes(OTHER_RG));
  });

  it('cancel, result applied, reopen and confirm: second dialog and submit agree on the new identity', async () => {
    missingIds();
    const suggest = deferred();
    mocked.suggestAlbum.mockReturnValue(suggest.promise as never);
    renderPage('missing_ids');
    await screen.findByRole('button', { name: 'Match album' });
    await settle();
    fireEvent.click(findBtn());
    await waitFor(() => expect(mocked.suggestAlbum).toHaveBeenCalledTimes(1));
    await cancel(await openMatch());
    await act(async () => { suggest.resolve(LATE_ALBUM_ANSWER); });
    await settle();
    const d2 = await openMatch();
    const shown = d2.textContent || '';
    fireEvent.click(within(d2).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(mocked.decideImportReviewRemote).toHaveBeenCalledTimes(1));
    await settle();
    // Whatever the dialog showed must be what is submitted.
    const dec = JSON.stringify(mocked.decideImportReviewRemote.mock.calls[0][0]);
    const ma = JSON.stringify(mocked.matchAlbum.mock.calls[0] ?? null);
    if (shown.includes(OTHER_RG)) { expect(dec).toContain(OTHER_RG); } else { expect(dec).not.toContain(OTHER_RG); expect(ma).not.toMatch(/88888888/); }
  });
});

// H1: the carousel first installs a "not run" match, then refines it when its
// tracklist fetch returns. A refinement that lands while a confirmation for the
// item is open is held, and applied once the dialog is cancelled.
describe('H1: a held carousel refinement is applied after the dialog is cancelled', () => {
  it('applies the refined match (with its track mapping) after cancel', async () => {
    const { apiGet } = await import('../src/lib/api');
    const tracks = deferred();
    vi.mocked(apiGet).mockImplementation(((url: string) => (
      url.startsWith('/api/candidates/') ? tracks.promise : new Promise(() => undefined)
    )) as never);
    mocked.getReviewQueue.mockResolvedValue({
      ok: true,
      items: [{
        ...pendingItem('First Album'),
        evidence: { top_candidates: [{ mb_albumid: REL, mb_releasegroupid: RG, album: 'Cand One', artist: 'Artist', score: 0.9, tracks: 1 }] },
      }],
      total: 1,
      counts: { all: 1, pending_ai: 1 },
    } as never);
    renderPage();
    await screen.findAllByText(/Cand One/);
    await waitFor(() => expect(vi.mocked(apiGet)).toHaveBeenCalledWith(expect.stringContaining('/api/candidates/'), expect.anything()));

    // Open a confirmation for this item, then let the tracklist arrive.
    fireEvent.click(screen.getByTestId('review-dismiss-button'));
    const dialog = await screen.findByRole('dialog');
    mocked.previewImportTarget.mockClear();
    await act(async () => {
      tracks.resolve({
        ok: true, mb_track_count: 1, local_track_count: 1, matched_count: 1, extra_count: 0,
        preflight: { ok: true },
        comparison: [{ num: 1, status: 'matched', source_path: TRACK, local_title: 't1', mb_title: 'T1' }],
      });
    });
    await settle();
    // Held while the dialog is open: no preview for the refined mapping yet.
    expect(mocked.previewImportTarget).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: /cancel/i }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(mocked.previewImportTarget).toHaveBeenCalled());
    const payload = mocked.previewImportTarget.mock.calls.at(-1)![0];
    expect(payload.release_group_id).toBe(RG);
    expect(JSON.stringify(payload.track_mapping)).toContain(TRACK);
  });
});
