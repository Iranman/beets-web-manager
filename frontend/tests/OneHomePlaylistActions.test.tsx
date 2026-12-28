import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  applyPlaylistTrackAction,
  cleanupPlaylistQuality,
  createPlaylist,
  getPlaylistDetails,
  getPlaylistRows,
  getPlaylists,
  getPlaylistSyncStatus,
  parsePlaylist,
  runPlaylistPipelineAction,
  startPlaylistDownload,
} from '../src/api/client';
import { PlaylistsPanel } from '../src/features/playlists/PlaylistsPanel';
import { PlaylistsHarness as Harness } from './playlistPanelHarness';

const src = (p: string) => readFileSync(resolve(__dirname, '../src', p), 'utf8');

vi.mock('../src/api/client', async (importActual) => {
  const pending = () => vi.fn(() => new Promise(() => undefined));
  return {
    apiErrorBody: (await importActual<typeof import('../src/api/client')>()).apiErrorBody,
    applySafePlaylistSuggestions: pending(),
    applyPlaylistTrackAction: vi.fn(),
    cleanupPlaylistQuality: vi.fn(),
    createPlaylist: vi.fn(),
    deletePlaylist: pending(),
    getJob: pending(),
    getPlaylistDetails: vi.fn(),
    getPlaylistDownloadStatus: pending(),
    getPlaylistRows: vi.fn(),
    getPlaylistSyncStatus: vi.fn(),
    getPlaylists: vi.fn(),
    getPlaylistSuggestions: pending(),
    parsePlaylist: vi.fn(),
    placePlaylistQuality: vi.fn(),
    resolvePlaylistTrack: pending(),
    runPlaylistPipelineAction: vi.fn(),
    startPlaylistDownload: vi.fn(),
    syncPlaylists: pending(),
  };
});

const PLAYLIST = { name: 'Late Night Drive', tracks: 10, available: 8, missing: 2, has_m3u: true };

function stub(playlists: unknown[] = [PLAYLIST]) {
  vi.mocked(getPlaylists).mockResolvedValue({ ok: true, playlists } as never);
  vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false });
  vi.mocked(getPlaylistDetails).mockResolvedValue({ ok: true, name: PLAYLIST.name, available: 8, missing_count: 2, tracks_loaded: false, matched: [], missing: [] } as never);
}

