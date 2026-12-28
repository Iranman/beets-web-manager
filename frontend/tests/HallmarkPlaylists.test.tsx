import { cleanup, fireEvent, screen, within } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { renderPlaylists as renderPanel } from './playlistPanelHarness';
import { getPlaylists, getPlaylistSyncStatus } from '../src/api/client';

// Workbench > Playlists keeps the Hallmark / Bolder mixtape bits inside the Workbench frame: J-card
// sleeves that stay decorative, the walnut crate, filters that announce their state, one glass bar.
vi.mock('../src/api/client', async (importActual) => {
  const pending = () => vi.fn(() => new Promise(() => undefined));
  return {
    apiErrorBody: (await importActual<typeof import('../src/api/client')>()).apiErrorBody,
    applySafePlaylistSuggestions: pending(),
    cleanupPlaylistQuality: pending(),
    createPlaylist: pending(),
    deletePlaylist: pending(),
    applyPlaylistTrackAction: pending(),
    getJob: pending(),
    getPlaylistDetails: pending(),
    getPlaylistDownloadStatus: pending(),
    getPlaylistRows: pending(),
    getPlaylistSyncStatus: vi.fn(),
    getPlaylists: vi.fn(),
    getPlaylistSuggestions: pending(),
    placePlaylistQuality: pending(),
    parsePlaylist: pending(),
    resolvePlaylistTrack: pending(),
    runPlaylistPipelineAction: pending(),
    startPlaylistDownload: pending(),
    syncPlaylists: pending(),
  };
});

const styles = readFileSync(join(__dirname, '../src/styles.css'), 'utf8');

async function renderPlaylists() {
  vi.mocked(getPlaylists).mockResolvedValue({
    ok: true,
    playlists: [
      { name: 'Late Night Drive', tracks: 10, available: 8, missing: 2, has_m3u: true },
      { name: 'Sunday Records', tracks: 4, available: 4, missing: 0, has_m3u: true },
    ],
  } as never);
  vi.mocked(getPlaylistSyncStatus).mockResolvedValue({ ok: true, enabled: false, interval: 0, running: false });
  renderPanel();
  await screen.findByText('Late Night Drive');
}

describe('Hallmark Playlists', () => {
  afterEach(() => { vi.clearAllMocks(); cleanup(); });

  it('sums the saved playlists in one catalogue line, each figure a single text node', async () => {
    await renderPlaylists();
    expect(screen.getByText('2 saved', { exact: true })).toBeTruthy();
    expect(screen.getByText('12 of 14 tracks in Beets', { exact: true })).toBeTruthy();
  });

  it('gives syncing its own titled section that holds Sync All to Plex', async () => {
    await renderPlaylists();
    const sync = screen.getByRole('region', { name: 'Sync to Plex' });
    expect(within(sync).getByRole('button', { name: 'Sync All to Plex' })).toBeTruthy();
    expect(screen.getByRole('region', { name: 'Add or import playlist' })).toBeTruthy();
  });

  it('saved-playlist filters are toggles that report aria-pressed', async () => {
    await renderPlaylists();
    const filters = screen.getByRole('group', { name: 'Filter saved playlists' });
    const all = within(filters).getByRole('button', { name: 'All 2' });
    const clean = within(filters).getByRole('button', { name: /^Clean / });
    expect(all.getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(clean);
    expect(clean.getAttribute('aria-pressed')).toBe('true');
    expect(all.getAttribute('aria-pressed')).toBe('false');
  });

  it('keeps every mixtape sleeve out of the accessibility tree', async () => {
    await renderPlaylists();
    const sleeves = document.querySelectorAll('.mixtape');
    expect(sleeves.length).toBe(3);
    sleeves.forEach((sleeve) => expect(sleeve.getAttribute('aria-hidden')).toBe('true'));
  });

  it('scopes the bolder treatment to .playlists-bolder on the ops-split frame', async () => {
    await renderPlaylists();
    expect(document.querySelector('.playlists-bolder.ops-split')).toBeTruthy();
  });

  it('marks the expanded saved-playlist row with the shared brass rail and liner-note small-caps', async () => {
    await renderPlaylists();
    expect(document.querySelector('.liner-label')).toBeTruthy();
    expect(document.querySelector('.brass-rail')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Expand details for Late Night Drive' }));
    expect(document.querySelector('.brass-rail')).toBeTruthy();
  });

  it('keeps the one frosted-glass moment on the sticky pipeline bar with an @supports fallback', () => {
    expect(styles).toMatch(/\.playlists-bolder \.pl-tracks-bar \{[^}]*background-color: color-mix\(in srgb, var\(--color-graphite-950\)/);
    expect(styles).toMatch(/@supports \([^)]*backdrop-filter[\s\S]*?\.playlists-bolder \.pl-tracks-bar \{[\s\S]*?backdrop-filter: blur/);
    const open = readFileSync(join(__dirname, '../src/features/playlists/OpenPlaylist.tsx'), 'utf8');
    expect(open.match(/sticky top-\[var\(--bw-header-h\)\]/g)).toHaveLength(1);
  });

  it('reuses the record ring as the saved-playlists loading spinner', () => {
    const src = readFileSync(join(__dirname, '../src/features/playlists/SavedPlaylists.tsx'), 'utf8');
    expect(src).toContain("import { RecordRing } from '../../components/RecordRing';");
    expect(src).toMatch(/<RecordRing spinning/);
  });

  it('sizes the mixtape in rem, not in percentages of its row', () => {
    expect(styles).toMatch(/\.mixtape \{[^}]*padding: 0\.875rem;/);
    expect(styles).not.toMatch(/\.mixtape[^{]*\{[^}]*padding:[^;]*%/);
  });
});
