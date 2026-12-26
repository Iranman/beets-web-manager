import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import {
  EquivalenceEvidence,
  RecoveryReviewCard,
  equivalenceFailureText,
  formatLength,
} from '../src/features/importReview/RecoveryReviewCard';
import type { RecoveryIdentityEquivalence, ReviewItem } from '../src/api/types';

afterEach(cleanup);

const WANTED = '22222222-2222-4222-8222-222222222222';
const MATCHED = '44444444-4444-4444-8444-444444444444';

function entry(overrides: Partial<RecoveryIdentityEquivalence> = {}): RecoveryIdentityEquivalence {
  return {
    rule: 'equivalent_recording/v1',
    accepted: true,
    failed: [],
    file: '03 Peaches & Cream.flac',
    wanted_recording_id: WANTED,
    matched_recording_id: MATCHED,
    wanted_title: 'Peaches & Cream',
    matched_title: 'Peaches & Cream',
    wanted_artist: '112',
    matched_artist: '112',
    wanted_duration_s: 193.4,
    matched_duration_s: 194.0,
    file_duration_s: 193.9,
    duration_delta_s: 0.6,
    duration_tolerance_s: 4,
    score: 0.97,
    min_score: 0.9,
    version_markers: [],
    ...overrides,
  };
}

const CASES: Array<[string, string]> = [
  ['duration_differs', 'lengths differ by more than 4 s'],
  ['duration_unknown', 'a length is unknown'],
  ['version_marker', 'a version marker was found'],
  ['artist_differs', 'the artist differs'],
  ['title_differs', 'the title differs'],
  ['score_below_equivalence_threshold', 'fingerprint score below 90%'],
  ['embedded_recording_id_conflicts', "the file's embedded recording ID points elsewhere"],
];

describe('EquivalenceEvidence', () => {
  it('renders nothing when the field is absent or empty', () => {
    const { container, rerender } = render(<EquivalenceEvidence />);
    expect(container.innerHTML).toBe('');
    rerender(<EquivalenceEvidence entries={[]} />);
    expect(container.innerHTML).toBe('');
  });

  it('accepted entry: side-by-side table, score, links and the rule', () => {
    render(<EquivalenceEvidence entries={[entry()]} />);
    const table = screen.getByRole('table');
    expect(within(table).getByRole('columnheader', { name: 'Wanted' })).toBeTruthy();
    expect(within(table).getByRole('columnheader', { name: 'Matched' })).toBeTruthy();
    const lengthRow = within(table).getByRole('rowheader', { name: 'Length' }).closest('tr')!;
    expect(lengthRow.textContent).toContain('3:13');
    expect(lengthRow.textContent).toContain('3:14');
    expect(screen.getByText(/largest gap 0.6 s/)).toBeTruthy();
    expect(screen.getByText('97%')).toBeTruthy();
    expect(screen.getByText(/needs 90%/)).toBeTruthy();
    expect(screen.getByTestId('equivalence-accepted').textContent).toBe(
      'Accepted as the same song: same artist and title, lengths within 4 s, fingerprint ≥ 90%, no version markers.',
    );
    expect(screen.queryByTestId('equivalence-failed')).toBeNull();
    const hrefs = screen.getAllByRole('link').map((a) => a.getAttribute('href'));
    expect(hrefs).toContain(`https://musicbrainz.org/recording/${WANTED}`);
    expect(hrefs).toContain(`https://musicbrainz.org/recording/${MATCHED}`);
  });

  it.each(CASES)('failed code %s reads in plain words', (code, text) => {
    render(<EquivalenceEvidence entries={[entry({ accepted: false, failed: [code] })]} />);
    expect(screen.queryByTestId('equivalence-accepted')).toBeNull();
    const list = screen.getByTestId('equivalence-failed');
    expect(within(list).getByText(text)).toBeTruthy();
  });

  it('shows version markers as chips and unknown lengths as a dash', () => {
    render(
      <EquivalenceEvidence
        entries={[entry({ accepted: false, failed: ['version_marker', 'duration_unknown'], version_markers: ['remix'], matched_duration_s: null })]}
      />,
    );
    expect(screen.getByText('remix')).toBeTruthy();
    const lengthRow = screen.getByRole('rowheader', { name: 'Length' }).closest('tr')!;
    expect(lengthRow.textContent).toContain('—');
  });

  it('an unknown rule falls back to the raw rule name', () => {
    render(<EquivalenceEvidence entries={[entry({ rule: 'other_rule/v2' })]} />);
    expect(screen.getByTestId('equivalence-accepted').textContent).toBe('Accepted as the same song: other_rule/v2');
  });

  it('falls back to the code text for an unknown failure code', () => {
    expect(equivalenceFailureText('something_new', entry())).toBe('something new');
    expect(formatLength(undefined)).toBe('—');
    expect(formatLength(59.6)).toBe('1:00');
  });
});

describe('RecoveryReviewCard equivalence section', () => {
  const base = {
    recovery: true,
    existing_album_id: 42,
    mb_releasegroupid: '11111111-1111-4111-8111-111111111111',
    destination_album_path: '/music/112/Forever',
  };
  const item = (carrier: Record<string, unknown>) =>
    ({ id: 'r1', type: 'pending_ai', album: 'Forever', artist: '112', evidence: { recovery_carrier: carrier } }) as unknown as ReviewItem;

  it('is absent when the backend sends no identity_equivalence', () => {
    render(<RecoveryReviewCard item={item(base)} />);
    expect(screen.getByTestId('recovery-primary-identity')).toBeTruthy();
    expect(screen.queryByTestId('recovery-equivalence')).toBeNull();
  });

  it('renders each entry when present', () => {
    render(<RecoveryReviewCard item={item({ ...base, identity_equivalence: [entry(), entry({ failed: ['title_differs'] })] })} />);
    const section = screen.getByTestId('recovery-equivalence');
    expect(within(section).getAllByTestId('equivalence-entry')).toHaveLength(2);
  });
});