// Owner decision 2026-12-27: Workbench > Playlists is the one playlist home. Making, matching,
// downloading, importing, pipeline runs, review-row repair and Plex sync all live there.
describe('playlist work has one home: Workbench > Playlists', () => {
  afterEach(() => { vi.clearAllMocks(); vi.restoreAllMocks(); cleanup(); localStorage.clear(); });

  it('the old pages are gone and nothing else renders playlist workflows', () => {
    expect(existsSync(resolve(__dirname, '../src/views/Playlists.tsx'))).toBe(false);
    expect(existsSync(resolve(__dirname, '../src/features/playlists/PlaylistPipelinePanel.tsx'))).toBe(false);
    expect(src('views/Import.tsx')).toContain('<PlaylistsPanel');
    expect(src('views/Import.tsx')).toContain("{ id: 'playlists', label: 'Playlists' }");
    expect(src('views/Jobs.tsx')).not.toContain('PlaylistQualityPanel');
    expect(src('components/layout/Shell.tsx')).not.toContain("'/playlists'");
    // One row page size and one pending-Plex test, shared by every list.
    for (const file of ['features/playlists/OpenPlaylist.tsx', 'features/playlists/PlaylistQualityPanel.tsx', 'features/playlists/PlaylistsPanel.tsx']) {
      expect(src(file), file).not.toMatch(/const PLAYLIST_ROW_PAGE_SIZE|function isPendingPlexTrack|getPlaylists\(/);
    }
    // Removed duplicate labels.
    const all = ['OpenPlaylist', 'SavedPlaylists', 'PlaylistsPanel', 'AddPlaylist'].map((f) => src(`features/playlists/${f}.tsx`)).join('\n');
    for (const gone of ['Scan Affected Plex Folders', 'Reconcile Playlist State', 'Retry Pending Plex Matches', 'Open in Workbench', 'Open Review Rows in Jobs']) {
      expect(all, gone).not.toContain(gone);
    }
  });

  it('the list opens a playlist, whose Run Pipeline starts run-full', async () => {
    stub();
    vi.mocked(runPlaylistPipelineAction).mockResolvedValue({ ok: true, action: 'run-full' } as never);
    render(<Harness />);
    await screen.findByText('Late Night Drive');
    expect(screen.queryByRole('button', { name: 'Run Pipeline' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Open' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Run Pipeline' }));
    await waitFor(() => expect(runPlaylistPipelineAction).toHaveBeenCalledWith('Late Night Drive', 'run-full'));
    fireEvent.click(screen.getByRole('button', { name: 'All saved playlists' }));
    expect(await screen.findByRole('heading', { name: 'Saved playlists' })).toBeTruthy();
  });

  it('a ?playlist= that names no saved playlist warns and stays on the list', async () => {
    stub();
    render(<Harness initial="Gone Mix" />);
    expect(await screen.findByText(/No saved playlist is named "Gone Mix"/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Run Pipeline' })).toBeNull();
    expect(getPlaylistDetails).not.toHaveBeenCalled();
  });

  it('follows a changed ?playlist=', async () => {
    stub([PLAYLIST, { ...PLAYLIST, name: 'Sunday Records' }]);
    const view = (selected: string) => <MemoryRouter><PlaylistsPanel selected={selected} onSelect={() => undefined} /></MemoryRouter>;
    const { rerender } = render(view('Late Night Drive'));
    await waitFor(() => expect(getPlaylistDetails).toHaveBeenCalledWith('Late Night Drive', { mode: 'summary' }));
    rerender(view('Sunday Records'));
    await waitFor(() => expect(getPlaylistDetails).toHaveBeenCalledWith('Sunday Records', { mode: 'summary' }));
  });

  it('Clear Job Status stays reachable for an idle playlist', async () => {
    stub();
    vi.mocked(runPlaylistPipelineAction).mockResolvedValue({ ok: true } as never);
    render(<Harness initial="Late Night Drive" />);
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Clear Job Status' }));
    await waitFor(() => expect(runPlaylistPipelineAction).toHaveBeenCalledWith('Late Night Drive', 'clear'));
  });

  it('Clear Checkpoint asks first and sends nothing when cancelled', async () => {
    stub([{ ...PLAYLIST, checkpoint_interrupted: true }]);
    vi.mocked(runPlaylistPipelineAction).mockResolvedValue({ ok: true } as never);
    render(<Harness initial="Late Night Drive" />);
    expect(await screen.findByRole('button', { name: 'Resume Pipeline' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Clear Checkpoint' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/Resume Pipeline can no longer continue it/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(runPlaylistPipelineAction).not.toHaveBeenCalled();
  });

  it('Clear Checkpoint clears once confirmed', async () => {
    stub([{ ...PLAYLIST, checkpoint_interrupted: true }]);
    vi.mocked(runPlaylistPipelineAction).mockResolvedValue({ ok: true } as never);
    render(<Harness initial="Late Night Drive" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Clear Checkpoint' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Clear Checkpoint' }));
    await waitFor(() => expect(runPlaylistPipelineAction).toHaveBeenCalledWith('Late Night Drive', 'clear'));
  });

  it('one Sync to Plex per saved playlist, and no folder-scan duplicate', async () => {
    stub([{ ...PLAYLIST, missing: 0, available: 10, plex_synced: false, plex_pending_count: 2 }]);
    vi.mocked(runPlaylistPipelineAction).mockResolvedValue({ ok: true, jobs_job_id: 'j1' } as never);
    render(<Harness />);
    await screen.findByText('Late Night Drive');
    expect(screen.getAllByRole('button', { name: 'Sync to Plex' })).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: 'Actions for Late Night Drive' }));
    const items = (await screen.findAllByRole('menuitem')).map((item) => item.textContent);
    expect(items).not.toContain('Sync to Plex');
    expect(items).not.toContain('Scan Affected Plex Folders');
    expect(items).toContain('Reconcile Playlist');
  });

  it('previews, then Save & Download Missing saves first and sends the picked source', async () => {
    stub();
    vi.mocked(parsePlaylist).mockResolvedValue({
      ok: true, total: 2,
      matched: [{ id: 1, artist: 'A', title: 'Have', query_artist: 'A', query_title: 'Have' }],
      missing: [{ artist: 'B', title: 'Want' }],
    } as never);
    vi.mocked(createPlaylist).mockResolvedValue({ ok: true, tracks_in_m3u: 1 } as never);
    vi.mocked(startPlaylistDownload).mockResolvedValue({ ok: true, job_id: 'dl-1' } as never);
    render(<Harness />);
    await screen.findByText('Late Night Drive');
    fireEvent.click(screen.getByRole('button', { name: 'Show Add or Import Playlist' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'Playlist name' }), { target: { value: 'New Mix' } });
    fireEvent.change(screen.getByRole('combobox', { name: 'Source' }), { target: { value: 'text' } });
    fireEvent.change(screen.getByRole('textbox', { name: 'Track list' }), { target: { value: 'A - Have\nB - Want' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview Matches' }));
    fireEvent.change(await screen.findByRole('combobox', { name: 'Download Source' }), { target: { value: 'slskd' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save & Download Missing' }));
    const dialog = await screen.findByRole('dialog');
    expect(createPlaylist).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save & Download Missing' }));
    await waitFor(() => expect(startPlaylistDownload).toHaveBeenCalledWith({
      name: 'New Mix',
      tracks: [{ artist: 'B', title: 'Want' }],
      all_tracks: [{ artist: 'A', title: 'Have' }, { artist: 'B', title: 'Want' }],
      methods: ['slskd'],
      sync_after_import: true,
    }));
    expect(createPlaylist).toHaveBeenCalledWith('New Mix', expect.any(Array), expect.any(Array), [{ artist: 'B', title: 'Want' }], 'text', 'A - Have\nB - Want');
    expect(localStorage.getItem('beets-playlist-download-job-id')).toBe('dl-1');
    expect(localStorage.getItem('beets-playlist-download-last-job-id')).toBe('dl-1');
  });

  it('the Add or import form keeps what was typed while a playlist is open', async () => {
    stub();
    render(<Harness />);
    await screen.findByText('Late Night Drive');
    fireEvent.click(screen.getByRole('button', { name: 'Show Add or Import Playlist' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'Playlist name' }), { target: { value: 'Half Done' } });
    fireEvent.click(screen.getByRole('button', { name: 'Open' }));
    fireEvent.click(await screen.findByRole('button', { name: 'All saved playlists' }));
    expect((await screen.findByRole('textbox', { name: 'Playlist name' }) as HTMLInputElement).value).toBe('Half Done');
  });

  it('Delete Staged Download keeps its confirmation, and Waiting Import offers Import Now', async () => {
    stub();
    vi.mocked(getPlaylistRows).mockResolvedValue({
      ok: true,
      rows: [{ artist: 'A', title: 'Song', pipeline_status: 'downloaded', staged_path: 'staged/song.flac' }],
      has_more: false,
    } as never);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    render(<Harness initial="Late Night Drive" />);
    fireEvent.click(await screen.findByRole('button', { name: /^Waiting Import/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Load Waiting Import Rows' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Actions for A – Song' }));
    expect(await screen.findByRole('menuitem', { name: 'Import Now' })).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: 'Resolve Match' })).toBeTruthy();
    fireEvent.click(screen.getByRole('menuitem', { name: 'Delete Staged Download' }));
    expect(confirm).toHaveBeenCalledWith('Delete this downloaded staging file? The Beets music library copy will not be deleted.');
    expect(applyPlaylistTrackAction).not.toHaveBeenCalled();
  });

  it('a missing row offers Retry Download beside the match fixes', async () => {
    stub();
    vi.mocked(getPlaylistRows).mockResolvedValue({ ok: true, rows: [{ artist: 'A', title: 'Gone', pipeline_status: 'missing' }], has_more: false } as never);
    vi.mocked(applyPlaylistTrackAction).mockResolvedValue({ ok: true, playlist: { ok: true, name: PLAYLIST.name }, job: { job_id: 'dl-9' } } as never);
    render(<Harness initial="Late Night Drive" />);
    fireEvent.click(await screen.findByRole('button', { name: /^Missing/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Load Missing Rows' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Actions for A – Gone' }));
    expect(screen.getByRole('menuitem', { name: 'Resolve Match' })).toBeTruthy();
    fireEvent.click(screen.getByRole('menuitem', { name: 'Retry Download' }));
    await waitFor(() => expect(applyPlaylistTrackAction).toHaveBeenCalledWith('Late Night Drive', 'retry_download', expect.objectContaining({ title: 'Gone' })));
  });

  it('?view=repair opens the review-row drawer; repair asks first and sends the same payload', async () => {
    stub([{ ...PLAYLIST, quality_review: 1 }]);
    vi.mocked(getPlaylistRows).mockResolvedValue({ ok: true, rows: [{ id: 42, artist: 'A', title: 'Song', quality: 'review' }], has_more: false } as never);
    vi.mocked(cleanupPlaylistQuality).mockResolvedValue({ ok: true, queued: true, job_id: 'job-1' } as never);
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true);
    render(<Harness initial="Late Night Drive" initialView="repair" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Load Available Rows to Find Review Rows' }));
    const repair = await screen.findByRole('button', { name: 'Repair Review Rows (1)' });
    fireEvent.click(repair);
    expect(confirm).toHaveBeenCalledWith('Queue playlist quality repair for 1 review row(s)? The job will write tags and move repaired tracks into normal album folders.');
    expect(cleanupPlaylistQuality).not.toHaveBeenCalled();
    fireEvent.click(repair);
    await waitFor(() => expect(cleanupPlaylistQuality).toHaveBeenCalledWith({
      dry_run: false, action: 'repair', filter: 'repair', item_ids: [42], limit: 50,
    }));
    expect(await screen.findByText(/Queued playlist quality repair for 1 row\(s\)/)).toBeTruthy();
  });

  it('?view=repair with no playlist opens the first one with review rows', async () => {
    stub([PLAYLIST, { ...PLAYLIST, name: 'Needs Fixing', quality_bad: 2 }]);
    render(<Harness initialView="repair" />);
    await waitFor(() => expect(getPlaylistDetails).toHaveBeenCalledWith('Needs Fixing', { mode: 'summary' }));
  });
});
