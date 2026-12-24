import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import { ArtistFoldersPanel } from '../src/features/artistfolders/ArtistFoldersPanel';

afterEach(cleanup);

const REASON = 'Not applied: artist-folder renaming and merging are not available yet, so no folders were changed.';

// Stable objects, like the real hook's state: the panel's effects depend on the job's identity,
// so a new object on each render would loop forever.
const { scanJob, scanResult } = vi.hoisted(() => ({
  scanJob: { status: 'success' },
  scanResult: {
    apply_supported: false as boolean,
    apply_unsupported_reason: '',
    groups: [{
      key: 'al',
      match_type: 'name',
      canonical: { name: 'Al Campbell' },
      variants: [{ name: 'Al Campbell', db_albums: 1 }],
      sources: [{ name: 'Al  Campbell', db_tracks: 1 }],
      source_audio_files: 1,
    }],
  },
}));

vi.mock('../src/lib/hooks', () => ({
  useJobPoll: (id: string | null) => ({ job: id === 'scan' ? scanJob : null }),
}));
vi.mock('../src/api/client', () => ({
  scanArtistFolders: vi.fn().mockResolvedValue({ job_id: 'scan' }),
  getJobResult: () => scanResult,
  mergeArtistFolders: vi.fn(),
  stampMbidFolders: vi.fn(),
}));

const isDisabled = (name: string) => (screen.getByRole('button', { name }) as HTMLButtonElement).disabled;

it('keeps changes disabled until the backend says they apply, and shows its reason', async () => {
  scanResult.apply_supported = false;
  scanResult.apply_unsupported_reason = REASON;
  render(<MemoryRouter><ArtistFoldersPanel /></MemoryRouter>);
  expect(isDisabled('Stamp IDs')).toBe(true);
  expect(isDisabled('Dry Run')).toBe(true);

  fireEvent.click(screen.getByRole('button', { name: 'Scan' }));
  fireEvent.click(await screen.findByLabelText('Select all'));
  expect(screen.getByText(REASON)).toBeTruthy();
  expect(isDisabled('Merge (1)')).toBe(true);
  expect(isDisabled('Dry run')).toBe(true);
  expect(screen.queryByText(/would be renamed/)).toBeNull();
});

it('fails closed when an older backend omits apply_supported', async () => {
  const saved = { ...scanResult };
  delete (scanResult as { apply_supported?: boolean }).apply_supported;
  delete (scanResult as { apply_unsupported_reason?: string }).apply_unsupported_reason;
  try {
    render(<MemoryRouter><ArtistFoldersPanel /></MemoryRouter>);
    fireEvent.click(screen.getByRole('button', { name: 'Scan' }));
    fireEvent.click(await screen.findByLabelText('Select all'));
    expect(isDisabled('Merge (1)')).toBe(true);
    expect(isDisabled('Dry run')).toBe(true);
    expect(isDisabled('Stamp IDs')).toBe(true);
    expect(isDisabled('Dry Run')).toBe(true);
    expect(screen.getByText(/did not report that folder changes can be applied/)).toBeTruthy();
  } finally {
    Object.assign(scanResult, saved);
  }
});

it('mirrors apply_supported from the scan instead of deciding itself', async () => {
  scanResult.apply_supported = true;
  scanResult.apply_unsupported_reason = '';
  render(<MemoryRouter><ArtistFoldersPanel /></MemoryRouter>);
  fireEvent.click(screen.getByRole('button', { name: 'Scan' }));
  fireEvent.click(await screen.findByLabelText('Select all'));
  expect(isDisabled('Merge (1)')).toBe(false);
  expect(isDisabled('Stamp IDs')).toBe(false);
  expect(screen.queryByText(REASON)).toBeNull();
});
