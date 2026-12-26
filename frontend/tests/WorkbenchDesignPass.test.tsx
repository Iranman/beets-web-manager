import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import LibraryChanges, { rollbackSuccessMessage } from '../src/views/LibraryChanges';
import { fpcalcRow } from '../src/views/System';
import { getTransaction, getTransactions } from '../src/api/client';
import type { TransactionDetail } from '../src/api/types';

vi.mock('../src/api/client', async (importActual) => ({
  ...(await importActual<typeof import('../src/api/client')>()),
  approveTransaction: vi.fn(),
  applyTransaction: vi.fn(),
  cancelTransaction: vi.fn(),
  getTransaction: vi.fn(),
  getTransactionSettings: vi.fn(() => new Promise(() => {})),
  getTransactions: vi.fn(),
  rollbackTransaction: vi.fn(),
  saveTransactionSettings: vi.fn(),
  transactionExportUrl: vi.fn(() => '#'),
}));

const src = (p: string) => readFileSync(resolve(__dirname, '../src', p), 'utf8');

function tx(status: string): TransactionDetail {
  return {
    id: 'tx-1', created_at: 0, updated_at: 0, operation_type: 'import', status, dry_run: false,
    summary: 'Import an album', confidence: {}, counts: {},
    rollback: { available: true, allowed: false, allowed_reason: 'This transaction is already rolled back.' },
    cancel: { allowed: false, mode: null, code: 'not_cancellable', reason: `This transaction is ${status}.` },
    metadata: {}, changes: [], changes_total: 0,
  };
}

describe('Workbench design pass', () => {
  afterEach(cleanup);

  it('System fpcalc row never reads "ok" beside "not found on PATH"', () => {
    expect(fpcalcRow({ available: true, path: '' })).toEqual({ tone: 'ok', state: 'ok', detail: 'available (path not reported)' });
    expect(fpcalcRow({ available: true, path: '/usr/bin/fpcalc' }).detail).toBe('/usr/bin/fpcalc');
    expect(fpcalcRow({ available: false, path: '', state: 'missing' })).toEqual({ tone: 'warn', state: 'missing', detail: 'not found on PATH' });
    expect(fpcalcRow({ available: false, path: '', state: 'unknown' }).state).toBe('unknown');
  });

  it.each([
    ['Preview', false],
    ['Pending', true],
    ['Rolled Back', true],
    ['Failed', true],
    ['Approved', true],
  ])('Approve is enabled only for a Preview transaction (%s)', async (status, disabled) => {
    vi.mocked(getTransactions).mockResolvedValue({ ok: true, transactions: [tx(status)], total: 1 });
    vi.mocked(getTransaction).mockResolvedValue({ ok: true, transaction: tx(status) });
    render(<LibraryChanges />);
    const approve = await screen.findByRole('button', { name: 'Approve' }) as HTMLButtonElement;
    expect(approve.disabled).toBe(disabled);
    // A disabled Approve says why, like Cancel and Rollback do; an enabled one has no reason attached.
    const describedBy = approve.getAttribute('aria-describedby');
    if (disabled) {
      expect(document.getElementById(describedBy ?? '')?.textContent).toBe(`Only a Preview transaction can be approved. This one is ${status}.`);
    } else {
      expect(describedBy).toBeNull();
      expect(document.getElementById('approve-blocked-reason')).toBeNull();
    }
  });

  it('rollback message carries the composite-family counts', () => {
    expect(rollbackSuccessMessage({ rollback_ok: 1, rollback_failed: 0 }))
      .toBe('Rollback finished: 1 change undone. The transaction log below lists what moved and where.');
    expect(rollbackSuccessMessage({ rollback_ok: 3, rollback_failed: 1 })).toMatch(/^Rollback finished: 3 changes undone, 1 not undone\./);
    expect(rollbackSuccessMessage({ restored: 2 })).toBe('Rollback finished: 2 items restored.');
  });

  it('Import Source explains itself in text, not state-coloured chips, and shortcuts name their action', () => {
    const intake = src('features/intake/IntakePanel.tsx');
    expect(intake).not.toMatch(/label="Preview is read-only"/);
    expect(intake).toMatch(/Use downloads folder/);
    expect(intake).toMatch(/Use failed imports folder/);
  });

  it('Find Music rows spell out each source and keep brass for the page action', () => {
    const panel = src('features/acquisition/AcquisitionPanel.tsx');
    expect(panel).toMatch(/'Starting…' : source\.label/);
    expect(panel).not.toMatch(/shortLabel/);
  });

  it('Find Music source filter wraps at phone widths instead of clipping "Unmonitored"', () => {
    const panel = src('features/acquisition/AcquisitionPanel.tsx');
    const group = panel.match(/aria-label="Show rows from" className="([^"]+)"/)?.[1] ?? '';
    expect(group.split(' ')).toEqual(expect.arrayContaining(['flex', 'flex-wrap', 'max-w-full']));
    // Each option keeps its label on one line and shares the row, so a wrapped row is filled, not ragged.
    expect(panel).toMatch(/'flex-auto px-3 py-2 text-sm whitespace-nowrap transition-colors'/);
  });

  it('Find Music rows have one bordered main action; other row actions are text buttons', () => {
    const panel = src('features/acquisition/AcquisitionPanel.tsx');
    const row = panel.slice(panel.indexOf("onClick={() => void runDownload('slskd')}") - 400, panel.indexOf("'Search Lidarr'"));
    expect(row.match(/variant="outlined"/g)).toHaveLength(1);
    expect(row.match(/variant="text"/g)).toHaveLength(2);
    expect(row).not.toMatch(/variant="contained"/);
  });
});
