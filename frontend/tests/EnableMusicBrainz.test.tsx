import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as client from '../src/api/client';
import { EnableMusicBrainz } from '../src/components/EnableMusicBrainz';

// #892 N4: "Enable MusicBrainz" previews the exact config.yaml change, applies it only on
// confirm, then shows the backup path and the backend's own restart message.

vi.mock('../src/api/client', async (importActual) => ({
  ...(await importActual<typeof import('../src/api/client')>()),
  previewRecommendedPlugins: vi.fn(),
  applyRecommendedPlugins: vi.fn(),
}));
const mocked = vi.mocked(client);

const RESTART = 'restart Web Manager to apply it (Restart app in the top-right menu, or restart the container)';

beforeEach(() => {
  mocked.previewRecommendedPlugins.mockResolvedValue({
    recommended: ['musicbrainz'], configured: [], missing: ['musicbrainz'], would_change: true, diff: '+  - ********\n', revision: 'rev-1',
  });
  mocked.applyRecommendedPlugins.mockResolvedValue({
    ok: true, changed: true, added: ['musicbrainz'], backup: '/config/config.yaml.20261221-001500.bak', restart_required: true, message: RESTART,
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('Enable MusicBrainz', () => {
  it('previews, applies on confirm, then shows the backup and the backend restart message', async () => {
    const onApplied = vi.fn();
    render(<EnableMusicBrainz cause="not_listed" onApplied={onApplied} />);

    fireEvent.click(screen.getByRole('button', { name: 'Enable MusicBrainz' }));
    expect(mocked.previewRecommendedPlugins).toHaveBeenCalledWith(['musicbrainz']);
    expect(await screen.findByText(/Adds to plugins: in config.yaml: musicbrainz/)).toBeTruthy();
    expect(mocked.applyRecommendedPlugins).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Apply change' }));
    expect(mocked.applyRecommendedPlugins).toHaveBeenCalledWith(['musicbrainz'], 'rev-1');
    expect(await screen.findByText(/\/config\/config\.yaml\.20261221-001500\.bak/)).toBeTruthy();
    expect(screen.getByText(RESTART)).toBeTruthy();
    expect(onApplied).toHaveBeenCalled();
  });

  it('keeps the result visible once the refetched cause is no longer not_listed', async () => {
    const { rerender } = render(<EnableMusicBrainz cause="not_listed" onApplied={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'Enable MusicBrainz' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Apply change' }));
    await screen.findByText(/20261221-001500/);
    rerender(<EnableMusicBrainz cause="listed_not_loaded" onApplied={() => {}} />);
    expect(screen.getByText(/20261221-001500/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Enable MusicBrainz' })).toBeNull();
  });

  it('cancel writes nothing', async () => {
    render(<EnableMusicBrainz cause="not_listed" onApplied={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'Enable MusicBrainz' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }));
    expect(mocked.applyRecommendedPlugins).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Enable MusicBrainz' })).toBeTruthy();
  });

  it('a failed preview shows the error and writes nothing', async () => {
    mocked.previewRecommendedPlugins.mockRejectedValue(new Error('config.yaml could not be read'));
    render(<EnableMusicBrainz cause="not_listed" onApplied={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'Enable MusicBrainz' }));
    expect(await screen.findByText(/config\.yaml could not be read/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Apply change' })).toBeNull();
    expect(mocked.applyRecommendedPlugins).not.toHaveBeenCalled();
  });

  it('a failed apply shows the error, not success', async () => {
    mocked.applyRecommendedPlugins.mockRejectedValue(new Error('CSRF check failed'));
    const onApplied = vi.fn();
    render(<EnableMusicBrainz cause="not_listed" onApplied={onApplied} />);
    fireEvent.click(screen.getByRole('button', { name: 'Enable MusicBrainz' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Apply change' }));
    expect(await screen.findByText(/CSRF check failed/)).toBeTruthy();
    expect(screen.queryByText(/Backup/)).toBeNull();
    expect(onApplied).not.toHaveBeenCalled();
  });

  it('a config.yaml changed since the preview asks for a fresh review (409)', async () => {
    mocked.applyRecommendedPlugins.mockRejectedValue(Object.assign(new Error('stale'), {
      httpStatus: 409, body: { ok: false, error: 'stale', code: 'config_revision_conflict' },
    }));
    const onApplied = vi.fn();
    render(<EnableMusicBrainz cause="not_listed" onApplied={onApplied} />);
    fireEvent.click(screen.getByRole('button', { name: 'Enable MusicBrainz' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Apply change' }));
    expect(await screen.findByText(/config\.yaml changed since the preview; review again/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Apply change' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Enable MusicBrainz' })).toBeTruthy();
    expect(onApplied).not.toHaveBeenCalled();
  });

  it('says secret values, not plugin names, are masked in the diff', async () => {
    render(<EnableMusicBrainz cause="not_listed" onApplied={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'Enable MusicBrainz' }));
    expect(await screen.findByText(/secret values masked/)).toBeTruthy();
    expect(screen.queryByText(/plugin names masked/)).toBeNull();
  });

  it.each(['disabled_plugins', 'enabled_false', 'listed_not_loaded', null] as const)('offers no button for cause %s', (cause) => {
    render(<EnableMusicBrainz cause={cause} onApplied={() => {}} />);
    expect(screen.queryByRole('button', { name: 'Enable MusicBrainz' })).toBeNull();
  });
});
