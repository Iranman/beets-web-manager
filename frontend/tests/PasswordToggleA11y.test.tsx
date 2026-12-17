import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Login from '../src/views/Login';

// The password show/hide toggle on the auth surfaces (Login + FirstRunSetup) used to
// expose only the visible word "Show"/"Hide" as its accessible name, with no object and
// no toggle state. A screen-reader user heard "Show, button" with no indication of what
// it controlled or whether the password was currently visible (WCAG 4.1.2 Name/Role/Value,
// 2.4.6 Labels). The button now carries a descriptive aria-label and aria-pressed, while
// keeping the visible word (which stays contained in the name — WCAG 2.5.3 Label in Name).

vi.mock('../src/api/client', async (importActual) => ({
  ...(await importActual<typeof import('../src/api/client')>()),
  login: vi.fn(),
}));

afterEach(cleanup);

describe('Login password visibility toggle a11y', () => {
  it('names the toggle "Show password" and exposes aria-pressed, flipping on click', () => {
    render(<Login onSuccess={() => {}} />);
    const toggle = screen.getByRole('button', { name: 'Show password' });
    expect(toggle.getAttribute('aria-pressed')).toBe('false');
    expect(toggle.getAttribute('aria-controls')).toBe('login-password');
    // Visible word is contained in the accessible name (WCAG 2.5.3 Label in Name).
    expect(toggle.textContent).toBe('Show');
    // Field starts masked.
    expect((screen.getByLabelText('Password') as HTMLInputElement).type).toBe('password');

    fireEvent.click(toggle);

    const pressed = screen.getByRole('button', { name: 'Hide password' });
    expect(pressed.getAttribute('aria-pressed')).toBe('true');
    expect(pressed.textContent).toBe('Hide');
    expect((screen.getByLabelText('Password') as HTMLInputElement).type).toBe('text');
  });
});

describe('FirstRunSetup password visibility toggle a11y', () => {
  // The setup wizard is step-driven and heavily mocked to mount; guard at source level,
  // mirroring FirstRunSetupShelf.test.tsx.
  const setup = readFileSync(
    resolve(__dirname, '../src/components/FirstRunSetup.tsx'),
    'utf8',
  );

  it('the setup-password toggle carries aria-pressed and a descriptive aria-label', () => {
    const toggle = setup.match(/<button[^>]*aria-controls="setup-password"[^>]*>/s);
    expect(toggle).not.toBeNull();
    expect(toggle![0]).toContain('aria-pressed={showPassword}');
    expect(toggle![0]).toContain("aria-label={showPassword ? 'Hide password' : 'Show password'}");
  });
});
