import { createHash } from 'node:crypto';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { relative, resolve, sep } from 'node:path';
import { describe, expect, it } from 'vitest';

// The owner's artwork ships as supplied, or derived by crop / uniform resize / seamless re-cut / WebP
// encode only, and every shipped file is listed with its provenance (README, DESIGN.md "Owner artwork only").
const dir = resolve(__dirname, '../public/assets/record-store');
const readme = readFileSync(resolve(dir, 'README.md'), 'utf8');
const sha = (path: string) => createHash('sha256').update(readFileSync(path)).digest('hex');
// Every shipped file, with its path under the folder (the artwork placeholders sit in placeholders/).
const shipped = (readdirSync(dir, { recursive: true, withFileTypes: true }) as import('node:fs').Dirent[])
  .filter((entry) => entry.isFile())
  .map((entry) => relative(dir, resolve(entry.parentPath, entry.name)).split(sep).join('/'));
// | `file` | WxH | bytes | `sha` | `source sha` | derivation | used for |
const rows = new Map(
  [...readme.matchAll(/^\| `([^`]+\.webp)` \| [^|]+ \| (\d+) \| `([0-9a-f]{64})` \| `([0-9a-f]{64})` \| ([^|]+) \|/gm)]
    .map(([, file, bytes, own, source, derivation]) => [file, { bytes: Number(bytes), own, source, derivation: derivation.trim() }]),
);
const ALLOWED_STEPS = new Set(['crop', 'resize', 'seamless re-cut', 'webp encode']);

describe('record store assets', () => {
  it('lists every shipped image with its sha256, size and source', () => {
    const files = shipped.filter((name) => name.endsWith('.webp'));
    expect(files.length).toBe(13);
    expect([...rows.keys()].sort()).toEqual([...files].sort());
    for (const name of files) {
      const row = rows.get(name)!;
      expect(sha(resolve(dir, name)), name).toBe(row.own);
      expect(readFileSync(resolve(dir, name)).length, name).toBe(row.bytes);
    }
  });

  it('ships each file as supplied, or derived by crop, resize, seamless re-cut or encoding only', () => {
    for (const [name, row] of rows) {
      if (row.derivation === 'as supplied') {
        expect(row.own, `${name} is listed as supplied but differs from its source`).toBe(row.source);
        continue;
      }
      expect(row.own, `${name} is derived but lists itself as its source`).not.toBe(row.source);
      for (const step of row.derivation.toLowerCase().split('+').map((s) => s.trim())) {
        expect(ALLOWED_STEPS.has(step), `${name}: "${step}" is not an allowed derivation`).toBe(true);
      }
    }
  });

  // With the owner's git-ignored design packages present (the maintainer's checkout), every file listed
  // "as supplied" must be byte for byte one of the supplied files. CI has no packages, so this is local only.
  const designDir = process.env.BWM_DESIGN_DIR ?? resolve(__dirname, '../../docs/design');
  it.skipIf(!existsSync(designDir))('matches the supplied design packages byte for byte', () => {
    const supplied = new Set(
      (readdirSync(designDir, { recursive: true, withFileTypes: true }) as import('node:fs').Dirent[])
        .filter((entry) => entry.isFile() && entry.name.endsWith('.webp'))
        .map((entry) => sha(resolve(entry.parentPath, entry.name))),
    );
    for (const [name, row] of rows) {
      if (row.derivation === 'as supplied') expect(supplied.has(row.own), name).toBe(true);
    }
  });

  it('ships no reference mockups or kit sources', () => {
    expect(shipped.every((name) => name.endsWith('.webp') || name === 'README.md')).toBe(true);
  });
});
