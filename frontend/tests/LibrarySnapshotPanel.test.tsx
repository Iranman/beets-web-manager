import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as client from '../src/api/client';
import { LibrarySnapshotPanel, formatDurationSeconds, snapshotRunSummary } from '../src/views/System';
import type { LibrarySnapshotStatusResponse } from '../src/api/types';

// System > Maintenance > Library folders: reports the backend's snapshot state and asks for a full rescan.

vi.mock('../src/api/client', () => ({
  getLibrarySnapshotStatus: vi.fn(),
  rescanLibrarySnapshot: vi.fn(),
  // System.tsx reads these at module load; unused here.
  testSetupAi: vi.fn(),
  testSetupMusicBrainz: vi.fn(),
  testSetupAcoustid: vi.fn(),
  testSetupPlex: vi.fn(),
}));

const mocked = vi.mocked(client);
const NOW = Math.floor(Date.now() / 1000);

function snap(overrides: Partial<LibrarySnapshotStatusResponse> = {}): LibrarySnapshotStatusResponse {
  return {
    ok: true,
    status: 'ready',
    snapshot: { exists: true, built_at: NOW - 600, full_built_at: NOW - 3600, size_bytes: 1_500_000, top_level_folders: 1200 },
    settings: { auto_enabled: true, full_time: '04:00', defer_max_hours: 3, folder_check_minutes: 60, lidarr_poll_minutes: 5, lidarr_configured: true },
    running: null,
    pending_changes: false,
    next_full_at: NOW + 7200,
    manual_requested_at: null,
    deferred: null,
    retry: null,
    last_success_at: NOW - 600,
    last_full_success_at: NOW - 3600,
    last_run: {
      scope: 'full', trigger: 'scheduled', status: 'success', started_at: NOW - 3962, finished_at: NOW - 3600,
      duration_seconds: 362, folders_examined: 15000, entries_read: 90000, top_folders_rescanned: 1200,
      discrepancies: { missing_files: 3, disk_only_albums: 120, path_unavailable: 0 },
      changes: { items_added: 0, items_removed: 0, items_moved: 0, folders_changed: 2, paths_reported: 0 },
      snapshot_bytes: 1_500_000, error: '',
    },
    last_folder_check: { at: NOW - 300, changed: 0, ok: true },
    lidarr: { enabled: true, last_poll_at: NOW - 60, last_success_at: NOW - 60, next_poll_at: NOW + 240, last_error: '' },
    ...overrides,
  };
}

function renderPanel() {
  return render(<MemoryRouter><LibrarySnapshotPanel /></MemoryRouter>);
}

const rowText = (name: string) => within(screen.getByRole('list', { name: 'Library snapshot' })).getByText(name).closest('li')!.textContent ?? '';

beforeEach(() => {
  mocked.getLibrarySnapshotStatus.mockReset();
  mocked.rescanLibrarySnapshot.mockReset();
});
afterEach(cleanup);

