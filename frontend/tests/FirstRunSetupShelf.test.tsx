import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

// First-Run Setup was brought into the Record-shelf design system (impeccable polish):
// display-serif titles, flat panels (no elevation), the restored keyboard focus ring, and
// real ellipses on the engine-verification transient strings. These source-level guards keep
// the surface from regressing to the old graphite/zinc, shadowed, outline-none look.
const setup = readFileSync(
  resolve(__dirname, '../src/components/FirstRunSetup.tsx'),
  'utf8',
);

describe('first-run setup: record shelf', () => {
  it('restores the keyboard focus ring (no outline-none suppressing the global 2px brass ring)', () => {
    expect(setup).not.toMatch(/\boutline-none\b/);
  });

  it('titles are the display serif, never heavy sans on pure white', () => {
    // Every wizard h1/h2 uses the display serif; the old sans weights are gone.
    for (const heading of setup.matchAll(/<h(1|2)[^>]*className="([^"]*)"/g)) {
      expect(heading[2]).toContain('font-display');
    }
    expect(setup).not.toMatch(/font-black/);
    expect(setup).not.toMatch(/text-white/);
  });

  it('panels are flat (Flat Shelf Rule): no shadow, blur or drop-shadow', () => {
    expect(setup).not.toMatch(/shadow-(2xl|md|lg|inner|sm)\b/);
    expect(setup).not.toMatch(/backdrop-blur/);
    expect(setup).not.toMatch(/drop-shadow/);
  });

  it('engine-verification transient strings use the real ellipsis, not ASCII ...', () => {
    for (const label of ['Checking', 'Testing', 'Finishing Setup', 'Redirecting to library dashboard']) {
      expect(setup).not.toContain(`${label}...`);
    }
    expect(setup).toContain('Checking…');
    expect(setup).toContain('Testing…');
  });

  // Accessibility: every form field must have an associated label (the #859 follow-up).
  // The optional inputs (AcoustID, AI key/base-url/model, Plex url/token) previously had
  // a bare <label> with no htmlFor, so a screen reader / browser reported "no label
  // associated with a form field". Each <input> now carries an id matched by a <label htmlFor>.
  it('every input carries an id with a matching htmlFor label', () => {
    const inputIds = [...setup.matchAll(/<input\b[^>]*?\bid="([^"]+)"/g)].map((m) => m[1]);
    // The bare password field has no id but is wrapped in a labelled control; count
    // only the fields the setup renders as <input id=...> and assert each is labelled.
    const inputCount = (setup.match(/<input\b/g) ?? []).length;
    expect(inputIds.length).toBe(inputCount); // no input left without an id
    for (const id of inputIds) {
      expect(setup).toMatch(new RegExp(`<label\\b[^>]*?\\bhtmlFor="${id}"`));
    }
    for (const id of [
      'setup-acoustid-key',
      'setup-ai-key',
      'setup-ai-base-url',
      'setup-ai-model',
      'setup-plex-url',
      'setup-plex-token',
    ]) {
      expect(inputIds).toContain(id);
    }
  });
});
