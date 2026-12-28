import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Jobs, { startedByText } from '../src/views/Jobs';

// After a cancelled Clean All the primary action is Start fresh; resuming is a labelled
// secondary choice that names the step. A failed run still offers Resume first (D15).

const CANCELLED_JOB = {
  job_id: 'ca-1', label: 'Clean All', status: 'cancelled', returncode: -1, created_at: 1, started_at: 1, finished_at: 1798434187,
  metadata: {
    type: 'maintenance-runner',
    started_by: { actor: 'admin', auth: 'session', client_ip: '192.0.2.7', user_agent: 'Firefox', start_mode: 'fresh' },
  },
  state: { maintenance_status: 'partial', current_task: 'Release Group Merge' }, log: [],
};

function stubFetch(jobs: unknown[], previousStatus: string, posts: unknown[]) {
  vi.spyOn(global, 'fetch').mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    let body: Record<string, unknown> = { ok: true };
    if (url.endsWith('/api/jobs/maintenance-runner') && init?.method === 'POST') {
      posts.push(init.body ? JSON.parse(String(init.body)) : null);
      body = { ok: true, job_id: 'ca-2' };
    } else if (url.endsWith('/api/jobs')) body = { ok: true, jobs };
    else if (url.includes('/api/jobs/feed')) body = { ok: true, entries: [] };
    else if (url.includes('/api/jobs/maintenance-runner/report')) {
      body = {
        ok: true, exists: true, report: {}, resumable: true,
        resume: { resumable: true, previous_status: previousStatus, next_task: 'release_group_merge', next_task_label: 'Release Group Merge', updated_at: 1798434187 },
      };
    }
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

describe('Clean All resume choice after a cancel', () => {
  afterEach(() => { vi.restoreAllMocks(); cleanup(); });

  it('offers Start fresh first and Resume from the named step as a secondary choice', async () => {
    const posts: unknown[] = [];
    stubFetch([CANCELLED_JOB], 'cancelled', posts);
    renderJobs();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Start fresh' })).toBeTruthy());
    expect(screen.queryByRole('button', { name: 'Resume Clean All' })).toBeNull();
    expect(screen.getAllByText('Cancelled').length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole('button', { name: 'Resume from Release Group Merge' }));
    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain('Resume the cancelled Clean All from Release Group Merge?');
    expect(dialog.textContent).toContain('You cancelled the last run');
    fireEvent.click(screen.getAllByRole('button', { name: 'Resume from Release Group Merge' }).at(-1)!);
    await waitFor(() => expect(posts).toEqual([{ resume: true }]));
  }, 20000);

  it('Start fresh sends force_fresh', async () => {
    const posts: unknown[] = [];
    stubFetch([CANCELLED_JOB], 'cancelled', posts);
    renderJobs();
    fireEvent.click(await screen.findByRole('button', { name: 'Start fresh' }));
    await screen.findByRole('dialog');
    fireEvent.click(screen.getAllByRole('button', { name: 'Start fresh' }).at(-1)!);
    await waitFor(() => expect(posts).toEqual([{ force_fresh: true }]));
  }, 20000);

  it('keeps Resume Clean All primary for a failed run', async () => {
    stubFetch([{ ...CANCELLED_JOB, status: 'failed', returncode: 1 }], 'failed', []);
    renderJobs();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Resume Clean All' })).toBeTruthy());
    expect(screen.queryByRole('button', { name: 'Start fresh' })).toBeNull();
  }, 20000);

  it('describes who started a job without any credential', () => {
    expect(startedByText(CANCELLED_JOB as never)).toBe('admin via session from 192.0.2.7 (Firefox); fresh start');
    expect(startedByText({ ...CANCELLED_JOB, metadata: { type: 'x' } } as never)).toBe('');
  });
});
