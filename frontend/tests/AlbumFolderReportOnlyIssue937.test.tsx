import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Jobs from '../src/views/Jobs';

// #937: a report-only album-folder issue (apply_available: false, e.g. a folder holding only
// empty subfolders) is "Needs review", not "Blocked", so Fix / Apply fix must key off
// apply_available as well as the risk label.

const issue = {
  id: 'only-empty-subs',
  artist: 'Artist',
  album: 'Album',
  issue_types: ['empty_subfolders_only'],
  safety: 'Needs review',
  risk_level: 'Needs review',
  risk_reason: 'Needs review: Contains only empty subfolders: CD1.',
  apply_available: false,
  current_folders: ['/music/Artist/Album (2020)'],
};

function stubFetch() {
  vi.spyOn(global, 'fetch').mockImplementation((input: RequestInfo | URL) => {
    const url = String(input);
    let body: Record<string, unknown> = { ok: true };
    if (url.endsWith('/api/jobs')) body = { ok: true, jobs: [] };
    else if (url.includes('/api/jobs/feed')) body = { ok: true, entries: [] };
    else if (url.includes('/api/clean/album-folders/report')) body = { ok: true, exists: true, report: { issues: [issue] } };
    else if (url.includes('/report')) body = { ok: true, exists: false, report: {} };
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  });
}

describe('album-folder report-only issue (#937)', () => {
  afterEach(() => { vi.restoreAllMocks(); cleanup(); });

  it('disables Fix and Apply fix when apply_available is false', async () => {
    stubFetch();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/jobs']}><Jobs /></MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Open saved folder report' }));
    const reason = await screen.findByText(issue.risk_reason);
    const row = reason.closest('.grid') as HTMLElement;
    expect((within(row).getByRole('button', { name: 'Fix' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(within(row).getByRole('button', { name: 'Preview' }));
    expect(((await screen.findByRole('button', { name: 'Apply fix' })) as HTMLButtonElement).disabled).toBe(true);
  });
});
