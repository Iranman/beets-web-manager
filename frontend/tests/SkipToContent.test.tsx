import { cleanup, render, screen } from '@testing-library/react';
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