describe('Library snapshot panel', () => {
  it('shows the last full walk, the next one and the last run details', async () => {
    mocked.getLibrarySnapshotStatus.mockResolvedValue(snap());
    renderPanel();
    await screen.findByRole('list', { name: 'Library snapshot' });
    expect(rowText('Snapshot')).toContain('Ready');
    expect(rowText('Snapshot')).toContain('1,200 top-level folders');
    expect(rowText('Next full walk')).toContain('daily at 04:00');
    const last = rowText('Last run');
    expect(last).toContain('succeeded');
    expect(last).toContain('Full walk · daily schedule · 6 min 2 s · 15,000 folders examined');
    expect(last).toContain('3 files missing on disk, 120 disk-only album folders');
    expect(last).toContain('2 folders changed');
    expect(rowText('Lidarr imports')).toContain('polling');
  });

  it('says the snapshot is being built when none exists yet', async () => {
    mocked.getLibrarySnapshotStatus.mockResolvedValue(snap({
      status: 'initializing',
      snapshot: { exists: false, built_at: null, full_built_at: null, size_bytes: 0, top_level_folders: 0 },
      running: { job_id: 'j1', scope: 'full', trigger: 'initial', started_at: NOW - 30 },
      last_run: null, last_full_success_at: null, last_success_at: null,
    }));
    renderPanel();
    await screen.findByRole('list', { name: 'Library snapshot' });
    expect(rowText('Snapshot')).toContain('Building');
    expect(rowText('Snapshot')).toContain('No saved snapshot yet');
    expect(rowText('Running')).toContain('first start');
    expect((screen.getByRole('button', { name: 'Rescan running…' }) as HTMLButtonElement).hasAttribute('disabled')).toBe(true);
  });

  it('shows a failed run with its reason, the retry and the deferral', async () => {
    mocked.getLibrarySnapshotStatus.mockResolvedValue(snap({
      last_run: { scope: 'full', trigger: 'manual', status: 'failed', duration_seconds: 12, folders_examined: 40, error: 'OSError' },
      retry: { at: NOW + 600, attempts: 1, error: 'OSError' },
      deferred: { since: NOW - 60, reason: 'Clean All', until: NOW + 10740 },
      lidarr: { enabled: true, last_poll_at: NOW - 60, last_success_at: NOW - 900, next_poll_at: NOW + 600, last_error: 'authentication_error' },
      next_full_at: null,
    }));
    renderPanel();
    await screen.findByRole('list', { name: 'Library snapshot' });
    expect(rowText('Last run')).toContain('failed');
    expect(rowText('Last run')).toContain('Reason: OSError');
    expect(rowText('Retry')).toContain('retries automatically');
    expect(rowText('Retry')).toContain('music folder is mounted');
    expect(rowText('Deferred')).toContain('Waiting for Clean All');
    expect(rowText('Lidarr imports')).toContain('check LIDARR_API_KEY');
    expect(rowText('Next full walk')).toContain('Automatic updates are off');
  });

  it.each([
    ['started', 'Full rescan started.'],
    ['deferred', 'It waits for the running import'],
    ['already_running', 'already running'],
  ] as const)('reports the rescan outcome "%s"', async (outcome, text) => {
    mocked.getLibrarySnapshotStatus.mockResolvedValue(snap());
    mocked.rescanLibrarySnapshot.mockResolvedValue({ ok: true, status: outcome });
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Rescan library folders' }));
    expect(await screen.findByText(new RegExp(text))).toBeTruthy();
    expect(mocked.rescanLibrarySnapshot).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(mocked.getLibrarySnapshotStatus).toHaveBeenCalledTimes(2));
  });

  it('says what failed when the rescan request fails, and never reports success', async () => {
    mocked.getLibrarySnapshotStatus.mockResolvedValue(snap());
    mocked.rescanLibrarySnapshot.mockRejectedValue(new Error('HTTP 500'));
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: 'Rescan library folders' }));
    expect(await screen.findByText(/The rescan could not be requested: HTTP 500/)).toBeTruthy();
    expect(screen.queryByText(/Full rescan started/)).toBeNull();
  });

  it('says the status could not be loaded', async () => {
    mocked.getLibrarySnapshotStatus.mockRejectedValue(new Error('HTTP 502'));
    renderPanel();
    expect(await screen.findByText(/Library snapshot status could not be loaded: HTTP 502/)).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Rescan library folders' }) as HTMLButtonElement).hasAttribute('disabled')).toBe(true);
  });
});

describe('snapshot formatting', () => {
  it('formats durations', () => {
    expect(formatDurationSeconds(42)).toBe('42 s');
    expect(formatDurationSeconds(362)).toBe('6 min 2 s');
    expect(formatDurationSeconds(3720)).toBe('1 h 2 min');
  });
  it('says when a run found nothing', () => {
    expect(snapshotRunSummary({ scope: 'targeted', trigger: 'change', status: 'success', folders_examined: 1 })).toEqual([
      'Targeted update · library change · 1 folder examined',
      'No discrepancies found.',
    ]);
  });
});
