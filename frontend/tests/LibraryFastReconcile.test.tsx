import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router';
import { EngineOfflineContext } from '../src/components/EngineOfflineBanner';
import Library from '../src/views/Library';
import { apiGet } from '../src/lib/api';
import type { LibraryResponse } from '../src/types/api';

// Library.tsx fetches /api/library through the low-level apiGet helper, and
// pulls artist-image / album-track data through api/client. Stub
// the client calls as never-resolving so they stay out of the way; the test is
// only about the /api/library fast-path + background disk reconciliation poll.
// ENGINE_OFFLINE_MESSAGE is referenced by panelError whenever the engine is
// offline (the #482 two-cycle test drives the engine down and back to trigger a
// reload), so the mock must export it or that read throws.
vi.mock('../src/lib/api', () => ({ apiGet: vi.fn(), ENGINE_OFFLINE_MESSAGE: 'Beets engine is unavailable.' }));
vi.mock('../src/api/client', () => ({
  getRecentAlbums: vi.fn(() => Promise.resolve({ count: 0, albums: [] })),
  getArtistImageUrl: vi.fn(() => new Promise(() => {})),
  getAlbumTracks: vi.fn(() => new Promise(() => {})),
  // The Beets totals read fails here, so the header shows the tree counts (marked approximate)
  // and these tests can watch the tree swap in.
  getStats: vi.fn(() => Promise.reject(new Error('Beets library unavailable'))),
}));

const mockApiGet = vi.mocked(apiGet);

// NOTE: callers set `library_version` explicitly. The real backend emits a
// STABLE version while cold (library_cache.generation) that only changes once
// reconciled disk state is ready -- so the frontend must treat "same version,
// still reconciling" as "keep polling" and must NOT reset its poll budget when
// the version does change. Hard-coding a constant version (as this test used
// to) masked the infinite-poll bug.
function libraryResponse(overrides: Partial<LibraryResponse> = {}): LibraryResponse {
  return {
    ok: true,
    artists: [{ name: 'Radiohead', albums: [] }],
    stats: { artists: 1, albums: 0, tracks: 0 },
    library_version: 1,
    ...overrides,
  };
}

function renderLibrary() {
  return render(
    <MemoryRouter>
      <Library />
    </MemoryRouter>,
  );
}

