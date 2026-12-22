import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as client from '../src/api/client';
import FirstRunSetup from '../src/components/FirstRunSetup';

// #892 security F5: once Finish has created the admin account, a retry reuses it, so the wizard
// must not let the credentials be edited and then silently ignored.

vi.mock('../src/api/client', async (importActual) => ({
  ...(await importActual<typeof import('../src/api/client')>()),
  getSetupStatus: vi.fn(() => Promise.resolve({ beets: { version: '2.14.1' } })),
  getPluginsStatus: vi.fn(() => new Promise(() => {})),
  getAuthMe: vi.fn(() => Promise.resolve({ ok: true, authenticated: false, username: '', first_run_required: true })),
  submitFirstRunSetup: vi.fn(),
  saveSetupEnv: vi.fn(),
  completeSetup: vi.fn(),
}));
const mocked = vi.mocked(client);

beforeEach(() => {
  mocked.getSetupStatus.mockResolvedValue({ beets: { version: '2.14.1' } } as never);
  mocked.getAuthMe.mockResolvedValue({ ok: true, authenticated: false, username: '', first_run_required: true });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const PASSWORD = 'correct horse battery staple 42';

async function walkToReview() {
  for (let i = 0; i < 12 && !screen.queryByRole('button', { name: 'Finish Setup' }); i += 1) {
    const next = screen.getAllByRole('button').find((b) => /^(Continue|Review|Skip)/.test(b.textContent?.trim() ?? '') && !b.hasAttribute('disabled'));
    if (!next) throw new Error(`no forward button on step ${i}`);
    fireEvent.click(next);
    await Promise.resolve();
  }
}

describe('first-run Finish after a reload (#892 QA R1)', () => {
  it('does not create the admin again when the signed-in account already exists', async () => {
    mocked.getAuthMe.mockResolvedValue({ ok: true, authenticated: true, username: 'admin', first_run_required: false, setup_complete: false });
    mocked.completeSetup.mockResolvedValue({ ok: true, warnings: [] });
    render(<FirstRunSetup />);
    await waitFor(() => expect(mocked.getAuthMe).toHaveBeenCalled());
    fireEvent.click(screen.getByRole('button', { name: /Get Started/ }));
    expect(await screen.findByText(/administrator account already exists\. To change its username or password, finish setup, then open Settings › Account/)).toBeTruthy();
    expect((screen.getByLabelText('Password') as HTMLInputElement).disabled).toBe(true);
    await walkToReview();
    fireEvent.click(screen.getByRole('button', { name: 'Finish Setup' }));
    expect(await screen.findByText('Setup Complete!')).toBeTruthy();
    expect(mocked.submitFirstRunSetup).not.toHaveBeenCalled();
    expect(mocked.completeSetup).toHaveBeenCalledTimes(1);
  });
});

describe('first-run plugins that could not be verified (#892 G6)', () => {
  it('never shows the plugins as ready', async () => {
    mocked.getAuthMe.mockResolvedValue({ ok: true, authenticated: true, username: 'admin', first_run_required: false, setup_complete: false });
    mocked.getSetupStatus.mockResolvedValue({
      beets: { version: '2.14.1' },
      plugins: {
        ok: false, all_required_healthy: false, verification_failed: true, required_count: 0, required_healthy_count: 0,
        plugins: [], categories: { required: [], optional: [], integration: [] },
      },
    } as never);
    render(<FirstRunSetup />);
    await waitFor(() => expect(mocked.getAuthMe).toHaveBeenCalled());
    fireEvent.click(screen.getByRole('button', { name: /Get Started/ }));
    await screen.findByText(/administrator account already exists/);
    await walkToReview();
    expect(screen.getByText('Could not verify')).toBeTruthy();
    expect(screen.queryByText(/required plugins ready/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Step 8: Plugins' }));
    expect(screen.getByText('Beets plugins could not be verified')).toBeTruthy();
    expect(screen.queryByText(/required plugins (healthy|ready)/)).toBeNull();
  });
});

describe('first-run Finish retry', () => {
  it('locks the credential fields once the admin account exists', async () => {
    mocked.submitFirstRunSetup.mockResolvedValue({ ok: true } as never);
    mocked.completeSetup.mockRejectedValue(new Error('Beets plugin health could not be checked'));
    render(<FirstRunSetup />);
    await waitFor(() => expect(mocked.getSetupStatus).toHaveBeenCalled());
    fireEvent.click(screen.getByRole('button', { name: /Get Started/ }));
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: PASSWORD } });
    fireEvent.change(screen.getByLabelText('Confirm password'), { target: { value: PASSWORD } });
    // Walk forward to the review step with each step's own forward button.
    for (let i = 0; i < 12 && !screen.queryByRole('button', { name: 'Finish Setup' }); i += 1) {
      const next = screen.getAllByRole('button').find((b) => /^(Continue|Review|Skip)/.test(b.textContent?.trim() ?? '') && !b.hasAttribute('disabled'));
      if (!next) throw new Error(`no forward button on step ${i}`);
      fireEvent.click(next);
      await Promise.resolve();
    }
    fireEvent.click(screen.getByRole('button', { name: 'Finish Setup' }));
    expect(await screen.findByText(/could not be checked/)).toBeTruthy();
    expect(mocked.submitFirstRunSetup).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Step 2: Admin' }));
    expect((screen.getByLabelText('Username') as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByLabelText('Password') as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByLabelText('Confirm password') as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByText(/administrator account already exists\. To change its username or password, finish setup, then open Settings › Account/)).toBeTruthy();
  });
});
