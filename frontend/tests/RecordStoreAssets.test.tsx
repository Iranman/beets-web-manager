import { createHash } from 'node:crypto';
import { readdirSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

// The record-store kit ships unmodified, and every shipped file is listed with its provenance.
const dir = resolve(__dirname, '../public/assets/record-store');
const readme = readFileSync(resolve(dir, 'README.md'), 'utf8');

describe('record store assets', () => {
  it('ships each kit image byte for byte as listed in the provenance table', () => {
    const files = readdirSync(dir).filter((name) => name.endsWith('.webp'));
    expect(files.length).toBe(7);
    for (const name of files) {
      const sha = createHash('sha256').update(readFileSync(resolve(dir, name))).digest('hex');
      expect(readme).toContain(`\`${name}\``);
      expect(readme).toContain(sha);
    }
  });

  it('ships no reference mockups or kit sources', () => {
    expect(readdirSync(dir).every((name) => name.endsWith('.webp') || name === 'README.md')).toBe(true);
  });
});
