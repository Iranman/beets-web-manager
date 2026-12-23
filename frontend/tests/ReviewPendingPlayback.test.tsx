import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TrackComparisonTable, pendingAudioUrl } from '../src/features/importReview/ImportReviewPage';
import type { TrackRow } from '../src/features/importReview/importReviewDecision';

const rows: TrackRow[] = [
  { num: 1, local_title: 'First Light', mb_title: 'First Light', mb_trackid: 'a', status: 'matched', source_path: '/downloads/Album/01.flac', source_index: 1 },
  { num: 2, local_title: '', mb_title: 'Missing One', mb_trackid: 'b', status: 'missing', source_path: '', source_index: null },
  { num: 3, local_title: 'Bonus', mb_title: '', mb_trackid: '', status: 'extra', source_path: '/downloads/Album/09.flac', source_index: 0 },
];
const REVIEW_ID = 'pending:/downloads/Album';

beforeEach(() => {
  Object.defineProperty(HTMLMediaElement.prototype, 'play', { configurable: true, value: vi.fn(() => Promise.resolve()) });
  Object.defineProperty(HTMLMediaElement.prototype, 'pause', { configurable: true, value: vi.fn() });
});
afterEach(cleanup);

describe('Review › listen to a pending file', () => {
  it('streams by review id and index, never by path', () => {
    const url = pendingAudioUrl(REVIEW_ID, 3);
    expect(url).toBe('/api/import-review/pending-audio?id=pending%3A%2Fdownloads%2FAlbum&track=3');
  });

  it('puts one play control on each row that has a downloaded file', () => {
    const { container } = render(<TrackComparisonTable tracks={rows} reviewId={REVIEW_ID} />);
    expect(container.querySelectorAll('audio')).toHaveLength(1);
    expect(screen.getAllByRole('button')).toHaveLength(2);

    fireEvent.click(screen.getByRole('button', { name: 'Play Bonus' }));
    const audio = container.querySelector('audio') as HTMLAudioElement;
    expect(audio.getAttribute('src')).toBe(pendingAudioUrl(REVIEW_ID, 0));
    act(() => { fireEvent.playing(audio); });
    expect(screen.getByRole('button', { name: 'Pause Bonus' })).toBeTruthy();
    expect(screen.getByRole('status').textContent).toBe('Playing Bonus');

    act(() => { fireEvent.error(audio); });
    expect(screen.getByRole('status').textContent).toMatch(/^Could not play Bonus/);
  });

  it('has no player for a row that is not a pending download (library or recording review)', () => {
    const { container } = render(<TrackComparisonTable tracks={rows} reviewId="item:42" />);
    expect(container.querySelector('audio')).toBeNull();
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    cleanup();
    render(<TrackComparisonTable tracks={rows} />);
    expect(screen.queryAllByRole('button')).toHaveLength(0);
  });
});
