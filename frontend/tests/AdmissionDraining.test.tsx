import { afterEach, describe, expect, it, vi } from 'vitest';
import { startUntrackedInventory } from '../src/api/client';
import { apiPost } from '../src/lib/api';

// A job start refused while Web Manager drains for an update (HTTP 503,
// code ADMISSION_DRAINING) shows the server's message, never "Beets engine
// is unavailable."
const MESSAGE = 'Web Manager is updating; try again in a minute';

describe('503 ADMISSION_DRAINING', () => {
  afterEach(() => vi.unstubAllGlobals());

  const stub = () =>
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(
      JSON.stringify({ ok: false, error: MESSAGE, code: 'ADMISSION_DRAINING' }), { status: 503 }))));

  it('lib/api shows the updating message', async () => {
    stub();
    await expect(apiPost('/api/albums/1/mbsubmit')).rejects.toThrow(MESSAGE);
  });

  it('api/client shows the updating message', async () => {
    stub();
    await expect(startUntrackedInventory()).rejects.toThrow(MESSAGE);
  });
});
