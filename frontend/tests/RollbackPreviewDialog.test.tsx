import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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
    ['membership_matches is false', importPreview({ membership_matches: false }), /album changed since the import/],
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

  it('keeps Confirm disabled and says what to do when the preview cannot load', async () => {
    vi.mocked(getTransactionRollbackPreview).mockRejectedValue(new Error('Beets did not answer the rollback preview.'));
    const d = within(await openDialog());
    expect(await d.findByText(/Beets did not answer the rollback preview/)).toBeTruthy();
    expect((d.getByRole('button', { name: 'Confirm rollback' }) as HTMLButtonElement).disabled).toBe(true);
    expect(d.getByRole('button', { name: 'Retry preview' })).toBeTruthy();
  });
});
