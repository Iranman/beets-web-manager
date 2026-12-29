import { readdirSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { coverOpacity } from '../src/components/CoverFlow';

// The private record archive: a near-black room, text well above AA on every surface, a floorboard
// header, the archive backdrop as one decorative fixed layer, and genuine covers shown as they are.
const css = readFileSync(resolve(__dirname, '../src/styles.css'), 'utf8');
const token = (name: string) => css.match(new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6})`))?.[1] ?? '';
const lin = (v: number) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
const lum = (hex: string) => {
  const [r, g, b] = [1, 3, 5].map((i) => lin(parseInt(hex.slice(i, i + 2), 16) / 255));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const lstar = (hex: string) => { const y = lum(hex); return y > 0.008856 ? 116 * Math.cbrt(y) - 16 : 903.3 * y; };
const contrast = (a: string, b: string) => { const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x); return (hi + 0.05) / (lo + 0.05); };

describe('record store archive', () => {
  it('keeps the room near black, every surface step lighter than the one below it', () => {
    expect(lstar(token('bw-bg'))).toBeLessThanOrEqual(10);
    const steps = ['bw-bg', 'bw-surface', 'bw-surface-2', 'bw-surface-3'].map((name) => lstar(token(name)));
    steps.slice(1).forEach((value, i) => expect(value).toBeGreaterThan(steps[i]));
  });

  it('keeps body text at least 7:1 on the room, its surfaces, the wall and the ops panels', () => {
    for (const surface of ['bw-bg', 'bw-surface', 'bw-surface-2', 'bw-surface-3', 'rs-wall', 'ops-wood'].map(token)) {
      expect(contrast(token('bw-text'), surface)).toBeGreaterThanOrEqual(7);
      expect(contrast(token('color-zinc-300'), surface)).toBeGreaterThanOrEqual(7);
    }
  });

  it('keeps muted and state text at least 4.5:1 on every surface', () => {
    const surfaces = ['bw-bg', 'bw-surface', 'bw-surface-2', 'bw-surface-3'].map(token);
    for (const text of ['color-zinc-400', 'bw-muted', 'bw-muted-2', 'color-muted', 'color-danger-text', 'color-warning', 'color-info', 'color-success', 'color-brass-300']) {
      for (const surface of surfaces) expect(contrast(token(text), surface), text).toBeGreaterThanOrEqual(4.5);
    }
  });

  it('keeps every raw Tailwind hue used as text at least 4.5:1 on every surface', () => {
    const tw = readFileSync(resolve(__dirname, '../node_modules/tailwindcss/theme.css'), 'utf8');
    const toHex = (L: number, C: number, h: number) => {
      const a = C * Math.cos((h * Math.PI) / 180), b = C * Math.sin((h * Math.PI) / 180);
      const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3;
      const m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3;
      const s = (L - 0.0894841775 * a - 1.291485548 * b) ** 3;
      const rgb = [4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
        -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
        -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s];
      return '#' + rgb.map((v) => {
        const c = Math.min(1, Math.max(0, v));
        return Math.round((c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055) * 255).toString(16).padStart(2, '0');
      }).join('');
    };
    const value = (name: string) => {
      const own = token(`color-${name}`);
      if (own) return own;
      const m = tw.match(new RegExp(`--color-${name}: oklch\\(([\\d.]+)% ([\\d.]+) ([\\d.]+)\\)`));
      return m ? toHex(Number(m[1]) / 100, Number(m[2]), Number(m[3])) : '';
    };
    const files = readdirSync(resolve(__dirname, '../src'), { recursive: true, encoding: 'utf8' })
      .filter((f) => /\.tsx?$/.test(f));
    // Tailwind's own state hues (the brand scales, brass/graphite/zinc, are covered by the token tests).
    const hues = /\btext-((?:red|rose|amber|emerald|sky|green|yellow|orange|blue|cyan|teal|lime|pink|purple|violet|indigo|fuchsia)-\d{2,3})(?:\/(\d{1,3}))?(?![\w-])/g;
    const used = new Set<string>();
    for (const f of files) {
      for (const m of readFileSync(resolve(__dirname, '../src', f), 'utf8').matchAll(hues)) used.add(m[2] ? `${m[1]}/${m[2]}` : m[1]);
    }
    const surfaces = ['bw-bg', 'bw-surface', 'bw-surface-2', 'bw-surface-3'].map(token);
    // An opacity modifier (text-emerald-400/90) is measured as the colour composited over each surface.
    const over = (fg: string, bg: string, alpha: number) => '#' + [1, 3, 5].map((i) => Math.round(
      parseInt(fg.slice(i, i + 2), 16) * alpha + parseInt(bg.slice(i, i + 2), 16) * (1 - alpha),
    ).toString(16).padStart(2, '0')).join('');
    const failures: string[] = [];
    for (const name of used) {
      const [base, pct] = name.split('/');
      const hex = value(base);
      expect(hex, name).not.toBe('');
      const alpha = pct ? Number(pct) / 100 : 1;
      const worst = Math.min(...surfaces.map((s) => contrast(over(hex, s, alpha), s)));
      if (worst < 4.5) failures.push(`text-${name} ${hex} ${worst.toFixed(2)}:1`);
    }
    expect(used.size).toBeGreaterThan(10);
    expect(failures).toEqual([]);
  });

  it('keeps the lightened text hues out of fills, so status dots stay saturated', () => {
    const lightened = [...css.matchAll(/--color-((?:red|rose|emerald|sky)-\d00): #/g)].map((m) => m[1]);
    expect(lightened.length).toBeGreaterThan(0);
    const fill = new RegExp(`\\b(?:bg|border|ring|outline|fill|stroke|from|via|to|shadow|decoration)-(?:${lightened.join('|')})\\b`);
    const files = readdirSync(resolve(__dirname, '../src'), { recursive: true, encoding: 'utf8' })
      .filter((f) => /\.tsx?$/.test(f));
    const hits = files.filter((f) => fill.test(readFileSync(resolve(__dirname, '../src', f), 'utf8')));
    expect(hits).toEqual([]);
  });

  it('lays the floorboards in the header only and the archive as one fixed decorative layer', () => {
    expect(css).toMatch(/\.shop-fascia \{[^}]*var\(--rs-floorboards\)[^}]*\}/);
    expect(css.match(/var\(--rs-floorboards\)/g)).toHaveLength(1);
    const room = css.match(/\.archive-room::before \{[^}]*\}/)![0];
    expect(room).toMatch(/position: fixed/);
    expect(room).toMatch(/pointer-events: none/);
    expect(room).toMatch(/var\(--rs-archive\)/);
    // Outside the Library a near-black band hides the shelved records behind the content.
    expect(css).toMatch(/\.archive-room:not\(\[data-room="library"\]\)::after \{[^}]*var\(--bw-bg\)/);
  });

  it('prints no generated paper grain over any jacket: the placeholder carries its own paper', () => {
    expect(css).not.toMatch(/\.sleeve-face::after/);
  });

  it('shows the archive backdrop at full strength where there is margin, and not at all where there is none', () => {
    expect(css).toMatch(/@media \(min-width: 100rem\) \{\s*\.archive-room::before \{/);
    expect(css.match(/\.archive-room::before \{[^}]*\}/)![0]).not.toMatch(/opacity/);
    expect(css).not.toMatch(/\.archive-room::before \{\s*opacity/);
  });

  it('shows visible Cover Flow neighbours at full strength', () => {
    expect(coverOpacity(0, 3)).toBe(1);
    expect(coverOpacity(1, 3)).toBe(1);
    expect(coverOpacity(3, 3)).toBe(1);
    expect(coverOpacity(4, 3)).toBe(0);
  });
});
