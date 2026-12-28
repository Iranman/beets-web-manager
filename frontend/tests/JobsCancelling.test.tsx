import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Jobs from '../src/views/Jobs';

// A cancelled job keeps running until its next safe stop. From the click until then the Jobs
// page must say "Cancelling…" and not offer a Cancel/Stop that looks as if it did nothing.

function stubFetch(jobs: unknown[]) {
  vi.spyOn(global, 'fetch').mockImplementation((input: RequestInfo | URL) => {
    const url = String(input);
    let body: Record<string, unknown> = { ok: true };
    if (url.endsWith('/api/jobs')) body = { ok: true, jobs };
    else if (url.includes('/api/jobs/feed')) body = { ok: true, entries: [] };
    else if (url.includes('/api/jobs/maintenance-runner/report')) body = { ok: true, exists: false, report: {} };
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  });
}

function renderJobs() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/jobs']}><Jobs /></MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('Jobs cancelling state', () => {
  afterEach(() => { vi.restoreAllMocks(); cleanup(); });

  it('shows Cancelling… on a running Clean All whose cancel was requested, with no live Stop', async () => {
    stubFetch([{
      job_id: 'ca-1', label: 'Clean All', status: 'running', cancelling: true, cancel_requested_at: 2,
      created_at: 1, started_at: 1, metadata: { type: 'maintenance-runner' },
      state: { maintenance_status: 'running', current_task: 'Release Group Merge' }, log: ['[cancel requested]'],
    }]);
    renderJobs();
    await waitFor(() => expect(screen.getAllByText('Cancelling…').length).toBeGreaterThan(0));
    expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull();
    for (const button of screen.getAllByRole('button', { name: 'Cancelling…' })) {
      expect((button as HTMLButtonElement).disabled).toBe(true);
    }
  }, 20000);

  it('keeps Stop available while no cancel was requested', async () => {
    stubFetch([{
      job_id: 'ca-2', label: 'Clean All', status: 'running', created_at: 1, started_at: 1,
      metadata: { type: 'maintenance-runner' }, state: { maintenance_status: 'running' }, log: [],
    }]);
    renderJobs();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Stop' })).toBeTruthy());
    expect(screen.queryByText('Cancelling…')).toBeNull();
  }, 20000);
});
