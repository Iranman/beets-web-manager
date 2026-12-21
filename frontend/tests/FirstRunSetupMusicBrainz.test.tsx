import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { MusicBrainzSummaryRow, RequiredPluginCard } from '../src/components/FirstRunSetup';
import type { PluginHealthStatus } from '../src/api/types';

// #892 QA N3: since musicbrainz is a required plugin the user's config.yaml must list,
// the wizard has to show the backend's cause-specific note, not claim it is
// auto-configured, and not hardcode "MusicBrainz Connected" on the review screen.

afterEach(cleanup);

const NOTE = 'Not loaded, so Beets has no metadata source and imports cannot find matches. '
  + 'Remove `musicbrainz` from `disabled_plugins:` in config.yaml (System → config editor), then restart Web Manager.';

function plugin(overrides: Partial<PluginHealthStatus>): PluginHealthStatus {
  return {
    name: 'musicbrainz', display_name: 'MusicBrainz Autotagger (Core)', category: 'REQUIRED',
    plugin_type: 'builtin', description: 'Core MusicBrainz album matching.', installed: true,
    enabled: false, loaded: false, healthy: false, note: NOTE, ...overrides,
  };
}

describe('required plugin card', () => {
  it('renders the backend note for an unhealthy plugin', () => {
    render(<RequiredPluginCard plugin={plugin({})} />);
    expect(screen.getByText(NOTE)).toBeTruthy();
    expect(screen.getByText(/Action required/)).toBeTruthy();
  });

  it('offers Enable MusicBrainz only for the not_listed cause', () => {
    render(<RequiredPluginCard plugin={plugin({ cause: 'not_listed' })} />);
    expect(screen.getByRole('button', { name: 'Enable MusicBrainz' })).toBeTruthy();
    cleanup();
    render(<RequiredPluginCard plugin={plugin({ cause: 'disabled_plugins' })} />);
    expect(screen.queryByRole('button', { name: 'Enable MusicBrainz' })).toBeNull();
    expect(screen.getByText(NOTE)).toBeTruthy();
  });

  it('adds a restart hint when musicbrainz is listed but not loaded', () => {
    render(<RequiredPluginCard plugin={plugin({ cause: 'listed_not_loaded' })} />);
    expect(screen.getByText(/Restart needed/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Enable MusicBrainz' })).toBeNull();
  });

  it('does not repeat the note for a healthy plugin', () => {
    render(<RequiredPluginCard plugin={plugin({ healthy: true, loaded: true, enabled: true, note: 'Ready' })} />);
    expect(screen.queryByText('Ready', { selector: 'p' })).toBeNull();
  });
});

describe('review screen MusicBrainz row', () => {
  it('reads Connected only when setup status says connected', () => {
    render(<MusicBrainzSummaryRow integration={{ configured: true, required: true, state: 'connected' }} />);
    expect(screen.getByText('Connected')).toBeTruthy();
  });

  it('reads Not connected with the next step when the plugin is installed but disabled', () => {
    const note = 'The musicbrainz plugin is not loaded, so imports cannot find matches. Add it to `plugins:`.';
    render(<MusicBrainzSummaryRow integration={{ configured: false, required: true, state: 'installed_but_disabled', note }} />);
    expect(screen.queryByText('Connected')).toBeNull();
    expect(screen.getByText('Not connected')).toBeTruthy();
    expect(screen.getByText(note)).toBeTruthy();
  });

  it('does not claim a connection when the status is unknown', () => {
    render(<MusicBrainzSummaryRow integration={undefined} />);
    expect(screen.queryByText('Connected')).toBeNull();
    expect(screen.getByText('Unknown')).toBeTruthy();
  });
});

describe('wizard source', () => {
  const setup = readFileSync(resolve(__dirname, '../src/components/FirstRunSetup.tsx'), 'utf8');
  it('no longer says every required plugin is auto-configured', () => {
    expect(setup).not.toContain('Auto-configured for Web Manager');
  });
});
