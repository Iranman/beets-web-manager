// Regression: clicking "Delete Folder" did "nothing at all" — no confirm
// dialog, no error, no spinner — whenever the best-effort folder-stats scan was
// slow or stalled (the owner's review folders live on a network mount). The
// handler awaited getFolderStats BEFORE opening the confirm dialog, so a
// hanging scan left the button dead. The dialog must open immediately; stats
// are supplementary detail that fold in later. This test mocks getFolderStats
// to NEVER resolve, so it FAILS on the pre-fix code (dialog never appears) and
// PASSES after (dialog opens at once).
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ReviewItem } from '../src/api/types';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getReviewQueue: vi.fn(),
    previewImportTarget: vi.fn(),
    getFolderStats: vi.fn(),
    deleteReviewFolder: vi.fn(),
  };
});

vi.mock('../src/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/lib/api')>();
  return { ...actual, apiGet: vi.fn(() => new Promise(() => undefined)) };
});

import * as client from '../src/api/client';
import { ImportReviewPage } from '../src/features/importReview/ImportReviewPage';

const FOLDER = '/downloads/Artist/Album';
const mocked = vi.mocked(client);

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(JSON.stringify({ ok: true, items: [] }), { status: 200 }))));
  mocked.getReviewQueue.mockResolvedValue({
    ok: true,
    items: [{ id: 'a', type: 'pending_ai', path: FOLDER, album: 'Album', artist: 'Artist' } as unknown as ReviewItem],
    counts: { all: 1, pending_ai: 1 },
  } as never);
  mocked.previewImportTarget.mockResolvedValue({ ok: true, safe: true, tracks: [] } as never);
  // The decisive condition: the folder-stats scan never settles (slow/stalled mount).
  mocked.getFolderStats.mockImplementation(() => new Promise(() => undefined) as never);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe('Import Review: Delete Folder is not blocked by a slow folder-stats scan', () => {
  it('opens the confirm dialog immediately even when getFolderStats never resolves', async () => {
    render(<MemoryRouter><ImportReviewPage active /></MemoryRouter>);
    const btn = await screen.findByRole('button', { name: 'Delete Folder' });
    await waitFor(() => expect((btn as HTMLButtonElement).disabled).toBe(false));

    fireEvent.click(btn);

    // Pre-fix: this dialog never appears because setConfirmIntent is gated behind
    // the hanging await, so findByRole times out and the test fails.
    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toMatch(/Delete Source Folder/);
    // The scan was started (best-effort) but did not gate the dialog.
    expect(mocked.getFolderStats).toHaveBeenCalledWith(FOLDER);
    // The delete itself still requires explicit confirmation.
    expect(mocked.deleteReviewFolder).not.toHaveBeenCalled();
  });
});
