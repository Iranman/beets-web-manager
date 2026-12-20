// WB-01 Q1-D02: a Workbench load schedules "Library disk reconciliation" (a ~15 ms job) while
// the shared job list is read, so the first list shows it running. The bar must clear on the
// next read within seconds, not trust that list for the old 15 s running poll.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';

const reads = vi.hoisted(() => ({ count: 0 }));
vi.mock('../src/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/lib/api')>();
  const reconcile = { job_id: 'rec-1', label: 'Library disk reconciliation', created_at: 1, log: [], state: {}, metadata: { type: 'library-reconcile' } };
  return {
    ...actual,
    apiGet: vi.fn(async (url: string) => {
      if (url !== '/api/jobs') return new Promise(() => undefined);
      reads.count += 1;
      return { jobs: [{ ...reconcile, status: reads.count === 1 ? 'running' : 'success' }] };
    }),
  };
});

import NowWorkingBar from '../src/components/NowWorkingBar';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  reads.count = 0;
});

describe('Now Working bar clears a job that finished right after the list read (Q1-D02)', () => {
  it('drops "Library disk reconciliation" within 5 seconds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter><NowWorkingBar /></MemoryRouter>
      </QueryClientProvider>,
    );
    expect((await screen.findAllByText(/Library disk reconciliation/)).length).toBeGreaterThan(0);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(reads.count).toBeGreaterThan(1);
    expect(screen.queryAllByText(/Working: Library disk reconciliation/)).toHaveLength(0);
  });
});
