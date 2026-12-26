// Import Source: "Retry N failed folders" shows only when the last batch import has
// failed folders the server can retry, and its label says how many. A failed
// status check says so (with Retry check) instead of looking like "nothing to retry".
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return { ...actual, getAiBatchStatus: vi.fn(), getSetupStatus: vi.fn(), recoverAiBatch: vi.fn() };
});
vi.mock('../src/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/lib/api')>();
  return { ...actual, apiGet: vi.fn(() => new Promise(() => undefined)) };
});

import * as client from '../src/api/client';
import { IntakePanel } from '../src/features/intake/IntakePanel';

const mocked = vi.mocked(client);
const renderPanel = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter><IntakePanel /></MemoryRouter>
  </QueryClientProvider>,
);
const batch = (folders_retryable: number) => ({
  state: { status: 'canceled', batch_job_id: 'b1', job_id: 'j1', source_path: '/srv/dl', folders_retryable, folders: [] },
});

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => undefined)));
  mocked.getSetupStatus.mockResolvedValue({ paths: { downloads: { path: '/srv/dl', exists: true } } } as never);
});
afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe('Import Source retry button', () => {
  it('names how many failed folders it retries', async () => {
    mocked.getAiBatchStatus.mockResolvedValue(batch(4) as never);
    renderPanel();
    expect(await screen.findByRole('button', { name: 'Retry 4 failed folders' })).toBeTruthy();
  });

  it('uses the singular for one folder', async () => {
    mocked.getAiBatchStatus.mockResolvedValue(batch(1) as never);
    renderPanel();
    expect(await screen.findByRole('button', { name: 'Retry 1 failed folder' })).toBeTruthy();
  });

  it.each([
    ['no batch has run', { ok: true, state: null }],
    ['the last batch has nothing to retry', batch(0)],
  ])('is hidden when %s', async (_label, status) => {
    mocked.getAiBatchStatus.mockResolvedValue(status as never);
    renderPanel();
    await waitFor(() => expect(mocked.getAiBatchStatus).toHaveBeenCalled());
    await screen.findByRole('button', { name: 'Preview Import All' });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByRole('button', { name: /^Retry/ })).toBeNull();
    expect(screen.queryByText(/Couldn.t check/)).toBeNull();
  });

  it('says it could not check (not "nothing to retry") when the status request fails, and Retry check recovers', async () => {
    mocked.getAiBatchStatus.mockRejectedValueOnce(new Error('HTTP 503')).mockResolvedValue(batch(2) as never);
    renderPanel();
    const notice = screen.getByRole('status'); // mounted before it has anything to say
    expect(notice.textContent).toBe('');
    await waitFor(() => expect(notice.textContent).toMatch(/Couldn.t check the last batch import for failed folders/));
    expect(screen.queryByRole('button', { name: /^Retry [0-9]/ })).toBeNull();
    expect(screen.getByRole('button', { name: 'Preview Import All' })).toBeTruthy(); // not blocking
    fireEvent.click(within(notice).getByRole('button', { name: 'Retry check' }));
    expect(await screen.findByRole('button', { name: 'Retry 2 failed folders' })).toBeTruthy();
    expect(screen.queryByText(/Couldn.t check/)).toBeNull();
  });

  it('refetches the count after a retry answers nothing_to_retry, so the stale button goes away', async () => {
    mocked.getAiBatchStatus
      .mockResolvedValueOnce(batch(1) as never) // mount
      .mockResolvedValueOnce(batch(1) as never) // dialog opens
      .mockResolvedValue(batch(0) as never); // refetch after the retry
    mocked.recoverAiBatch.mockResolvedValue({
      ok: true, job_id: 'j1', reconnected: true, state: { ...batch(0).state, status: 'completed' },
    } as never);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry 1 failed folder' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Retry 1 folder' }));
    expect(await screen.findByText(/^Nothing was retried/)).toBeTruthy();
    await waitFor(() => expect(mocked.getAiBatchStatus).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(screen.queryByRole('button', { name: /^Retry [0-9]+ failed/ })).toBeNull());
  });

  it('drops the old count when a later status check fails, leaving only the notice', async () => {
    mocked.getAiBatchStatus
      .mockResolvedValueOnce(batch(1) as never) // mount
      .mockResolvedValueOnce(batch(1) as never) // dialog opens
      .mockRejectedValue(new Error('HTTP 503')); // refetch after the retry
    mocked.recoverAiBatch.mockResolvedValue({
      ok: true, job_id: 'j1', reconnected: true, state: { ...batch(0).state, status: 'completed' },
    } as never);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry 1 failed folder' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Retry 1 folder' }));
    expect(await screen.findByText(/Couldn.t check the last batch import/)).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByRole('button', { name: /^Retry [0-9]+ failed/ })).toBeNull();
    expect(screen.getByRole('button', { name: 'Retry check' })).toBeTruthy();
  });

  it('says "folders" in the button, the dialog title and the confirm button', async () => {
    mocked.getAiBatchStatus.mockResolvedValue(batch(3) as never);
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry 3 failed folders' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Retry failed folders from this batch?')).toBeTruthy();
    expect(await within(dialog).findByRole('button', { name: 'Retry 3 folders' })).toBeTruthy();
    expect(dialog.textContent).not.toMatch(/failed import/);
  });
});
