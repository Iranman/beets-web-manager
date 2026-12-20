// WB-01: GET /api/ai-batch-import/status answers 200 {ok:true, state:null} when there is no
// batch. Import Source treats that as "no batch": no crash text, no stale Running state.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getAiBatchStatus: vi.fn(),
    getSetupStatus: vi.fn(),
    previewImportTarget: vi.fn(() => new Promise(() => undefined)),
  };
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

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => undefined)));
  mocked.getSetupStatus.mockResolvedValue({ paths: { downloads: { path: '/srv/dl', exists: true } } } as never);
  mocked.getAiBatchStatus.mockResolvedValue({ ok: true, state: null } as never);
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe('Import Source with no batch (state: null)', () => {
  it('a remembered batch whose status comes back null is shown as gone, not as a script error', async () => {
    localStorage.setItem('beets:ai-batch-import-job-id', 'job1');
    renderPanel();
    expect((await screen.findAllByText(/Batch job no longer exists/)).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Cannot read|null/)).toBeNull();
  });

  it('the mount probe with no batch remembers nothing', async () => {
    renderPanel();
    await waitFor(() => expect(mocked.getAiBatchStatus).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(localStorage.getItem('beets:ai-batch-import-job-id')).toBeNull();
    expect(screen.queryByText(/Cannot read|null/)).toBeNull();
  });
});
