// The Review card's track comparison must never spin forever: the request has a
// client timeout, a timeout says so in plain words, and Retry asks again.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('../src/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/lib/api')>();
  return { ...actual, apiGet: vi.fn() };
});

import { ApiError, apiGet } from '../src/lib/api';
import {
  CandidateCarousel,
  TRACK_COMPARISON_TIMEOUT_MESSAGE,
} from '../src/features/importReview/ImportReviewPage';

afterEach(cleanup);

const RG = '11111111-2222-3333-4444-555555555555';
const REL = '66666666-7777-8888-9999-aaaaaaaaaaaa';
const tracks = {
  ok: true,
  mb_albumid: REL,
  mb_releasegroupid: RG,
  comparison: [{ num: 1, local_title: 'a', mb_title: 'A', mb_trackid: '', status: 'matched', source_path: '/m/01.flac' }],
  matched_count: 1,
  fuzzy_count: 0,
  extra_count: 0,
  mb_track_count: 1,
  local_track_count: 1,
  preflight: { ok: true, matches: 1, expected: 1, audio_count: 1 },
  partial: true,
};

function renderCarousel() {
  render(
    <CandidateCarousel
      candidates={[{ artist: 'A', album: 'B', mb_albumid: REL, mb_releasegroupid: RG }]}
      selectedMbid={RG}
      onUseCandidate={() => undefined}
      onSelectMatch={() => undefined}
    />,
  );
}

describe('Candidate track comparison timeout', () => {
  it('sends an abort signal, explains a timeout, and Retry asks again', async () => {
    const get = vi.mocked(apiGet);
    get.mockReset();
    get.mockRejectedValueOnce(new ApiError(0, 'Request timed out.', 'timeout'));
    get.mockResolvedValueOnce(tracks);
    renderCarousel();

    expect(await screen.findByText(new RegExp(TRACK_COMPARISON_TIMEOUT_MESSAGE.slice(0, 40)))).toBeTruthy();
    expect(get.mock.calls[0][1]?.signal).toBeInstanceOf(AbortSignal);

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
    // A server answer cut short by its time budget says so.
    expect(await screen.findByText(/Time limit reached/)).toBeTruthy();
  });
});
