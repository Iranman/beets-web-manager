import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Config from '../src/views/Config';
import { getMusicFormatPreferences } from '../src/api/client';

// Impeccable-polish regression guard: the Settings surface uses the real glyphs
// "…" and "→" (not ASCII "..." / "->"), matching the convention #853 set on Jobs.
// Display copy only; a tautological assertion against the old ASCII literal would
// pass forever (the lesson from #853's QA follow-up), so assert the rendered glyph.
vi.mock('../src/api/client', () => ({
  getStats: vi.fn(() => new Promise(() => {})),
  getMbidStatus: vi.fn(() => new Promise(() => {})),
  getMusicFormatPreferences: vi.fn(),
  getMusicFormatReplacementStatuses: vi.fn().mockResolvedValue({ ok: true, tracks: [] }),
  saveMusicFormatPreferences: vi.fn(),
  startMusicFormatScan: vi.fn(),
  startMusicFormatReplacement: vi.fn(),
  apiErrorBody: vi.fn(() => null),
}));
vi.mock('../src/features/plugins/PluginsPanel', () => ({ PluginsPanel: () => null }));
vi.mock('../src/features/system/ConfigYamlEditor', () => ({ ConfigYamlEditor: () => null }));
vi.mock('../src/features/system/ConfigOverview', () => ({ ConfigOverview: () => null }));
vi.mock('../src/features/system/AccountSection', () => ({ AccountSection: () => null }));
vi.mock('../src/features/system/SecuritySection', () => ({ SecuritySection: () => null }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('Settings transient-string glyphs (impeccable polish)', () => {
  it('renders the preferred-format order with a real arrow, not ASCII ->', async () => {
    vi.mocked(getMusicFormatPreferences).mockResolvedValue({
      ok: true,
      revision: 'r1',
      preferences: { preferred_formats: ['flac', 'mp3'], allowed_layouts: {}, replacement_fallback: {} },
    } as never);
    render(<Config />);

    const order = await screen.findByText(/^Current order:/);
    expect(order.textContent).toContain('FLAC → MP3');
    expect(order.textContent).not.toContain('->');
  });
});
