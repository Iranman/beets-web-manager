import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Jobs from '../src/views/Jobs';

const job = { job_id: 'sync-7', label: 'Playlist sync', status: 'success', created_at: 1, log: ['synced 3 playlists'] };
// Not in the in-memory list, but GET /api/jobs/<id> still loads it from disk (WB-01).
const archived = { job_id: 'old-9', label: 'Soulseek Import: Old Album', status: 'failed', created_at: 0, log: ['failed'], metadata: { type: 'download-import' } };
const failedImport = { job_id: 'imp-1', label: 'Soulseek Import: A', status: 'failed', created_at: 2, log: [], metadata: { type: 'download-import' } };
const failedSync = { job_id: 'sync-9', label: 'Playlist sync broke', status: 'failed', created_at: 3, log: [], metadata: { type: 'playlist-sync' } };

function stubJobs(list: unknown[] = [job]) {
  vi.spyOn(global, 'fetch').mockImplementation((input: RequestInfo | URL) => {
    const url = String(input);
    const json = (body: unknown, status = 200) => Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));
    if (url.endsWith('/api/jobs')) return json({ ok: true, jobs: list });
    if (url.includes('/api/jobs/sync-7')) return json({ ok: true, ...job });
    if (url.includes('/api/jobs/old-9')) return json({ ok: true, ...archived });
    if (/\/api\/jobs\/[^/]+$/.test(url)) return json({ ok: false, error: 'Job not found' }, 404);
    return json({ ok: true });
  });
}

function renderAt(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}><Jobs /></MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('Jobs deep link (#356 last_job_id)', () => {
  afterEach(() => { vi.restoreAllMocks(); cleanup(); });

  it('opens the job named by ?job=', async () => {
    stubJobs();
    renderAt('/jobs?job=sync-7');
    expect(await screen.findByRole('dialog')).toBeTruthy();
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([u]) => String(u).includes('/api/jobs/sync-7'))).toBe(true));
  });

  it('says so when the linked job is not in the list', async () => {
    stubJobs();
    renderAt('/jobs?job=gone-1');
    expect(await screen.findByText(/Job gone-1 could not be found/)).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('a ?job= missing from the list is loaded with GET /api/jobs/<id> and opened (WB-01)', async () => {
    stubJobs();
    renderAt('/jobs?job=old-9');
    const dialog = await screen.findByRole('dialog');
    expect((await within(dialog).findAllByText(/Soulseek Import: Old Album/)).length).toBeGreaterThan(0);
    expect(screen.queryByText(/could not be found/)).toBeNull();
  });

  it('?status=failed&type= shows only failed jobs of those types, and says so (WB-01 header link)', async () => {
    stubJobs([failedImport, failedSync]);
    renderAt('/jobs?status=failed&type=download-import');
    expect((await screen.findAllByText(/Soulseek Import: A/)).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Playlist sync broke/)).toBeNull();
    expect(screen.getByText(/Showing only these job types: download-import/)).toBeTruthy();
  });

  it('"Show all jobs" from ?status=failed&type= resets the status filter to All (WB-01 review)', async () => {
    const okImport = { job_id: 'imp-2', label: 'Soulseek Import: Fine', status: 'success', created_at: 4, log: [], metadata: { type: 'download-import' } };
    stubJobs([failedImport, failedSync, okImport]);
    renderAt('/jobs?status=failed&type=download-import');
    fireEvent.click(await screen.findByRole('link', { name: 'Show all jobs' }));
    expect(await screen.findByRole('button', { name: 'All', pressed: true })).toBeTruthy();
    expect((await screen.findAllByText(/Soulseek Import: Fine/)).length).toBeGreaterThan(0);
  });

  it('a type-only link: Failed, then "Show all jobs", ends on All with every status (WB-01 review round 3)', async () => {
    const okImport = { job_id: 'imp-2', label: 'Soulseek Import: Fine', status: 'success', created_at: 4, log: [], metadata: { type: 'download-import' } };
    stubJobs([failedImport, failedSync, okImport]);
    renderAt('/jobs?type=download-import');
    fireEvent.click(await screen.findByRole('button', { name: 'Failed', pressed: false }));
    expect(await screen.findByRole('button', { name: 'Failed', pressed: true })).toBeTruthy();
    fireEvent.click(screen.getByRole('link', { name: 'Show all jobs' }));
    expect(await screen.findByRole('button', { name: 'All', pressed: true })).toBeTruthy();
    expect((await screen.findAllByText(/Soulseek Import: Fine/)).length).toBeGreaterThan(0);
  });

  it('?status=failed opens Job History filtered to failed jobs (WB-01 header link)', async () => {
    stubJobs();
    renderAt('/jobs?status=failed');
    const failed = await screen.findByRole('button', { name: 'Failed', pressed: true });
    expect(failed).toBeTruthy();
    expect(screen.getByRole('button', { name: 'All', pressed: false })).toBeTruthy();
  });

  it('?tab=playlist-repair opens Playlist Review Rows on the linked playlist', async () => {
    stubJobs();
    renderAt('/jobs?tab=playlist-repair&playlist=Late%20Night%20Drive');
    const drawer = (await screen.findByText('Playlist Review Rows')).closest('details');
    expect(drawer?.open).toBe(true);
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([u]) => String(u).includes('/api/playlists/Late%20Night%20Drive/'))).toBe(true));
  });
});
