// Settings follow-ups from the audit-2 render:
// 1. Preferred formats are listed in their saved try-order (ticked first), Up/Down moves the row,
//    focus stays on a still-enabled control of the moved row, and the order is announced.
// 2. Configuration Overview keeps table semantics while its rows stack into cards below sm.
// 3. Plugins: not installed / installed-but-disabled are neutral; only an enabled plugin that
//    cannot run is shown as a failure.
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Config, { orderedMusicFormats } from '../src/views/Config';
import { ConfigOverview } from '../src/features/system/ConfigOverview';
import { pluginAvailability } from '../src/features/plugins/PluginsPanel';
import { getConfigOverview, getMusicFormatPreferences } from '../src/api/client';

vi.mock('../src/api/client', () => ({
  getStats: vi.fn(() => new Promise(() => {})),
  getMbidStatus: vi.fn(() => new Promise(() => {})),
  getMusicFormatPreferences: vi.fn(),
  getMusicFormatReplacementStatuses: vi.fn().mockResolvedValue({ ok: true, tracks: [] }),
  saveMusicFormatPreferences: vi.fn(),
  startMusicFormatScan: vi.fn(),
  startMusicFormatReplacement: vi.fn(),
  getConfigOverview: vi.fn(),
  apiErrorBody: vi.fn(() => null),
}));
vi.mock('../src/features/plugins/PluginsPanel', async (importActual) => ({
  ...(await importActual<typeof import('../src/features/plugins/PluginsPanel')>()),
  PluginsPanel: () => null,
}));
vi.mock('../src/features/system/ConfigYamlEditor', () => ({ ConfigYamlEditor: () => null }));
vi.mock('../src/features/system/AccountSection', () => ({ AccountSection: () => null }));
vi.mock('../src/features/system/SecuritySection', () => ({ SecuritySection: () => null }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const rowLabels = (list: HTMLElement) => within(list).getAllByRole('listitem').map((li) => li.querySelector('label')?.textContent?.trim());

describe('Preferred formats order', () => {
  it('orders ticked formats by their saved rank, then the unticked ones', () => {
    expect(orderedMusicFormats(['flac', 'alac', 'mp3']).map((f) => f.key).slice(0, 4)).toEqual(['flac', 'alac', 'mp3', 'aac']);
  });

  it('moves the row with Up, keeps focus on its enabled control, and announces the order', async () => {
    vi.mocked(getMusicFormatPreferences).mockResolvedValue({
      ok: true, revision: 'r1',
      preferences: { preferred_formats: ['flac', 'alac', 'mp3'], allowed_layouts: {}, replacement_fallback: {} },
    } as never);
    vi.mocked(getConfigOverview).mockReturnValue(new Promise(() => {}));
    render(<Config />);
    const status = await screen.findByText(/^Current order:/);
    const list = status.parentElement!.querySelector('ul')!;
    expect(rowLabels(list).slice(0, 3)).toEqual(['FLAC', 'ALAC', 'MP3']);
    expect(status.getAttribute('role')).toBe('status');

    fireEvent.click(screen.getByRole('button', { name: 'Move ALAC up' }));
    await waitFor(() => expect(rowLabels(list).slice(0, 3)).toEqual(['ALAC', 'FLAC', 'MP3']));
    expect(status.textContent).toContain('ALAC → FLAC → MP3');
    // ALAC is now first, so its Up is disabled: focus lands on its Down, not on the page.
    await waitFor(() => expect(document.activeElement?.getAttribute('aria-label')).toBe('Move ALAC down'));
  });
});

describe('Configuration Overview on phones', () => {
  it('keeps explicit table roles and labels every stacked cell', async () => {
    vi.mocked(getConfigOverview).mockResolvedValue({ ok: true, settings: [{
      name: 'LIDARR_API_KEY', section: 'Acquisition', layer: 'deployment', source: 'environment', apply: 'restart',
      restart_required: true, operator: false, secret: true, configured: true, missing: false, value: null,
    }] });
    render(<ConfigOverview />);
    const row = await screen.findByTestId('config-row-LIDARR_API_KEY');
    expect(screen.getByRole('table', { name: 'Configuration overview' })).toBeTruthy();
    expect(row.getAttribute('role')).toBe('row');
    expect(within(row).getByRole('rowheader').textContent).toContain('LIDARR_API_KEY');
    const cells = within(row).getAllByRole('cell');
    // Each cell carries its own visual label for the stacked layout, hidden from assistive tech
    // (the column headers already name the cells).
    expect(cells.map((c) => c.querySelector('[aria-hidden="true"]')?.textContent)).toEqual(['Source', 'Layer', 'Value', 'Change']);
    // Stacked order: Value, then Change, then Source and Layer.
    expect(cells.map((c) => (c.className.match(/max-sm:order-(\d)/) ?? [])[1])).toEqual(['4', '5', '2', '3']);
  });
});

describe('Plugin availability', () => {
  it('treats not installed and disabled as choices, and only an enabled plugin that cannot run as a failure', () => {
    expect(pluginAvailability({ installed: true, enabled: true, runnable: true })).toBeNull();
    expect(pluginAvailability({ installed: false, enabled: false, runnable: false })).toBe('not_installed');
    expect(pluginAvailability({ installed: true, enabled: false, runnable: false })).toBe('disabled');
    expect(pluginAvailability({ installed: true, enabled: true, runnable: false })).toBe('failed');
  });
});
