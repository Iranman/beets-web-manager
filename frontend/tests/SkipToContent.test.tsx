import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router';
import Shell from '../src/components/layout/Shell';

// Bypass Blocks (WCAG 2.4.1): a keyboard user must be able to skip the header's
// nav, job badges and System menu straight to the page's main content.
afterEach(cleanup);

vi.mock('../src/lib/hooks', () => ({
  useGlobalJobs: () => ({ running: 0, failed: 0, refresh: () => {} }),
  useEngineProbe: () => false,
}));
vi.mock('../src/api/client', () => ({
  getHealth: vi.fn(),
  logout: vi.fn(),
  restartApp: vi.fn(),
}));

function renderShell() {
  return render(
    <MemoryRouter initialEntries={['/library']}>
      <Routes>
        <Route element={<Shell username="admin" />}>
          <Route path="*" element={<div>PAGE</div>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

describe('skip-to-content link', () => {
  it('offers a skip link that targets the main landmark', () => {
    const { container } = renderShell();
    const link = screen.getByRole('link', { name: 'Skip to content' });
    expect(link.getAttribute('href')).toBe('#main-content');

    const main = container.querySelector('main');
    expect(main?.id).toBe('main-content');
    // Focusable as an anchor target, but kept out of the tab sequence.
    expect(main?.getAttribute('tabindex')).toBe('-1');
  });

  it('offsets the skip target below the sticky header so the content top is not clipped', () => {
    const { container } = renderShell();
    // scroll-margin-top == the sticky header height: when the browser scrolls #main-content into
    // view on skip, its top clears the sticky header instead of hiding under it.
    const main = container.querySelector('main');
    expect(main?.className).toContain('scroll-mt-[var(--bw-header-h)]');
  });
});

describe('SPA focus reset on route change (WCAG 2.4.3)', () => {
  it('moves focus to the main landmark after a client-side navigation', async () => {
    const { container } = renderShell();
    const main = container.querySelector('main');
    // Initial render must not steal focus to main (unobtrusive first load).
    expect(document.activeElement).not.toBe(main);

    // Navigate via the primary nav; the pathname change must land focus on main.
    screen.getByRole('link', { name: /^Workbench/ }).click();
    await waitFor(() => expect(document.activeElement).toBe(main));
  });

  it('is the first focusable element on the page, ahead of the nav and System menu', () => {
    const { container } = renderShell();
    const link = screen.getByRole('link', { name: 'Skip to content' });
    const firstTabbable = container.querySelector('a, button, [href], input, select, textarea, [tabindex]');
    expect(firstTabbable).toBe(link);
    // It sits before the primary navigation in document order.
    const nav = screen.getByRole('navigation', { name: 'Primary' });
    expect(link.compareDocumentPosition(nav) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
