import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LibraryChanges from '../src/views/LibraryChanges';
import { getTransaction, getTransactionRollbackPreview, getTransactions, rollbackTransaction } from '../src/api/client';
import type { TransactionDetail, TransactionRollbackPreviewResponse } from '../src/api/types';

vi.mock('../src/api/client', async (importActual) => ({
  apiErrorBody: (await importActual<typeof import('../src/api/client')>()).apiErrorBody,
  approveTransaction: vi.fn(),
  applyTransaction: vi.fn(),
  cancelTransaction: vi.fn(),
  getTransaction: vi.fn(),
  getTransactionRollbackPreview: vi.fn(),
  getTransactionSettings: vi.fn(() => new Promise(() => {})),
  getTransactions: vi.fn(),
  rollbackTransaction: vi.fn(),
  saveTransactionSettings: vi.fn(),
  transactionExportUrl: vi.fn(() => '#'),
}));

const tx: TransactionDetail = {
  id: 'tx-1', created_at: 0, updated_at: 0, operation_type: 'Import', status: 'Completed', dry_run: false,
  summary: 'Import album', confidence: {}, counts: {}, metadata: {}, changes: [], changes_total: 0,
  rollback: { available: true, allowed: true, allowed_code: 'allowed', allowed_reason: '' },
};

const importPreview = (over: Partial<NonNullable<TransactionRollbackPreviewResponse['preview']>> = {}): TransactionRollbackPreviewResponse => ({
  ok: true, transaction_id: 'tx-1',
  rollback: { available: true, allowed: true, allowed_code: 'allowed', allowed_reason: '' },
  preview: {
    ok: true, supported: true, album_id: 7, album_present: true,
    album: { albumartist: 'Artist A', album: 'Album B' }, items: 2, membership_matches: true, move_files: true,
    files: ['/music/A/B/01.flac', '/music/A/B/02.flac'], art: '/music/A/B/cover.jpg',
    quarantine_root: '/data/quarantine', folders_removed_if_empty: ['/music/A/B'], tags_remain: false, ...over,
  },
});

async function openDialog() {
  render(<LibraryChanges />);
  fireEvent.click(await screen.findByRole('button', { name: 'Rollback' }));
  return screen.findByRole('dialog', { name: /Roll back this transaction/ });
}

