// Import as singletons (beet import -s): the option starts POST /api/import with
// singletons: true and lists each file's outcome with a link to Review or Library.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return {
    ...actual,
    getAiBatchStatus: vi.fn(),
    getSetupStatus: vi.fn(),
    runPreflight: vi.fn(),
    startAiBatchImport: vi.fn(),
    startSingletonImport: vi.fn(),
  };
});

import * as client from '../src/api/client';
import { IntakePanel } from '../src/features/intake/IntakePanel';

const mocked = vi.mocked(client);
const ROOT = '/srv/dl';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

function renderIntake() {
  mocked.getSetupStatus.mockResolvedValue({ paths: { downloads: { path: ROOT, exists: true } } } as never);
  mocked.getAiBatchStatus.mockResolvedValue({ state: { status: 'idle' } } as never);
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter><IntakePanel /></MemoryRouter>
    </QueryClientProvider>,
  );
}

const JOB = {
  ok: true,
  job_id: 's1',
  label: 'Import singletons: loose',
  status: 'success',
  created_at: 0,
  result: {
    ok: true,
    singletons: true,
    files: 3,
    counts: { imported: 1, review: 1, duplicate: 1 },
    results: [
      { path: `${ROOT}/loose/a.flac`, status: 'imported', library_path: '/music/Non-Album/A/a.flac', transaction_id: 'tx-1' },
      { path: `${ROOT}/loose/b.flac`, status: 'review', reason_code: 'identity_unconfirmed', reason: 'AcoustID could not confirm one recording.', queued: true },
      { path: `${ROOT}/loose/c.flac`, status: 'duplicate', existing_item_id: 7, existing_path: '/music/C/c.flac' },
    ],
  },
};

describe('startSingletonImport payload', () => {
  it('posts the path with singletons: true to /api/import', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ok: true, job_id: 's1', singletons: true }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    const { startSingletonImport } = await vi.importActual<typeof import('../src/api/client')>('../src/api/client');
    await startSingletonImport(`${ROOT}/loose`);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('/api/import');
    expect(JSON.parse(String(init.body))).toEqual({ path: `${ROOT}/loose`, singletons: true });
  });
});

describe('Import as singletons option', () => {
  it('starts a singleton import and shows each file outcome with its link', async () => {
    mocked.startSingletonImport.mockResolvedValue({ ok: true, job_id: 's1' } as never);
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(JOB), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    })));
    renderIntake();
    const field = await screen.findByDisplayValue(ROOT);
    fireEvent.change(field, { target: { value: `${ROOT}/loose` } });

    const option = screen.getByRole('checkbox', { name: /Import as singletons \(loose tracks, like beet import -s\)/ });
    expect(screen.getByText(/matched on its own, placed by your Beets singleton path, and never grouped into an album/)).toBeTruthy();
    fireEvent.click(option);
    expect(screen.queryByRole('button', { name: /Preview Import All/ })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Import as singletons' }));
    await waitFor(() => expect(mocked.startSingletonImport).toHaveBeenCalledWith(`${ROOT}/loose`));
    expect(mocked.startAiBatchImport).not.toHaveBeenCalled();

    const results = await screen.findByRole('region', { name: 'Singleton import results' });
    const rows = within(results).getAllByRole('listitem');
    expect(within(rows[0]).getByText('Imported')).toBeTruthy();
    expect(within(rows[0]).getByRole('link', { name: /Library Changes/ }).getAttribute('href')).toBe('/import?tab=changes&tx=tx-1');
    expect(within(rows[1]).getByText('Sent to Review')).toBeTruthy();
    expect(within(rows[1]).getByText(/AcoustID could not confirm/)).toBeTruthy();
    expect(within(rows[1]).getByRole('link', { name: 'Open Review' }).getAttribute('href')).toBe('/import?tab=review');
    expect(within(rows[2]).getByText('Duplicate')).toBeTruthy();
    expect(within(rows[2]).getByRole('link', { name: 'Open Library' }).getAttribute('href')).toBe('/library');
  });

  it('shows a refused start as nothing imported', async () => {
    mocked.startSingletonImport.mockRejectedValue(new Error('Singleton import reads from inside the downloads folder.'));
    renderIntake();
    await screen.findByDisplayValue(ROOT);
    fireEvent.click(screen.getByRole('checkbox', { name: /Import as singletons/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Import as singletons' }));
    expect(await screen.findByText(/Could not start the singleton import: Singleton import reads from inside the downloads folder\. Nothing was imported\./)).toBeTruthy();
  });
});
