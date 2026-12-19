import { describe, expect, it } from 'vitest';
import { downloadsRootProblem } from '../src/lib/hooks';

// #293 F1: useDownloadsRoot now surfaces the server's `downloads.ok`, and
// downloadsRootProblem warns when a path is configured but not usable
// (e.g. DOWNLOADS_ROOT not mounted) instead of staying silent and letting
// Intake/Dedup prefill a path that yields a confusing empty scan.

const base = { root: '', ok: undefined as boolean | undefined, loading: false, error: null as string | null };

describe('downloadsRootProblem', () => {
  it('is silent while loading', () => {
    expect(downloadsRootProblem({ ...base, loading: true, error: 'x' })).toBe('');
    expect(downloadsRootProblem({ ...base, loading: true, root: '/downloads', ok: false })).toBe('');
  });

  it('warns about a missing root with no error', () => {
    const msg = downloadsRootProblem({ ...base, root: '' });
    expect(msg).toContain('no downloads folder');
  });

  it('warns about a load error when there is no root', () => {
    const msg = downloadsRootProblem({ ...base, root: '', error: 'boom' });
    expect(msg).toContain('Could not load');
    expect(msg).toContain('boom');
  });

  it('is silent when a root is present and usable (ok true)', () => {
    expect(downloadsRootProblem({ ...base, root: '/downloads', ok: true })).toBe('');
  });

  it('is silent when usability is unknown (ok undefined) — never warns on unknown', () => {
    expect(downloadsRootProblem({ ...base, root: '/downloads', ok: undefined })).toBe('');
  });

  it('warns when a root is configured but the server reports it unusable (ok false)', () => {
    const msg = downloadsRootProblem({ ...base, root: '/downloads', ok: false });
    expect(msg).toContain('/downloads');
    expect(msg).toContain('not usable');
    expect(msg).toContain('not be mounted');
  });
});