describe('Rollback preview dialog (Q1b-D11)', () => {
  beforeEach(() => {
    vi.mocked(getTransactions).mockResolvedValue({ ok: true, transactions: [tx], total: 1 });
    vi.mocked(getTransaction).mockResolvedValue({ ok: true, transaction: tx });
    vi.mocked(rollbackTransaction).mockReset();
  });
  afterEach(() => { vi.restoreAllMocks(); cleanup(); });

  it('asks through a labelled dialog with the preview, never window.confirm, and rolls back on Confirm', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm');
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(importPreview());
    vi.mocked(rollbackTransaction).mockResolvedValue({
      ok: true, status: 'Rolled Back', quarantine_dir: '/data/quarantine/q-1', pruned_dirs: ['/music/A/B', '/music/A'], returned_to_review: true,
    } as never);
    const dialog = await openDialog();
    expect(confirmSpy).not.toHaveBeenCalled();
    expect(getTransactionRollbackPreview).toHaveBeenCalledWith('tx-1');
    const d = within(dialog);
    expect(await d.findByText(/Artist A — Album B/)).toBeTruthy();
    expect(d.getByText(/2 items/)).toBeTruthy();
    expect(d.getByText('/music/A/B/01.flac')).toBeTruthy();
    expect(d.getByText('/music/A/B/cover.jpg')).toBeTruthy();
    expect(d.getByText('/data/quarantine')).toBeTruthy();
    expect(d.getByText('/music/A/B')).toBeTruthy();
    expect(d.queryByText(/tags written into your files stay/i)).toBeNull();
    const confirm = d.getByRole('button', { name: 'Confirm rollback' }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    await waitFor(() => expect(rollbackTransaction).toHaveBeenCalledWith('tx-1'));
    expect(await screen.findByText(/\/data\/quarantine\/q-1/)).toBeTruthy();
    expect(screen.getByText(/\/music\/A\/B, \/music\/A/)).toBeTruthy();
    expect(screen.getByText(/back in the Review queue/)).toBeTruthy();
  });

  it.each([
    ['rollback.allowed is false', { ...importPreview(), rollback: { available: true, allowed: false, allowed_reason: 'Already rolled back.' } }, 'Already rolled back.'],
    ['membership_matches is false (older backend, no refusal_code)', importPreview({ membership_matches: false }), /album changed since the import/],
    ['the preview names a refusal', importPreview({ refusal_code: 'ALBUM_NOT_FOUND', refusal_message: 'The imported album is no longer in the library. The rollback refuses and changes nothing.' }), /no longer in the library/],
  ])('disables Confirm when %s', async (_label, preview, reason) => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(preview as TransactionRollbackPreviewResponse);
    const d = within(await openDialog());
    expect(await d.findByText(reason)).toBeTruthy();
    expect((d.getByRole('button', { name: 'Confirm rollback' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(d.getByRole('button', { name: 'Cancel' }));
    expect(rollbackTransaction).not.toHaveBeenCalled();
  });

  it('warns when tags remain, and shows only the verdict for families without a preview', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(importPreview({ tags_remain: true, move_files: false, files: [], art: '', quarantine_root: '', folders_removed_if_empty: [] }));
    let d = within(await openDialog());
    expect(await d.findByText(/tags written into your files stay/i)).toBeTruthy();
    cleanup();
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue({ ok: true, transaction_id: 'tx-1', rollback: { available: true, allowed: true, allowed_reason: '' }, preview: null });
    d = within(await openDialog());
    expect(await d.findByText(/server allows this rollback/)).toBeTruthy();
    expect(d.queryByText(/Quarantine folder/)).toBeNull();
    expect((d.getByRole('button', { name: 'Confirm rollback' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('follows the server refusal over the membership flag, and says when the plan is not exact', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(importPreview({ membership_matches: false, refusal_code: '', refusal_message: '', plan_exact: false, art: '', folders_removed_if_empty: [] }));
    const d = within(await openDialog());
    expect(await d.findByText(/could not confirm the exact plan/)).toBeTruthy();
    expect((d.getByRole('button', { name: 'Confirm rollback' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('keeps Confirm disabled and says what to do when the preview cannot load', async () => {
    vi.mocked(getTransactionRollbackPreview).mockRejectedValue(new Error('Beets did not answer the rollback preview.'));
    const d = within(await openDialog());
    expect(await d.findByText(/Beets did not answer the rollback preview/)).toBeTruthy();
    expect((d.getByRole('button', { name: 'Confirm rollback' }) as HTMLButtonElement).disabled).toBe(true);
    expect(d.getByRole('button', { name: 'Retry preview' })).toBeTruthy();
  });
});

const confirmBtn = (d: ReturnType<typeof within>) => d.getByRole('button', { name: 'Confirm rollback' }) as HTMLButtonElement;

describe('QA probes: rollback preview gating', () => {
  beforeEach(() => {
    vi.mocked(getTransactions).mockResolvedValue({ ok: true, transactions: [tx], total: 1 });
    vi.mocked(getTransaction).mockResolvedValue({ ok: true, transaction: tx });
    vi.mocked(rollbackTransaction).mockReset();
    vi.mocked(getTransactionRollbackPreview).mockReset();
  });
  afterEach(() => { vi.restoreAllMocks(); cleanup(); });

  it('Confirm is disabled while loading', async () => {
    vi.mocked(getTransactionRollbackPreview).mockReturnValue(new Promise(() => {}));
    const d = within(await openDialog());
    expect(d.getByText(/Loading what the rollback would do/)).toBeTruthy();
    expect(confirmBtn(d).disabled).toBe(true);
  });

  it('refusal_message from the server blocks Confirm and is shown', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(importPreview({
      membership_matches: true, refusal_code: 'ITEM_PATH_CHANGED', refusal_message: 'An imported file was moved since the import. The rollback refuses and changes nothing.' }));
    const d = within(await openDialog());
    expect(await d.findByText(/imported file was moved/)).toBeTruthy();
    expect(confirmBtn(d).disabled).toBe(true);
  });

  it('empty refusal_code wins over membership_matches=false (server allows)', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(importPreview({ membership_matches: false, refusal_code: '', refusal_message: '', plan_exact: true }));
    const d = within(await openDialog());
    await d.findByText(/Artist A — Album B/);
    expect(confirmBtn(d).disabled).toBe(false);
  });

  it('plan_exact=false shows the note and still allows', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(importPreview({ refusal_code: '', refusal_message: '', plan_exact: false }));
    const d = within(await openDialog());
    expect(await d.findByText(/could not confirm the exact plan/)).toBeTruthy();
    expect(confirmBtn(d).disabled).toBe(false);
  });

  it('Retry replaces the error with the fresh preview', async () => {
    vi.mocked(getTransactionRollbackPreview).mockRejectedValueOnce(new Error('boom')).mockResolvedValueOnce(importPreview({ refusal_code: '', refusal_message: '', plan_exact: true }));
    const d = within(await openDialog());
    fireEvent.click(await d.findByRole('button', { name: 'Retry preview' }));
    await d.findByText(/Artist A — Album B/);
    expect(d.queryByText(/boom/)).toBeNull();
    expect(confirmBtn(d).disabled).toBe(false);
  });

  it('closing mid-load then the response landing does nothing; reopen refetches', async () => {
    let resolve1: (v: TransactionRollbackPreviewResponse) => void = () => {};
    vi.mocked(getTransactionRollbackPreview).mockReturnValueOnce(new Promise((res) => { resolve1 = res; }))
      .mockResolvedValueOnce(importPreview({ refusal_code: 'ALBUM_NOT_FOUND', refusal_message: 'The imported album is no longer in the library.' }));
    const d = within(await openDialog());
    fireEvent.click(d.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    resolve1(importPreview({ refusal_code: '', refusal_message: '' }));
    fireEvent.click(screen.getByRole('button', { name: 'Rollback' }));
    const d2 = within(await screen.findByRole('dialog', { name: /Roll back/ }));
    expect(await d2.findByText(/no longer in the library/)).toBeTruthy();
    expect(confirmBtn(d2).disabled).toBe(true);
    expect(getTransactionRollbackPreview).toHaveBeenCalledTimes(2);
    expect(rollbackTransaction).not.toHaveBeenCalled();
  });

  it('reopen after an allowed preview does not show the stale allowed preview at the first render', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValueOnce(importPreview({ refusal_code: '', refusal_message: '' }))
      .mockReturnValueOnce(new Promise(() => {}));
    const d = within(await openDialog());
    await d.findByText(/Artist A — Album B/);
    fireEvent.click(d.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: 'Rollback' }));
    const d2 = within(screen.getByRole('dialog', { name: /Roll back/ }));
    expect(confirmBtn(d2).disabled).toBe(true);
  });

  // Behavioural guard: jsdom flushes the effect before the query, so this passes without the gate too; the
  // transaction_id test below is the decisive one.
  it('switching to another transaction shows only that transaction\'s loading state (#895 NB1)', async () => {
    const tx2 = { ...tx, id: 'tx-2', summary: 'Import other album' };
    vi.mocked(getTransactions).mockResolvedValue({ ok: true, transactions: [tx, tx2], total: 2 });
    vi.mocked(getTransaction).mockImplementation(async (id: string) => ({ ok: true, transaction: id === 'tx-2' ? tx2 : tx }));
    vi.mocked(getTransactionRollbackPreview).mockResolvedValueOnce(importPreview({ refusal_code: '', refusal_message: '' }))
      .mockReturnValueOnce(new Promise(() => {}));
    render(<LibraryChanges />);
    fireEvent.click(await screen.findByRole('button', { name: 'Rollback' }));
    const d = within(await screen.findByRole('dialog', { name: /Roll back/ }));
    await d.findByText(/Artist A — Album B/);
    fireEvent.click(d.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    // The other transaction's dialog: its preview is still loading, so tx-1's must not paint, not even once.
    fireEvent.click(screen.getByRole('button', { name: /Import other album/ }));
    await waitFor(() => expect(getTransaction).toHaveBeenLastCalledWith('tx-2', expect.anything()));
    fireEvent.click(await screen.findByRole('button', { name: 'Rollback' }));
    const d2 = within(screen.getByRole('dialog', { name: /Roll back/ }));
    expect(d2.queryByText(/Artist A — Album B/)).toBeNull();
    expect(confirmBtn(d2).disabled).toBe(true);
    expect(getTransactionRollbackPreview).toHaveBeenLastCalledWith('tx-2');
  });

  it('ignores a response whose transaction_id is not the one asked about', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue({ ...importPreview({ refusal_code: '', refusal_message: '' }), transaction_id: 'tx-other' });
    const d = within(await openDialog());
    await waitFor(() => expect(getTransactionRollbackPreview).toHaveBeenCalledWith('tx-1'));
    await act(async () => {});
    expect(d.queryByText(/Artist A — Album B/)).toBeNull();
    expect(d.getByText(/Loading what the rollback would do/)).toBeTruthy();
    expect(confirmBtn(d).disabled).toBe(true);
  });

  it('double-clicking Confirm posts once', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(importPreview({ refusal_code: '', refusal_message: '' }));
    vi.mocked(rollbackTransaction).mockReturnValue(new Promise(() => {}));
    const d = within(await openDialog());
    await d.findByText(/Artist A — Album B/);
    const b = confirmBtn(d);
    fireEvent.click(b); fireEvent.click(b);
    await waitFor(() => expect(rollbackTransaction).toHaveBeenCalled());
    expect(rollbackTransaction).toHaveBeenCalledTimes(1);
  });

  it('Escape closes without rolling back; dialog has a description wired for SR', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(importPreview({ refusal_code: '', refusal_message: '' }));
    const dialog = await openDialog();
    await within(dialog).findByText(/Artist A — Album B/);
    expect(dialog.getAttribute('aria-labelledby')).toBeTruthy();
    expect(dialog.getAttribute('aria-describedby')).toBeTruthy();
    fireEvent.keyDown(document.activeElement || dialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(rollbackTransaction).not.toHaveBeenCalled();
  });

  it('disables Rollback while the POST is in flight, so it cannot be confirmed twice', async () => {
    vi.mocked(getTransactionRollbackPreview).mockResolvedValue(importPreview({ refusal_code: '', refusal_message: '' }));
    let settle: (v: never) => void = () => {};
    vi.mocked(rollbackTransaction).mockReturnValue(new Promise((res) => { settle = res; }));
    const d = within(await openDialog());
    await d.findByText(/Artist A — Album B/);
    fireEvent.click(confirmBtn(d));
    const busy = await screen.findByRole('button', { name: 'Rolling back…' }) as HTMLButtonElement;
    expect(busy.disabled).toBe(true);
    expect(rollbackTransaction).toHaveBeenCalledWith('tx-1');
    settle({ ok: true, status: 'Rolled Back' } as never);
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Rolling back…' })).toBeNull());
    expect(rollbackTransaction).toHaveBeenCalledTimes(1);
  });
});
