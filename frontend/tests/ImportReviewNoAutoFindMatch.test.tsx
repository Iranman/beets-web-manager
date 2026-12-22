// WB-01 PD-01 / Q1-D08 / PD-07: viewing the Review Queue must not start Find
// Match (POST /api/folders/ai-suggest costs MusicBrainz/AcoustID/AI calls).
// Find Match runs only on an explicit click, leaves the other controls usable,
// reports provider failures once in plain words, and counts never show a false 0
// before the first list response arrives.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
  };
});

vi.mock('../src/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/lib/api')>();
  return { ...actual, apiGet: vi.fn(() => new Promise(() => undefined)) };
});

import * as client from '../src/api/client';
import { ImportReviewPage } from '../src/features/importReview/ImportReviewPage';

const mocked = vi.mocked(client);
let fetchMock: ReturnType<typeof vi.fn>;

function pendingItem(album: string): ReviewItem {
  return {
    id: `pending:/downloads/Artist/${album}`,
    type: 'pending_ai',
    status: 'Pending AI',
    path: `/downloads/Artist/${album}`,
    album,
    artist: 'Artist',
  } as unknown as ReviewItem;
}

function libraryAlbum(): ReviewItem {
  return {
    id: 'library:7',
    type: 'library_no_mb',
    target_kind: 'album',
    album_id: 7,
    album: 'Library Album',
    artist: 'Artist',
    path: '/music/Artist/Library Album',
  } as unknown as ReviewItem;
}

function renderPage(mode?: 'missing_ids') {
  return render(
    <MemoryRouter>
      <ImportReviewPage active mode={mode} />
    </MemoryRouter>,
  );
}

async function settle() {
  await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
}

function postCalls() {
  return fetchMock.mock.calls.filter(([, init]) => String((init as RequestInit | undefined)?.method || 'GET').toUpperCase() !== 'GET');
}

function suggestCalls() {
  return mocked.suggestFolder.mock.calls.length + mocked.suggestAlbum.mock.calls.length + mocked.suggestItem.mock.calls.length;
}

