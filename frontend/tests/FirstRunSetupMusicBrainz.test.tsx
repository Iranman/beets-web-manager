import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MusicBrainzSummaryRow, RequiredPluginCard, SetupCompleteNotice, finishSetupSteps } from '../src/components/FirstRunSetup';
import type { PluginHealthStatus } from '../src/api/types';

// #892 QA N3: since musicbrainz is a required plugin the user's config.yaml must list,
// the wizard has to show the backend's cause-specific note, not claim it is
// auto-configured, and not hardcode "MusicBrainz Connected" on the review screen.

afterEach(cleanup);

const NOTE = 'Not loaded, so Beets has no metadata source and imports cannot find matches. '
  + 'Remove `musicbrainz` from `disabled_plugins:` in config.yaml (Settings › config.yaml), then restart Web Manager.';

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

  // QA B1: the wizard runs before the admin account exists, so the config-writing
  // endpoints would 401; the card offers no button and says what to do instead.
  it.each(['not_listed', 'disabled_plugins', 'enabled_false', 'config_invalid', undefined] as const)(
    'offers no config-writing button before sign-in (cause %s)', (cause) => {
      render(<RequiredPluginCard plugin={plugin({ cause })} />);
      expect(screen.queryByRole('button')).toBeNull();
      expect(screen.getByText(/You can finish setup without it/)).toBeTruthy();
      expect(screen.getByText(NOTE)).toBeTruthy();
    });

  // QA F2: System's button fixes only `not_listed`, so only that cause names it.
  it('names System → Enable MusicBrainz only for the not_listed cause', () => {
    render(<RequiredPluginCard plugin={plugin({ cause: 'not_listed' })} />);
    expect(screen.getByText(/Finish setup, then use System → Enable MusicBrainz/)).toBeTruthy();
    for (const cause of ['disabled_plugins', 'enabled_false', 'config_invalid'] as const) {
      cleanup();
      render(<RequiredPluginCard plugin={plugin({ cause })} />);
      expect(screen.queryByText(/Enable MusicBrainz/)).toBeNull();
      expect(screen.getByText(/the note above describes in Settings › config\.yaml/)).toBeTruthy();
    }
  });

  it('adds a restart hint when musicbrainz is listed but not loaded', () => {
    render(<RequiredPluginCard plugin={plugin({ cause: 'listed_not_loaded' })} />);
    expect(screen.getByText(/Restart needed/)).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('does not repeat the note for a healthy plugin', () => {
    render(<RequiredPluginCard plugin={plugin({ healthy: true, loaded: true, enabled: true, note: 'Ready' })} />);
    expect(screen.queryByText('Ready', { selector: 'p' })).toBeNull();
  });
});

// QA N5: setup completes without musicbrainz; the backend's warning must be seen,
// not flashed before the redirect.
describe('setup complete notice', () => {
  const warning = { id: 'musicbrainz_not_loaded', severity: 'warning',
    message: "Setup is complete, but MusicBrainz isn't loaded: matching and import won't find candidates until it is fixed." };

  it('shows the warning and waits for the user instead of redirecting', () => {
    render(<SetupCompleteNotice warnings={[warning]} />);
    expect(screen.getByRole('alert').textContent).toContain(warning.message);
    expect(screen.getByRole('link', { name: /Continue/ })).toBeTruthy();
    expect(screen.queryByText(/Redirecting/)).toBeNull();
  });

  it('redirects as before when there is no warning', () => {
    render(<SetupCompleteNotice warnings={[]} />);
    expect(screen.getByText(/Redirecting/)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

// #892 review 4: Finish creates the admin, saves env, then completes. If a later step fails, a
// retry must resume there: creating the admin again answers 409 and dead-ends the wizard.
describe('finishSetupSteps', () => {
  it('resumes after a failed completion without creating the admin again', async () => {
    const progress = { adminCreated: false, envSaved: false };
    const createAdmin = vi.fn().mockResolvedValue({ ok: true });
    const saveEnv = vi.fn().mockResolvedValue({ ok: true });
    const complete = vi.fn()
      .mockRejectedValueOnce(new Error('Beets plugin health could not be checked'))
      .mockResolvedValueOnce({ ok: true, warnings: [] });
    const steps = { createAdmin, saveEnv, complete };

    await expect(finishSetupSteps(progress, steps)).rejects.toThrow(/could not be checked/);
    expect(progress).toEqual({ adminCreated: true, envSaved: true });

    await expect(finishSetupSteps(progress, steps)).resolves.toEqual({ ok: true, warnings: [] });
    expect(createAdmin).toHaveBeenCalledTimes(1);
    expect(saveEnv).toHaveBeenCalledTimes(1);
    expect(complete).toHaveBeenCalledTimes(2);
  });

  it('retries the env save when that was the step that failed', async () => {
    const progress = { adminCreated: false, envSaved: false };
    const createAdmin = vi.fn().mockResolvedValue({ ok: true });
    const saveEnv = vi.fn().mockRejectedValueOnce(new Error('env')).mockResolvedValueOnce({ ok: true });
    const complete = vi.fn().mockResolvedValue({ ok: true });
    await expect(finishSetupSteps(progress, { createAdmin, saveEnv, complete })).rejects.toThrow('env');
    await finishSetupSteps(progress, { createAdmin, saveEnv, complete });
    expect(createAdmin).toHaveBeenCalledTimes(1);
    expect(saveEnv).toHaveBeenCalledTimes(2);
    expect(complete).toHaveBeenCalledTimes(1);
  });

  it('a refused admin creation stops before anything else', async () => {
    const progress = { adminCreated: false, envSaved: false };
    const createAdmin = vi.fn().mockResolvedValue({ ok: false, error: 'weak password' });
    const saveEnv = vi.fn();
    const complete = vi.fn();
    await expect(finishSetupSteps(progress, { createAdmin, saveEnv, complete })).rejects.toThrow('weak password');
    expect(progress.adminCreated).toBe(false);
    expect(saveEnv).not.toHaveBeenCalled();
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