describe('Library fast-path + disk reconciliation polling', () => {
  beforeEach(() => {
    localStorage.setItem('library.browse', 'list');
    mockApiGet.mockReset();
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
    cleanup();
  });

  it('paints immediately from the fast reconciled:false tree and shows no disk-check status', async () => {
    mockApiGet.mockResolvedValue(libraryResponse({ reconciled: false, reconciling: true }));
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    // Imported content rendered without waiting on any disk walk.
    expect(screen.getByText('≈ 1 artist')).toBeTruthy();
    // Browse-only: the background disk check is silent.
    expect(screen.queryByText(/Checking disk|Disk check/)).toBeNull();
    expect(mockApiGet).toHaveBeenCalledTimes(1);
    expect(mockApiGet.mock.calls[0][0]).toBe('/api/library?include_disk_only=1');
  });

  it('keeps the SAME version across cold reconciled:false polls, backs off, then stops when a CHANGED reconciled:true tree lands', async () => {
    // Two cold responses carry the SAME library_version (7) -- modelling the
    // stable cold generation -- then the reconciled tree lands at a CHANGED
    // version (8). The budget must survive the stable version (so the delay
    // backs off 2s -> 4s) and the poll must stop once fresh.
    mockApiGet
      .mockResolvedValueOnce(libraryResponse({ reconciled: false, reconciling: true, library_version: 7 }))
      .mockResolvedValueOnce(libraryResponse({ reconciled: false, reconciling: true, library_version: 7 }))
      .mockResolvedValue(
        libraryResponse({
          reconciled: true,
          reconciling: false,
          library_version: 8,
          stats: { artists: 1, albums: 1, tracks: 0, disk_only_albums: 1 },
        }),
      );
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    // First poll fires at the 2s base cadence; version unchanged -> still cold.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(2);
    expect(mockApiGet.mock.calls[1][0]).toBe('/api/library?include_disk_only=1');

    // The budget was NOT reset by the stable version, so the next poll backs off
    // to 4s: 2s more elapses with no fetch...
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(2);

    // ...and only fires once the full 4s has passed. That response is the
    // reconciled:true tree at the advanced version, so polling stops.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(3);

    // Reconciled: polling must stop -- no further requests however long we wait.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(3);
  });

  it('polls a STALE cache (reconciled:true + reconciling:true) and refreshes the OPEN page when the background refresh lands', async () => {
    // Backend served a cache past its 180s TTL: it looks reconciled but is stale
    // and a background refresh is running (reconciling:true). The open page must
    // keep polling and swap in the fresh tree -- not sit on stale disk state
    // until the user re-navigates. (Under the old reconciled===false-only gate
    // this never polled, so the page froze on the stale payload.)
    mockApiGet
      .mockResolvedValueOnce(
        libraryResponse({
          reconciled: true,
          reconciling: true,
          library_version: 5,
          stats: { artists: 1, albums: 2, tracks: 9 },
        }),
      )
      .mockResolvedValue(
        libraryResponse({
          reconciled: true,
          reconciling: false,
          library_version: 6,
          stats: { artists: 1, albums: 3, tracks: 12 },
        }),
      );
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    // Stale cache painted immediately; because it is still reconciling the page
    // keeps polling in the background.
    expect(screen.getByText('≈ 2 albums')).toBeTruthy();

    // The next background poll brings the refreshed tree; the OPEN page updates.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(screen.getByText('≈ 3 albums')).toBeTruthy();

    // Fresh (reconciled && !reconciling): polling stops.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(2);
  });

  it('stops polling after a bounded number of attempts when a stable version never reconciles', async () => {
    // Stable cold version, reconciliation never completes: poll must back off and
    // stop at the bounded budget, silently.
    mockApiGet.mockResolvedValue(libraryResponse({ reconciled: false, reconciling: true, library_version: 1 }));
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(1);

    // Step the clock so React re-renders between ticks (how real timers behave):
    // the backoff grows the delay each poll until the bounded budget (15 polls,
    // capped at a 15s cadence) is exhausted. Loop past the worst-case total.
    for (let i = 0; i < 120; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
      });
    }

    const callsWhenStalled = mockApiGet.mock.calls.length;
    expect(callsWhenStalled).toBeGreaterThan(1); // it did poll
    expect(callsWhenStalled).toBeLessThanOrEqual(16); // initial + <=15 polls

    // Budget exhausted: no more polling however long we wait.
    for (let i = 0; i < 30; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
      });
    }
    expect(mockApiGet).toHaveBeenCalledTimes(callsWhenStalled);
    // (The header's engine-unavailable Retry is a different state, mocked on in this file.)
    expect(screen.queryByText(/Disk check|retry/i, { ignore: 'script, style, [data-testid="library-counts-approximate"] button' })).toBeNull();
  });

  it('stays bounded even if library_version changes on EVERY poll (the old B2 bug)', async () => {
    // Regression guard: the old code reset the poll budget whenever
    // library_version changed, so a backend that churned the version on every
    // response would poll forever. With a never-reset budget the poll must
    // still terminate.
    let version = 100;
    mockApiGet.mockImplementation(async () =>
      libraryResponse({ reconciled: false, reconciling: true, library_version: version++ }),
    );
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    for (let i = 0; i < 120; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
      });
    }

    // Polling is bounded (initial + <=15 polls) despite the churning version, not infinite.
    expect(mockApiGet.mock.calls.length).toBeLessThanOrEqual(16);

    // And it stays stopped.
    const finalCalls = mockApiGet.mock.calls.length;
    for (let i = 0; i < 30; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15_000);
      });
    }
    expect(mockApiGet.mock.calls.length).toBe(finalCalls);
  });

  it('resets the poll budget on a FRESH payload so a SECOND cycle on the same mount polls again (#482)', async () => {
    // Cycle 1: cold polls (each at a DIFFERENT library_version, to prove version
    // churn does NOT reset the budget) back off 2s -> 4s -> 8s, then a FRESH tree
    // lands and polling stops. Cycle 2: the engine-return reload brings a STALE
    // (reconciled:true + reconciling:true) cache -- the budget must have been
    // reset by cycle 1's fresh payload so cycle 2 polls again at the 2s base,
    // instead of continuing from cycle 1's leftover count (which would poll on a
    // long backoff, or not at all).
    mockApiGet
      .mockResolvedValueOnce(libraryResponse({ reconciled: false, reconciling: true, library_version: 10 }))
      .mockResolvedValueOnce(libraryResponse({ reconciled: false, reconciling: true, library_version: 11 }))
      .mockResolvedValueOnce(libraryResponse({ reconciled: false, reconciling: true, library_version: 12 }))
      .mockResolvedValueOnce(libraryResponse({ reconciled: true, reconciling: false, library_version: 13 }));

    const engineOffline = { current: false };
    function renderWithEngine() {
      return render(
        <MemoryRouter>
          <EngineOfflineContext.Provider value={engineOffline.current}>
            <Library />
          </EngineOfflineContext.Provider>
        </MemoryRouter>,
      );
    }
    const { rerender } = renderWithEngine();
    function setEngineOffline(offline: boolean) {
      engineOffline.current = offline;
      rerender(
        <MemoryRouter>
          <EngineOfflineContext.Provider value={offline}>
            <Library />
          </EngineOfflineContext.Provider>
        </MemoryRouter>,
      );
    }

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(1); // initial cold load

    // poll1 at 2s base (budget 0 -> 1).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(2);
    // Version churned (10 -> 11) but the budget was NOT reset: the next poll is
    // backed off to 4s, so 2s more elapses with no fetch...
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(2);
    // ...and poll2 fires only at the full 4s (budget 1 -> 2).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(3);
    // poll3 at 8s brings the FRESH tree; polling stops and the budget resets.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(8_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(4);
    // Cycle 1 done: no further polling however long we wait.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(mockApiGet).toHaveBeenCalledTimes(4);

    // Cycle 2: cache goes stale; the engine-return reload fetches a stale,
    // still-reconciling payload on the SAME mount.
    mockApiGet.mockResolvedValue(
      libraryResponse({ reconciled: true, reconciling: true, library_version: 20 }),
    );
    setEngineOffline(true); // engine drops out...
    setEngineOffline(false); // ...and returns -> triggers the reload
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const callsAfterReload = mockApiGet.mock.calls.length;
    expect(callsAfterReload).toBe(5); // the reload fetch landed, stale+reconciling

    // THE FIX: because cycle 1's fresh payload reset the budget to 0, cycle 2
    // polls again at the 2s base cadence. Without the reset the budget would be
    // at 3 (leftover from cycle 1), so the next poll would not fire until 8s --
    // this 2s advance would see no new request.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(mockApiGet.mock.calls.length).toBe(callsAfterReload + 1);
  });
  it('shows the initialization notice while no snapshot exists, keeps a slow poll past the budget, and drops it once built', async () => {
    let built = false;
    mockApiGet.mockImplementation(async () => (built
      ? libraryResponse({ reconciled: true, reconciling: false, snapshot: { status: 'ready', built_at: 1 } })
      : libraryResponse({ reconciled: false, reconciling: true, snapshot: { status: 'initializing', built_at: null } })));
    renderLibrary();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByTestId('library-snapshot-initializing').textContent).toContain('Building library index');

    // Exhaust the backoff budget (15 polls); the first full walk can take longer than that.
    for (let i = 0; i < 120; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
      });
    }
    const afterBudget = mockApiGet.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(mockApiGet.mock.calls.length).toBe(afterBudget + 1);

    built = true;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(screen.queryByTestId('library-snapshot-initializing')).toBeNull();
    const settled = mockApiGet.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect(mockApiGet.mock.calls.length).toBe(settled);
  });
});
