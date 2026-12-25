// Import Source: "Retry failed imports" shows only when the last batch import has
// failed folders the server can retry, and its label says how many.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return { ...actual, getAiBatchStatus: vi.fn(), getSetupStatus: vi.fn() };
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
    expect(await screen.findByRole('button', { name: 'Retry 4 failed imports' })).toBeTruthy();
  });

  it('uses the singular for one folder', async () => {
    mocked.getAiBatchStatus.mockResolvedValue(batch(1) as never);
    renderPanel();
    expect(await screen.findByRole('button', { name: 'Retry 1 failed import' })).toBeTruthy();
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
  });
});
