import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EquivalenceEvidence, equivalenceAudioUrl } from '../src/features/importReview/RecoveryReviewCard';
import type { RecoveryIdentityEquivalence } from '../src/api/types';

const REVIEW_ID = 'pending:/downloads/112 - Room 112';
const refused = (file?: string): RecoveryIdentityEquivalence => ({ accepted: false, failed: ['duration_differs'], file });

beforeEach(() => {
  Object.defineProperty(HTMLMediaElement.prototype, 'play', { configurable: true, value: vi.fn(() => Promise.resolve()) });
  Object.defineProperty(HTMLMediaElement.prototype, 'pause', { configurable: true, value: vi.fn() });
});
afterEach(cleanup);

describe('Recovery card › listen to an equivalence entry', () => {
  it('builds an encoded URL from the review id and the exact basename', () => {
    expect(equivalenceAudioUrl(REVIEW_ID, '03 Peaches & Cream #2.flac')).toBe(
      '/api/import-review/pending-audio?id=pending%3A%2Fdownloads%2F112+-+Room+112&file=03+Peaches+%26+Cream+%232.flac',
    );
    expect(equivalenceAudioUrl(REVIEW_ID, 'CD1/03 x.flac')).toMatch(/&file=03\+x\.flac$/);
  });

  it('plays the file of a refused entry, named by its file', () => {
    const { container } = render(<EquivalenceEvidence entries={[refused('03 Peaches & Cream.flac')]} reviewId={REVIEW_ID} />);
    const button = screen.getByRole('button', { name: 'Play 03 Peaches & Cream.flac' });
    fireEvent.click(button);
    const audio = container.querySelector('audio') as HTMLAudioElement;
    expect(audio.getAttribute('src')).toBe(equivalenceAudioUrl(REVIEW_ID, '03 Peaches & Cream.flac'));
    expect(screen.getByRole('status').textContent).toBe('Loading 03 Peaches & Cream.flac…');
  });

  it('plays from a recovery: review id too', () => {
    const { container } = render(<EquivalenceEvidence entries={[refused('01 a.flac')]} reviewId="recovery:abc123" />);
    fireEvent.click(screen.getByRole('button', { name: 'Play 01 a.flac' }));
    expect((container.querySelector('audio') as HTMLAudioElement).getAttribute('src')).toBe(
      '/api/import-review/pending-audio?id=recovery%3Aabc123&file=01+a.flac',
    );
  });

  it('says in words when the file cannot be streamed (404)', () => {
    const { container } = render(<EquivalenceEvidence entries={[refused('03 gone.flac')]} reviewId={REVIEW_ID} />);
    fireEvent.click(screen.getByRole('button', { name: 'Play 03 gone.flac' }));
    act(() => { fireEvent.error(container.querySelector('audio') as HTMLAudioElement); });
    expect(screen.getByRole('status').textContent).toBe('Could not play 03 gone.flac: the file may be missing on disk or unreadable.');
  });

  it.each([
    ['an accepted entry', [{ ...refused('a.flac'), accepted: true, failed: [] }], REVIEW_ID],
    ['a non-pending review id', [refused('a.flac')], 'album:42'],
    ['no review id', [refused('a.flac')], undefined],
    ['an entry with no file', [refused(undefined)], REVIEW_ID],
  ])('shows no play control for %s', (_label, entries, reviewId) => {
    const { container } = render(<EquivalenceEvidence entries={entries} reviewId={reviewId} />);
    expect(screen.getByTestId('recovery-equivalence')).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
    expect(container.querySelector('audio')).toBeNull();
  });
});
