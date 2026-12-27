import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { EnvEditor, SECURITY_SECTION } from '../src/features/system/EnvEditor';

vi.mock('../src/api/client', () => ({
  apiErrorBody: vi.fn(),
  authorizeSetupEnvReveal: vi.fn(),
  revealSetupEnvValue: vi.fn(),
  saveSetupEnv: vi.fn(),
  getSetupEnv: vi.fn().mockResolvedValue({
    ok: true,
    env_file: '.env',
    exists: true,
    example_file: '.env.example',
    restart_required_after_save: false,
    variables: [
      {
        name: 'BEETS_WEB_PASSWORD', section: 'Authentication & Security', secret: true, configured: true,
        editable: false, revealable: false, value: '********', source: 'persisted', has_value: true,
        runtime_has_value: false, runtime_value: '',
      },
    ],
  }),
}));

afterEach(cleanup);

// #977: the browser password is changed only in Settings > Account, never the env editor.
describe('EnvEditor browser password row (#977)', () => {
  it('links to Settings > Account and offers no password input or clear', async () => {
    const { container } = render(
      <MemoryRouter>
        <EnvEditor include={(s) => s === SECURITY_SECTION} />
      </MemoryRouter>,
    );
    const link = await screen.findByRole('link', { name: /Settings › Account/ });
    // Same-page fragment link (the row renders only on /config): native scroll to the Account section.
    expect(link.getAttribute('href')).toBe('#account');
    expect(container.querySelector('input[type="password"]')).toBeNull();
    expect(screen.queryByRole('button', { name: /Change Password|Set Password/ })).toBeNull();
    expect((screen.getByRole('checkbox') as HTMLInputElement).disabled).toBe(true);
  });
});
