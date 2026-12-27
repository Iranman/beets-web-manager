// Review rows from a singleton import: confirm with a Recording ID sends
// POST /api/import {path, singletons, search_id}; an album-attach row uses the
// stored attach body with Import with ID.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>();
  return { ...actual, importWithId: vi.fn(), startSingletonImport: vi.fn() };
});

import * as client from '../src/api/client';
import { SingletonReviewActions } from '../src/features/importReview/SingletonReviewActions';
import { ReviewCard } from '../src/features/importReview/ImportReviewPage';
import type { ReviewItem } from '../src/api/types';
import type { SelectedMatch, TargetPreviewState } from '../src/features/importReview/importReviewDecision';

const mocked = vi.mocked(client);
const FILE = '/srv/dl/loose/a.flac';
const RID = '11111111-2222-3333-4444-555555555555';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

function renderActions(singleton: Parameters<typeof SingletonReviewActions>[0]['singleton']) {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => undefined)));
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter><SingletonReviewActions singleton={singleton} /></MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('SingletonReviewActions', () => {
  it('confirms a singleton with the candidate Recording ID via /api/import', async () => {
    mocked.startSingletonImport.mockResolvedValue({ ok: true, job_id: 'j1' } as never);
    renderActions({ source_file: FILE, mb_trackid: '', identity: { mb_recording_id_candidate: RID } });
    expect((screen.getByLabelText('MusicBrainz Recording ID') as HTMLInputElement).value).toBe(RID);
    expect(screen.queryByRole('button', { name: 'Add to existing album' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm and import as singleton' }));
    await waitFor(() => expect(mocked.startSingletonImport).toHaveBeenCalledWith(FILE, RID));
    expect(mocked.importWithId).not.toHaveBeenCalled();
  });

  it('needs a Recording ID before it can confirm', () => {
    renderActions({ source_file: FILE });
    expect((screen.getByRole('button', { name: 'Confirm and import as singleton' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('adds a track to its library album with the stored attach body', async () => {
    mocked.importWithId.mockResolvedValue({ ok: true, job_id: 'j2' } as never);
    const attach = {
      path: '/srv/dl/loose', selected_source_files: [FILE], mb_albumid: 'rel', mb_releasegroupid: 'rg', existing_album_id: 42,
    };
    renderActions({ source_file: FILE, mb_trackid: RID, attach });
    fireEvent.click(screen.getByRole('button', { name: 'Add to existing album' }));
    await waitFor(() => expect(mocked.importWithId).toHaveBeenCalledWith({ ...attach, queue_review: true }));
    expect(mocked.startSingletonImport).not.toHaveBeenCalled();
  });

  it('says nothing was imported when the start is refused', async () => {
    mocked.startSingletonImport.mockRejectedValue(new Error('A Recording ID can only be given for a single file.'));
    renderActions({ source_file: FILE, mb_trackid: RID });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm and import as singleton' }));
    expect(await screen.findByText(/Could not import this track: .*Nothing was imported; the row stays in Review\./)).toBeTruthy();
  });
});

describe('startSingletonImport with a Recording ID', () => {
  it('sends search_id', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ok: true, job_id: 'j' }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    const { startSingletonImport } = await vi.importActual<typeof import('../src/api/client')>('../src/api/client');
    await startSingletonImport(FILE, RID);
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(String(init.body))).toEqual({ path: FILE, singletons: true, search_id: RID });
  });
});

describe('ReviewCard on a singleton-import row', () => {
  const RG = '11111111-2222-3333-4444-555555555555';
  const REL = '66666666-7777-8888-9999-aaaaaaaaaaaa';
  const match = {
    release_group_id: RG, representative_release_id: REL, artist: 'A', album: 'B', year: '2000',
    track_mapping: [{ num: 1, status: 'matched', source_path: FILE, local_title: 't1', mb_title: 'T1', mb_trackid: '' }],
    preflight_status: 'passed', is_release_group_usable: true, is_importable: false, manual_import_allowed: true,
    is_partial_import: false, identity_validated: true, source: 'manual',
  } as unknown as SelectedMatch;
  const safePreview = {
    status: 'ready', key: 'k', preview: {
      ok: true, safe: true, status: 'safe', blocked_reasons: [], warnings: [],
      tracks_to_import_count: 1, real_conflict_count: 0, tracks: [{ source_path: FILE }],
    },
  } as unknown as TargetPreviewState;

  function renderCard(evidence?: ReviewItem['evidence']) {
    const noop = () => undefined;
    const item = { id: 'r1', type: 'pending_ai', status: 'Pending AI', path: FILE, album: 'B', artist: 'A',
      mb_valid: true, mb_albumid: REL, evidence } as unknown as ReviewItem;
    render(
      <MemoryRouter>
        <ReviewCard
          item={item} mbid={RG} selectedMatch={match} targetPreviewState={safePreview} manualFocusToken={0}
          onMbidChange={noop} onUseCandidate={noop} onFocusManualEntry={noop} onValidateManualId={noop}
          onClearManualId={noop} onSuggest={noop} onApply={noop} onConfirmImport={noop}
          onDismiss={noop} onDeleteFolder={noop} onCleanupFiles={noop}
        />
      </MemoryRouter>,
    );
  }

  it('hides the folder import controls and points to the singleton actions', () => {
    renderCard({ singleton: { source_file: FILE, mb_trackid: RID } });
    expect(screen.queryByTestId('review-confirm-import-button')).toBeNull();
    expect(screen.queryByRole('button', { name: /^Import|Confirm match/ })).toBeNull();
    expect(screen.getByTestId('review-singleton-note').textContent).toMatch(/Singleton track actions above/);
  });

  it('keeps Confirm match & import on a normal folder row', () => {
    renderCard(undefined);
    expect(screen.getByTestId('review-confirm-import-button')).toBeTruthy();
    expect(screen.queryByTestId('review-singleton-note')).toBeNull();
  });
});
