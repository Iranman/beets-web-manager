import { cleanup, render, screen } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Shell from '../src/components/layout/Shell';

// Hallmark shell redesign: the badge says what its colour means, failures stay
// visible while a job runs, the running and failed counts carry job state, and
// the System menu reads as current on the pages it holds.
afterEach(cleanup);

const jobs = vi.hoisted(() => ({ running: 0, failed: 0 }));
vi.mock('../src/lib/hooks', () => ({
  useGlobalJobs: () => ({ ...jobs, refresh: () => {} }),
  useEngineProbe: () => false,
}));
vi.mock('../src/api/client', () => ({
  getHealth: vi.fn(),
  logout: vi.fn(),
  restartApp: vi.fn(),
}));

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route element={<Shell username="admin" />}>
          <Route path="*" element={<div>PAGE</div>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

describe('Hallmark app shell', () => {
  it('below lg the Jobs tab shows a short visible label (the 72px sign takes the room); its accessible name stays whole (WB-01 Q1-D15)', () => {
    jobs.running = 0;
    jobs.failed = 0;
    renderAt('/library');
    const link = screen.getByRole('link', { name: /^Jobs & Cleanup$/ });
    const short = link.querySelector('[aria-hidden="true"]');
    expect(short?.textContent).toBe('Jobs');
    expect(short?.className).toContain('lg:hidden');
  });

  it('below lg the header running/failed text gives way to the nav (the 72px sign takes the room); the Jobs badge keeps the counts (WB-01 Q1-D15)', () => {
    jobs.running = 2;
    jobs.failed = 67;
    renderAt('/library');
    expect(screen.getByText('2 running').className).toMatch(/\bhidden\b.*\blg:inline\b/);
    expect(screen.getByText('67 failed').className).toMatch(/\bhidden\b.*\blg:inline\b/);
    expect(screen.getByRole('link', { name: /^Jobs & Cleanup\s*\(2 running\)\s*\(67 failed\)$/ })).toBeTruthy();
  });

  it('on a phone with running and failed jobs the running pill folds away (the record mark spins) so the failed badge fits the nav (WB-01 Q1-D15 residual)', () => {
    jobs.running = 2;
    jobs.failed = 67;
    renderAt('/library');
    expect(screen.getByTitle('2 running').className).toContain('max-sm:sr-only');
    expect(screen.getByTitle('67 failed').className).not.toContain('sr-only');
    expect(screen.getByRole('link', { name: /^Jobs & Cleanup\s*\(2 running\)\s*\(67 failed\)$/ })).toBeTruthy();
    expect(screen.getByRole('link', { name: /^Library$/ }).className).toMatch(/\bpx-1\.5\b.*\bsm:px-3\b/);
    cleanup();
    jobs.failed = 0;
    renderAt('/library');
    expect(screen.getByTitle('2 running').className).not.toContain('sr-only');
  });

  it('a Jobs badge count over 99 shows "99+" and keeps the exact count for screen readers (#890 QA F5)', () => {
    jobs.running = 1;
    jobs.failed = 9999;
    renderAt('/library');
    const failed = screen.getByTitle('9999 failed');
    expect(failed.querySelector('[aria-hidden="true"]')?.textContent).toBe('99+');
    // On a phone the badge sits in the tab's corner and takes no nav width.
    expect(failed.className).toMatch(/\bmax-sm:absolute\b/);
    expect(screen.getByRole('link', { name: /^Jobs & Cleanup\s*\(1 running\)\s*\(9999 failed\)$/ })).toBeTruthy();
    cleanup();
    jobs.running = 123;
    jobs.failed = 0;
    renderAt('/library');
    expect(screen.getByTitle('123 running').querySelector('[aria-hidden="true"]')?.textContent).toBe('99+');
    expect(screen.getByRole('link', { name: /^Jobs & Cleanup\s*\(123 running\)$/ })).toBeTruthy();
  });

  it('names running and failed counts on the Jobs tab and in the header status line', () => {
    jobs.running = 2;
    jobs.failed = 1;
    renderAt('/library');
    expect(screen.getByRole('link', { name: /^Jobs & Cleanup\s*\(2 running\)\s*\(1 failed\)$/ })).toBeTruthy();
    expect(screen.getByText('2 running')).toBeTruthy();
    expect(screen.getByText('1 failed')).toBeTruthy();
    // The neon sign is the approved logo, with no tonearm: the counts carry the running state.
    expect(screen.queryByTestId('record-tonearm')).toBeNull();
  });

  it('drops the badge when nothing runs', () => {
    jobs.running = 0;
    jobs.failed = 0;
    renderAt('/library');
    expect(screen.getByRole('link', { name: 'Jobs & Cleanup' })).toBeTruthy();
    expect(screen.queryByTestId('record-tonearm')).toBeNull();
  });

  it('marks the System menu button as current on a page it holds', () => {
    jobs.running = 0;
    renderAt('/config');
    expect(screen.getByRole('button', { name: 'System' }).className).toContain('border-brass-400 bg-brass-950/60');
    cleanup();
    renderAt('/library');
    expect(screen.getByRole('button', { name: 'System' }).className).toContain('border-transparent');
  });

  it('keeps the header flat and gives page titles the display serif', () => {
    const shell = readFileSync(resolve(__dirname, '../src/components/layout/Shell.tsx'), 'utf8');
    expect(shell).not.toMatch(/backdrop-blur|bg-gradient-to-r|animate-pulse/);
    const css = readFileSync(resolve(__dirname, '../src/styles.css'), 'utf8');
    expect(css).toMatch(/main h1\s*\{\s*font-family: var\(--font-display\)/);
  });
});
