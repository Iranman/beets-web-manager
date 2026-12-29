import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

// The owner's artwork is integrated, never reinterpreted (DESIGN.md "Owner artwork only"): no filter,
// blend, generated texture, wash or non-uniform stretch on any rule that paints owner art.
const css = readFileSync(resolve(__dirname, '../src/styles.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(([, sel, body]) => ({ sel: sel.trim(), body }));

// Rules that paint an owner image, by URL or by the --rs-* tokens, plus the <img> classes of the neon.
const ART = /var\(--rs-(?:crate|divider|shelf|paper|wood|floorboards|archive)\)|url\("\/assets\/record-store\//;
const ART_IMG_CLASSES = ['.neon-sign-art', '.login-sign'];
const artClasses = new Set(ART_IMG_CLASSES);
// The last compound of a selector without its pseudo-classes: ".art-ph-album .art-ph-face" -> ".art-ph-face",
// ".crate-bin:hover:not(:disabled)" -> ".crate-bin", ".divider-bin::after" stays.
const subject = (part: string) =>
  (part.trim().split(/\s+|>/).filter(Boolean).pop() ?? '').replace(/\[[^\]]*\]/g, '').replace(/(?<!:):(?!:)[a-z-]+(?:\((?:[^()]|\([^()]*\))*\))?/g, '');
for (const { sel, body } of rules) {
  // Declarations only (the :root token definitions name the files but paint nothing).
  if (!ART.test(body.replace(/--[\w-]+:[^;]*;/g, ''))) continue;
  for (const part of sel.split(',')) artClasses.add(subject(part));
}
// Every rule that styles one of those elements, in any state (":hover", ":disabled", ...).
const artRules = rules.filter(({ sel }) => sel.split(',').some((part) => artClasses.has(subject(part))));

describe('owner artwork rule', () => {
  it('finds the rules that paint owner art', () => {
    for (const cls of ['.shop-fascia', '.crate-bin', '.divider-card', '.divider-bin::after', '.recent-wall::after', '.cf-floor', '.art-ph-face', '.neon-sign-art', '.login-sign']) {
      expect(artClasses.has(cls), cls).toBe(true);
    }
    expect(artRules.length).toBeGreaterThan(20);
  });

  it('never filters owner art: depth shadows only', () => {
    for (const { sel, body } of artRules) {
      for (const [, value] of body.matchAll(/(?:^|[;\s])filter:\s*([^;]+)/g)) {
        expect(value.replace(/drop-shadow\((?:[^()]|\([^()]*\))*\)/g, '').trim(), `${sel}: filter ${value}`).toBe('');
      }
      expect(body, sel).not.toMatch(/backdrop-filter/);
    }
  });

  it('never blends owner art, except the neon interim until the transparent neon arrives (C1 / REQ-4)', () => {
    const blended = artRules.filter(({ body }) => /mix-blend-mode/.test(body)).map(({ sel }) => sel);
    expect(blended).toEqual(['.neon-sign-art']);
    expect(css.match(/mix-blend-mode:\s*([a-z-]+)/g)).toEqual(['mix-blend-mode: lighten']);
  });

  it('masks no owner art, except the neon feathered edges until the transparent neon arrives (C1 / REQ-4)', () => {
    const masked = [...new Set(artRules.filter(({ body }) => /mask-image/.test(body)).map(({ sel }) => sel))];
    expect(masked).toEqual(['.neon-sign-art']);
  });

  it('lays no generated texture, wash or gradient over owner art', () => {
    for (const { sel, body: raw } of artRules) {
      const body = raw.replace(/mask-(?:image|composite):[^;]*;/g, '');
      expect(body, sel).not.toMatch(/data:image\/svg\+xml/);
      expect(body, sel).not.toMatch(/(?:linear|radial|conic)-gradient\(/);
      // No soft inset light or vignette (an inset shadow paints over the background image). A hard
      // 0-blur inset line is a rule or a state bar, not light, so it stays.
      expect(body, sel).not.toMatch(/inset\s+-?[\d.]+[a-z]*\s+-?[\d.]+[a-z]*\s+(?:0?\.\d*[1-9]|[1-9])/);
    }
  });

  it('keeps every owner image at its own proportions: no 100% 100% and no stretched border image', () => {
    for (const { sel, body } of artRules) {
      expect(body, sel).not.toMatch(/\/\s*100% 100%|background-size:\s*100% 100%/);
      expect(body, sel).not.toMatch(/border-image:[^;]*stretch/);
    }
  });

  it('never dims owner art, except an empty crate receding as a whole (C11)', () => {
    const dimmed = artRules.filter(({ body }) => /(?:^|[;\s])opacity:\s*0?\.\d/.test(body)).map(({ sel }) => sel);
    expect(dimmed).toEqual(['.crate-bin:disabled']);
  });

  it('paints nothing over a sleeve or a placeholder jacket, and no blurred cover behind the back', () => {
    for (const sel of ['.sleeve-face::after', '.lib-sleeve::before', '.ops-counter-sleeve::before', '.ops-sleeve::before', '.flip-back::before', '.sleeve-back-art']) {
      expect(rules.some((rule) => rule.sel.split(',').some((part) => part.trim().endsWith(sel))), sel).toBe(false);
    }
  });

  it('has no generated wood, grain, card stock, sheen or room light left anywhere', () => {
    expect(css).not.toMatch(/--(?:wood-grain|ops-grain|cardstock-grain|wear-speckle|app-grain|ops-sheen)\b/);
    expect(css).not.toMatch(/rgba\(226, 178, 92/);
    // The one generated texture left is the mixtape J-card's paper tooth (playlists; not owner art).
    const svg = rules.filter(({ body }) => /var\(--paper-grain\)/.test(body)).map(({ sel }) => sel);
    expect(svg).toEqual(['.mixtape::after']);
    const body = rules.find(({ sel }) => sel === 'body')!.body;
    expect(body).not.toMatch(/background-image/);
  });

  it('keeps exactly three lamps, each plain light (alpha only, no blend) behind the art', () => {
    const lamps = ['.recent-wall-row > li::before', '.divider-bins::before', '.cf-stage::before'];
    for (const sel of lamps) {
      const rule = rules.find((r) => r.sel === sel);
      expect(rule, sel).toBeTruthy();
      expect(rule!.body, sel).toMatch(/background:\s*rgb\(\d+ \d+ \d+ \/ 0?\.\d+\)/);
      expect(rule!.body, sel).not.toMatch(/mix-blend-mode/);
    }
    // No other blurred light shape.
    const blurred = rules.filter(({ body }) => /(?:^|[;\s])filter:\s*blur\(/.test(body)).map(({ sel }) => sel).sort();
    expect(blurred).toEqual([...lamps].sort());
  });
});
