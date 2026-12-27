import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DedupPanel } from '../src/features/dedup/DedupPanel';
import Jobs from '../src/views/Jobs';

// C1 (community): no confirm may claim more or less than the backend does.
// Dedup cleanup quarantines (rollback_available=True); Clean All applies changes,
// and only the missing-file row removal cannot be undone.

vi.mock('../src/lib/hooks', async (importActual) => {
  const actual = await importActual<typeof import('../src/lib/hooks')>();
  return {
    ...actual,
    useDedupScan: () => ({
      scan: {
        ok: true, status: 'done', job_status: 'success', progress: 1, total: 1, log: [],
        duplicates: [{
          source_path: '/music/A/B/01.flac', source_filename: '01.flac', source_artist: 'A', source_title: 'T',
          lib_path: '/music/A/B/01 (1).flac', lib_artist: 'A', lib_title: 'T', confidence: 'high', reason: 'fingerprint',
        }],
      },
      error: null,
    }),
  };
});

function wrap(ui: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/jobs']}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

function stubFetch() {
  const calls: { url: string; method: string }[] = [];
  vi.spyOn(global, 'fetch').mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, method: init?.method ?? 'GET' });
    let body: Record<string, unknown> = { ok: true };
    if (url.endsWith('/api/jobs')) body = { ok: true, jobs: [] };
    else if (url.includes('/api/jobs/feed')) body = { ok: true, entries: [] };
    else if (url.includes('/api/jobs/maintenance-runner/report')) body = { ok: true, exists: false, report: {} };
    else if (url.includes('/api/jobs/maintenance-runner')) body = { ok: true, job_id: 'clean-1' };
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  });
  return calls;
}

const startPosts = (calls: { url: string; method: string }[]) =>
  calls.filter((c) => c.method === 'POST' && c.url.endsWith('/api/jobs/maintenance-runner'));

describe('C1 mutation confirmations', () => {
  afterEach(() => { vi.restoreAllMocks(); cleanup(); });

  it('dedup confirm says quarantine and undo, never permanent deletion', async () => {
    stubFetch();
    wrap(<DedupPanel />);
    fireEvent.click(await screen.findByLabelText(/Select all/));
    fireEvent.click(screen.getByRole('button', { name: /^Quarantine/ }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/moves to quarantine and leaves the Beets library only when Beets tracks both/)).toBeTruthy();
    expect(within(dialog).getByText(/undo a quarantine from Transactions/)).toBeTruthy();
    expect(within(dialog).queryByText(/permanently deleted|cannot be undone/i)).toBeNull();
  });

  it('downloads-mode dedup confirm says untracked download copies stay in place', async () => {
    stubFetch();
    wrap(<DedupPanel />);
    fireEvent.change(await screen.findByLabelText('Scan path'), { target: { value: '/downloads/complete' } });
    fireEvent.click(await screen.findByLabelText(/Select all/));
    fireEvent.click(screen.getByRole('button', { name: /^Quarantine/ }));
    const dialog = await screen.findByRole('dialog');
    // run_dedup_cleanup quarantines only a Beets-tracked copy with a tracked twin.
    expect(within(dialog).getByText(/moves to quarantine only when Beets tracks both it and its library twin/)).toBeTruthy();
    expect(within(dialog).getByText(/Download copies Beets does not track stay where they are/)).toBeTruthy();
    expect(within(dialog).queryByText(/These copies move to quarantine/)).toBeNull();
  });

  it('Clean All asks first, lists mutating phases with undo status, and Cancel starts nothing', async () => {
    const calls = stubFetch();
    wrap(<Jobs />);
    fireEvent.click(await screen.findByRole('button', { name: 'Clean All' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Start Clean All?')).toBeTruthy();
    const missing = within(dialog).getByText('Missing Files Scan').closest('li')!;
    expect(missing.textContent).toMatch(/Cannot be undone/);
    for (const label of ['Root Folder Repair', 'Release Group Merge', 'Duplicate Track Scan', 'Artwork Fetch', 'Genre Tagging']) {
      expect(within(dialog).getByText(label).closest('li')!.textContent).toMatch(/Can be undone from Transactions/);
    }
    // The engine refuses every artist-folder change and only artwork moves and
    // empty-folder removal apply in Release Group Merge; the copy must not promise more.
    expect(within(dialog).queryByText('Artist Folder Merge')).toBeNull();
    const rgMerge = within(dialog).getByText('Release Group Merge').closest('li')!.textContent!;
    expect(rgMerge).toMatch(/artwork/);
    expect(rgMerge).toMatch(/not available yet/);
    expect(rgMerge).not.toMatch(/merges duplicate album folders/);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(startPosts(calls)).toHaveLength(0);
  });

  it('Clean All starts only after the confirm button', async () => {
    const calls = stubFetch();
    wrap(<Jobs />);
    fireEvent.click(await screen.findByRole('button', { name: 'Clean All' }));
    const dialog = await screen.findByRole('dialog');
    expect(startPosts(calls)).toHaveLength(0);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Start Clean All' }));
    await waitFor(() => expect(startPosts(calls)).toHaveLength(1));
  });
});
