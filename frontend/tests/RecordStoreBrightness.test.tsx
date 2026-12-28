import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { coverOpacity } from '../src/components/CoverFlow';

// A lit record store, not one after closing: the room is a warm mid walnut, text stays well above AA,
// nothing darkens the page edges, and the covers show at full strength.
const css = readFileSync(resolve(__dirname, '../src/styles.css'), 'utf8');
const token = (name: string) => css.match(new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6})`))?.[1] ?? '';
const lin = (v: number) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
const lum = (hex: string) => {
  const [r, g, b] = [1, 3, 5].map((i) => lin(parseInt(hex.slice(i, i + 2), 16) / 255));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const lstar = (hex: string) => { const y = lum(hex); return y > 0.008856 ? 116 * Math.cbrt(y) - 16 : 903.3 * y; };
const contrast = (a: string, b: string) => { const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x); return (hi + 0.05) / (lo + 0.05); };

describe('record store brightness', () => {
  it('lights the room: L* 18-25, every surface step lighter than the one below it', () => {
    const room = token('bw-bg');
    expect(lstar(room)).toBeGreaterThanOrEqual(18);
    expect(lstar(room)).toBeLessThanOrEqual(25);
    const steps = ['bw-bg', 'bw-surface', 'bw-surface-2', 'bw-surface-3'].map((name) => lstar(token(name)));
    steps.slice(1).forEach((value, i) => expect(value).toBeGreaterThan(steps[i]));
    expect(lstar(token('rs-wall'))).toBeGreaterThanOrEqual(18);
    expect(lstar(token('ops-wood'))).toBeGreaterThanOrEqual(18);
  });

  it('keeps body text at least 7:1 on the room and its first surface, the wall and the ops panels', () => {
    for (const surface of ['bw-bg', 'bw-surface', 'rs-wall', 'ops-wood'].map(token)) {
      expect(contrast(token('bw-text'), surface)).toBeGreaterThanOrEqual(7);
      expect(contrast(token('color-zinc-300'), surface)).toBeGreaterThanOrEqual(7);
    }
  });

  it('keeps muted and state text at least 4.5:1 on every surface', () => {
    const surfaces = ['bw-bg', 'bw-surface', 'bw-surface-2', 'bw-surface-3'].map(token);
    for (const text of ['color-zinc-400', 'bw-muted', 'bw-muted-2', 'color-danger-text', 'color-warning', 'color-info', 'color-success']) {
      for (const surface of surfaces) expect(contrast(token(text), surface)).toBeGreaterThanOrEqual(4.5);
    }
  });

  it('puts no vignette over the room and shows the header in the kit walnut, with no overlay', () => {
    const body = css.match(/\nbody \{[^}]*\}/)![0];
    expect(body).not.toMatch(/rgba\(8, 5, 3/);
    expect(css).toMatch(/\.shop-fascia \{\s*background: var\(--color-walnut-800\) var\(--rs-wood\) center \/ cover no-repeat;\s*\}/);
  });

  it('shows visible Cover Flow neighbours at full strength', () => {
    expect(coverOpacity(0, 3)).toBe(1);
    expect(coverOpacity(1, 3)).toBe(1);
    expect(coverOpacity(3, 3)).toBe(1);
    expect(coverOpacity(4, 3)).toBe(0);
  });
});
