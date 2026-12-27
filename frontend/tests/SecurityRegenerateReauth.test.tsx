import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as client from '../src/api/client';
import { SecuritySection } from '../src/features/system/SecuritySection';

vi.mock('../src/api/client', () => ({
  apiErrorBody: (err: { body?: unknown } | null) => err?.body,
  getSetupStatus: vi.fn(),
  regenerateAuthToken: vi.fn(),
}));
vi.mock('../src/features/system/EnvEditor', () => ({ EnvEditor: () => null, SECURITY_SECTION: 'Authentication & Security' }));

const mocked = vi.mocked(client);

function status(passwordConfigured: boolean) {
  return { auth: { token_configured: true, token_auto_generated: false, password_configured: passwordConfigured, password_auto_generated: false, username: 'admin' } } as never;
}

describe('Regenerate API token re-auth', () => {
  afterEach(cleanup);
  beforeEach(() => {
    vi.clearAllMocks();
    mocked.regenerateAuthToken.mockResolvedValue({ ok: true, token: 'new-token', warning: '' } as never);
  });

  it('asks for the current password and sends it', async () => {
    mocked.getSetupStatus.mockResolvedValue(status(true));
    render(<SecuritySection />);
    await screen.findByText('API token (Bearer)');
    fireEvent.click(screen.getByRole('button', { name: 'Regenerate API token' }));
    const submit = await screen.findByRole('button', { name: 'Regenerate' });
    expect((submit as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(screen.getByLabelText('Current password'), { target: { value: 'pw-123' } });
    fireEvent.click(submit);
    await waitFor(() => expect(mocked.regenerateAuthToken).toHaveBeenCalledWith('pw-123'));
  });

  it('shows the server message on a wrong password, not "session expired"', async () => {
    mocked.getSetupStatus.mockResolvedValue(status(true));
    mocked.regenerateAuthToken.mockRejectedValue(Object.assign(new Error('Your session expired'), { body: { error: 'Incorrect password.' } }));
    render(<SecuritySection />);
    await screen.findByText('API token (Bearer)');
    fireEvent.click(screen.getByRole('button', { name: 'Regenerate API token' }));
    fireEvent.change(await screen.findByLabelText('Current password'), { target: { value: 'nope' } });
    fireEvent.click(screen.getByRole('button', { name: 'Regenerate' }));
    expect(await screen.findByText('Incorrect password.')).toBeTruthy();
  });

  it('token-only install: no password field', async () => {
    mocked.getSetupStatus.mockResolvedValue(status(false));
    render(<SecuritySection />);
    await screen.findByText('API token (Bearer)');
    fireEvent.click(screen.getByRole('button', { name: 'Regenerate API token' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Regenerate' }));
    expect(screen.queryByLabelText('Current password')).toBeNull();
    await waitFor(() => expect(mocked.regenerateAuthToken).toHaveBeenCalledWith(''));
  });
});