beforeEach(() => {
  fetchMock = vi.fn(() => Promise.resolve(new Response(JSON.stringify({ ok: true, items: [] }), { status: 200 })));
  vi.stubGlobal('fetch', fetchMock);
  mocked.getReviewQueue.mockResolvedValue({
    ok: true,
    items: [pendingItem('First Album'), pendingItem('Second Album')],
    total: 2,
    counts: { all: 2, pending_ai: 2 },
  } as never);
  mocked.getLibraryMissingMbIds.mockResolvedValue({
    ok: true, items: [libraryAlbum()], total: 1, counts: { all: 1, album: 1, item: 0 },
  } as never);
  mocked.previewImportTarget.mockReturnValue(new Promise(() => undefined) as never);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('Review Queue never auto-runs Find Match', () => {
  it('opening the queue and stepping through items sends no Find Match and no POST', async () => {
    renderPage();
    await screen.findAllByText('First Album');
    await settle();
    fireEvent.keyDown(window, { key: ']' });
    await waitFor(() => expect(screen.getByRole('heading', { level: 2, name: /Second Album/ })).toBeTruthy());
    await settle();
    expect(suggestCalls()).toBe(0);
    expect(postCalls()).toEqual([]);
  });

  it('opening a Missing IDs album sends no Find Match', async () => {
    renderPage('missing_ids');
    await screen.findAllByText('Library Album');
    await settle();
    expect(suggestCalls()).toBe(0);
    expect(postCalls()).toEqual([]);
  });

  it('clicking Find Match sends exactly one request and keeps the other controls usable', async () => {
    let answer: (value: unknown) => void = () => undefined;
    mocked.suggestFolder.mockImplementation(() => new Promise((resolve) => { answer = resolve; }));
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    expect(mocked.suggestFolder).toHaveBeenCalledWith('/downloads/Artist/First Album');

    const inFlight = screen.getByRole('button', { name: /Finding match/ }) as HTMLButtonElement;
    expect(inFlight.disabled).toBe(true);
    expect((screen.getByTestId('review-dismiss-button') as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('button', { name: 'Submit Metadata' }) as HTMLButtonElement).disabled).toBe(false);

    fireEvent.click(inFlight);
    await settle();
    expect(mocked.suggestFolder).toHaveBeenCalledTimes(1);

    await act(async () => { answer({ ok: true, suggestion: { mb_valid: false } }); });
    await waitFor(() => expect((screen.getByRole('button', { name: 'Find Match' }) as HTMLButtonElement).disabled).toBe(false));
    expect(suggestCalls()).toBe(1);
  });
});

describe('Find Match provider errors', () => {
  it('shows a MusicBrainz outage once, in plain words, never as a raw WARN line', async () => {
    mocked.suggestFolder.mockResolvedValue({
      ok: true,
      musicbrainz_unavailable: true,
      suggestion: {
        mb_valid: false,
        reason: 'MusicBrainz lookup failed: WARN: MusicBrainz lookup failed: HTTP 503 Service Unavailable',
      },
    } as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await waitFor(() => expect(mocked.suggestFolder).toHaveBeenCalledTimes(1));
    await screen.findAllByText(/MusicBrainz was unavailable/);
    await settle();
    expect(screen.queryByText(/WARN:/)).toBeNull();
    expect(document.body.textContent).not.toMatch(/WARN:/);
    expect(screen.getAllByText(/MusicBrainz was unavailable/)).toHaveLength(1);
    expect(screen.getByText(/run Find Match again/i)).toBeTruthy();
  });

  it('does not label a candidate "AI" when the AI provider failed (HTTP 402)', async () => {
    const reason = 'the AI provider returned HTTP 402';
    mocked.suggestFolder.mockResolvedValue({
      ok: true,
      ai_available: false,
      ai_unavailable_reason: reason,
      suggestion: {
        mb_valid: true,
        mb_albumid: '22222222-2222-4222-8222-222222222222',
        confidence: 'high',
        ai_available: false,
        ai_unavailable_reason: reason,
        reason: `Matched using MusicBrainz and AcoustID (AI unavailable: ${reason}).`,
      },
    } as never);
    renderPage();
    await screen.findAllByText('First Album');
    fireEvent.click(screen.getByRole('button', { name: 'Find Match' }));
    await screen.findByText(/AI ranking was not used/);
    await settle();
    // The provider reason appears once, in fixed words (the AI availability evidence row).
    expect(screen.getAllByText(/out of credit or over its quota/)).toHaveLength(1);
    expect(screen.queryByText(/HTTP 402/)).toBeNull();
    expect(screen.queryByText(/^AI high$/)).toBeNull();
    expect(screen.queryByText(/Pending AI|Needs AI|pending AI/)).toBeNull();
  });
});

describe('Counts while the list loads (PD-07)', () => {
  it('Review Queue shows a loading state, never 0, before the first response', async () => {
    mocked.getReviewQueue.mockReturnValue(new Promise(() => undefined) as never);
    renderPage();
    await settle();
    expect(screen.getByText(/Loading counts/)).toBeTruthy();
    expect(screen.queryByText(/^0 total$/)).toBeNull();
    expect(document.body.textContent).not.toMatch(/\b0 (total|need a match|skipped)\b/);
    expect(document.body.textContent).not.toMatch(/\(0\)/);
  });

  it('Missing IDs shows a loading state, never 0, before the first response', async () => {
    mocked.getLibraryMissingMbIds.mockReturnValue(new Promise(() => undefined) as never);
    renderPage('missing_ids');
    await settle();
    expect(screen.getByText(/Loading counts/)).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/\b0 albums?\b|\b0 tracks?\b/);
    // "Preview fix (0)" is a selection count, not a list count; check the kind filter.
    expect(screen.getByRole('group', { name: 'Missing ID kind' }).textContent).not.toMatch(/\(0\)/);
  });

  it('shows the real counts once the first response arrives', async () => {
    renderPage();
    await screen.findAllByText('First Album');
    expect(screen.getByText('2 total')).toBeTruthy();
    expect(screen.queryByText(/Loading counts/)).toBeNull();
  });
});
