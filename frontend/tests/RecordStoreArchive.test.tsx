import { readdirSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import sharp from 'sharp';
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

  it('lights the header only from the sign: the floorboards carry no wash, the room no warm light', () => {
    const fascia = css.match(/\.shop-fascia \{[^}]*\}/)![0];
    expect(fascia).not.toMatch(/gradient/);
    const body = css.match(/\nbody \{[^}]*\}/)![0];
    expect(body).not.toMatch(/rgba\(226, 178, 92/);
    // No panel carries the old brass "room light" wash, and the panels are satin (no top sheen).
    expect(css).not.toMatch(/linear-gradient\(180deg, rgba\(226, 178, 92, 0\.(?:1|08)\), transparent/);
    expect(css).toMatch(/--ops-sheen: transparent;/);
  });

  it('lights the open crate with one lamp, and leaves the A-Z crates unlit', () => {
    expect(css.match(/\.divider-bins::before \{[^}]*\}/)![0]).toMatch(/filter: blur\([^)]+\)[\s\S]*mix-blend-mode: soft-light/);
    expect(css).not.toMatch(/\.crate-bins?::(?:before|after)/);
  });

  it('builds the crates from dark wood, with the letter and the count clear on it', async () => {
    const { data, info } = await sharp(resolve(__dirname, '../public/assets/record-store/alphabet-crate.webp'))
      .raw().ensureAlpha().toBuffer({ resolveWithObject: true });
    const region = (x0: number, y0: number, x1: number, y1: number) => {
      const lums: number[] = [];
      for (let y = Math.round(y0 * info.height); y < y1 * info.height; y += 1) {
        for (let x = Math.round(x0 * info.width); x < x1 * info.width; x += 1) {
          const i = (y * info.width + x) * 4;
          if (data[i + 3] < 250) continue;
          lums.push(0.2126 * lin(data[i] / 255) + 0.7152 * lin(data[i + 1] / 255) + 0.0722 * lin(data[i + 2] / 255));
        }
      }
      return lums.sort((a, b) => a - b);
    };
    const at = (l: number[], q: number) => l[Math.floor(q * (l.length - 1))];
    const ratio = (a: number, b: number) => (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    const toL = (y: number) => (y > 0.008856 ? 116 * Math.cbrt(y) - 16 : 903.3 * y);
    // The front plank (where the count is printed, CSS centre 50% / 82%): genuinely dark wood.
    const plank = region(0.08, 0.74, 0.92, 0.95);
    expect(toL(at(plank, 0.5))).toBeLessThanOrEqual(18);
    // The count's cream on the plank's lightest tenth, and the ink letter on the card's darkest tenth.
    expect(ratio(lum('#fff0d5'), at(plank, 0.9))).toBeGreaterThanOrEqual(4.5);
    expect(ratio(lum('#2c1c11'), at(region(0.25, 0.32, 0.75, 0.62), 0.1))).toBeGreaterThanOrEqual(7);
  });

  it('never filters the wood: crate, divider and shelf states use lift, shadow and opacity only', () => {
    const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
      .filter(([, sel]) => /crate|divider|recent-wall|cf-floor|shop-fascia/.test(sel));
    expect(rules.length).toBeGreaterThan(10);
    for (const [, sel, body] of rules) expect(body, sel.trim()).not.toMatch(/filter:[^;]*(?:brightness|grayscale|sepia|saturate)\(/);
  });

  it('stands the covers on a dark wood shelf', async () => {
    const { data, info } = await sharp(resolve(__dirname, '../public/assets/record-store/walnut-shelf.webp'))
      .raw().ensureAlpha().toBuffer({ resolveWithObject: true });
    const lums: number[] = [];
    // The top face, where the covers stand (rows 16-72 of 132, clear of the rounded ends).
    for (let y = 16; y <= 72; y += 1) {
      for (let x = 60; x < info.width - 60; x += 2) {
        const i = (y * info.width + x) * 4;
        lums.push(0.2126 * lin(data[i] / 255) + 0.7152 * lin(data[i + 1] / 255) + 0.0722 * lin(data[i + 2] / 255));
      }
    }
    lums.sort((a, b) => a - b);
    const y = lums[Math.floor(lums.length / 2)];
    expect(116 * Math.cbrt(y) - 16).toBeLessThanOrEqual(16);
  });

  it('prints the paper grain on placeholder jackets only, never over a genuine cover', () => {
    expect(css).toMatch(/\.sleeve-face:not\(:has\(\.art-ph\)\)::after \{\s*content: none;\s*\}/);
  });

  it('shows visible Cover Flow neighbours at full strength', () => {
    expect(coverOpacity(0, 3)).toBe(1);
    expect(coverOpacity(1, 3)).toBe(1);
    expect(coverOpacity(3, 3)).toBe(1);
    expect(coverOpacity(4, 3)).toBe(0);
  });
});
