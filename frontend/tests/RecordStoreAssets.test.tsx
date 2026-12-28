import { createHash } from 'node:crypto';
import { readdirSync, readFileSync } from 'node:fs';
import { relative, resolve, sep } from 'node:path';
import { describe, expect, it } from 'vitest';

// The record-store kit ships unmodified, and every shipped file is listed with its provenance.
const dir = resolve(__dirname, '../public/assets/record-store');
const readme = readFileSync(resolve(dir, 'README.md'), 'utf8');
// Every shipped file, with its path under the folder (the artwork placeholders sit in placeholders/).
const shipped = (readdirSync(dir, { recursive: true, withFileTypes: true }) as import('node:fs').Dirent[])
  .filter((entry) => entry.isFile())
  .map((entry) => relative(dir, resolve(entry.parentPath, entry.name)).split(sep).join('/'));

describe('record store assets', () => {
  it('ships each kit image byte for byte as listed in the provenance table', () => {
    const files = shipped.filter((name) => name.endsWith('.webp'));
    expect(files.length).toBe(13);
    for (const name of files) {
      const sha = createHash('sha256').update(readFileSync(resolve(dir, name))).digest('hex');
      expect(readme).toContain(`\`${name}\``);
      expect(readme).toContain(sha);
    }
  });

  it('ships no reference mockups or kit sources', () => {
    expect(shipped.every((name) => name.endsWith('.webp') || name === 'README.md')).toBe(true);
  });
});
