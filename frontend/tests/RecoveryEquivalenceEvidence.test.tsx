import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import {
  EquivalenceEvidence,
  RecoveryReviewCard,
  equivalenceFailureText,
  formatLength,
  markerLabel,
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
  ['disambiguation_unknown', 'MusicBrainz could not be checked for a version note'],
  ['weak_sources_only', 'only a weakly sourced AcoustID link supports it'],
];

const MATCHED_2 = '55555555-5555-4555-8555-555555555555';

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

describe('EquivalenceEvidence per-member shape', () => {
  const multi = () =>
    entry({
      accepted: false,
      failed: ['disambiguation_unknown', 'version_marker', 'duration_differs'],
      wanted_failed: ['disambiguation_unknown'],
      wanted_version_markers: [],
      wanted_disambiguation: null,
      members: [
        {
          recording_id: MATCHED,
          title: 'Peaches & Cream',
          artist: '112',
          duration_s: 194,
          duration_delta_s: 0.6,
          score: 0.97,
          version_markers: ['release_group:clean'],
          disambiguation: 'clean',
          failed: ['version_marker'],
        },
        {
          recording_id: MATCHED_2,
          title: 'Peaches & Cream',
          artist: '112',
          duration_s: 260,
          duration_delta_s: 66.6,
          score: 0.95,
          version_markers: [],
          disambiguation: '',
          failed: ['duration_differs'],
        },
      ],
    });

  it('shows Wanted once and one Matched column per member, each with its own reasons', () => {
    render(<EquivalenceEvidence entries={[multi()]} />);
    const table = screen.getByRole('table');
    expect(within(table).getAllByRole('columnheader', { name: 'Wanted' })).toHaveLength(1);
    expect(within(table).getByRole('columnheader', { name: 'Matched 1' })).toBeTruthy();
    expect(within(table).getByRole('columnheader', { name: 'Matched 2' })).toBeTruthy();
    const problems = within(table).getByRole('rowheader', { name: 'Problems' }).closest('tr')!;
    const cells = within(problems).getAllByRole('cell');
    expect(cells).toHaveLength(3);
    expect(cells[0].textContent).toBe('MusicBrainz could not be checked for a version note');
    expect(cells[1].textContent).toBe('a version marker was found');
    expect(cells[2].textContent).toBe('lengths differ by more than 4 s');
    const hrefs = screen.getAllByRole('link').map((a) => a.getAttribute('href'));
    expect(hrefs).toContain(`https://musicbrainz.org/recording/${MATCHED_2}`);
  });

  it('shows disambiguation text and renders release_group markers as album words', () => {
    render(<EquivalenceEvidence entries={[multi()]} />);
    const note = screen.getByRole('rowheader', { name: 'Version note' }).closest('tr')!;
    const cells = within(note).getAllByRole('cell');
    expect(cells.map((c) => c.textContent)).toEqual(['not checked', 'clean', 'none']);
    expect(screen.getByText('album: clean')).toBeTruthy();
    expect(screen.queryByText('release_group:clean')).toBeNull();
    expect(markerLabel('remix')).toBe('remix');
  });

  it('weak-only refusal lists the unplaced reason below the table', () => {
    const weak = entry({
      accepted: false,
      failed: ['weak_sources_only'],
      wanted_failed: [],
      wanted_disambiguation: 'none',
      members: [{ recording_id: MATCHED, title: 'Peaches & Cream', artist: '112', duration_s: 194, score: 0.97, version_markers: [], disambiguation: '', failed: [] }],
    });
    render(<EquivalenceEvidence entries={[weak]} />);
    expect(screen.getByText('only a weakly sourced AcoustID link supports it')).toBeTruthy();
    expect(screen.getByText('Not accepted automatically because:')).toBeTruthy();
    expect(screen.queryByText(/listed under each column/)).toBeNull();
  });

  it('a member whose version note was not checked never reads "no problems"', () => {
    const e = entry({
      accepted: false,
      failed: ['title_differs'],
      wanted_failed: ['title_differs'],
      wanted_disambiguation: null,
      members: [{ recording_id: MATCHED, title: 'X', artist: '112', duration_s: 194, score: 0.97, disambiguation: null, failed: [] }],
    });
    render(<EquivalenceEvidence entries={[e]} />);
    const problems = screen.getByRole('rowheader', { name: 'Problems' }).closest('tr')!;
    const cells = within(problems).getAllByRole('cell');
    expect(cells[1].textContent).toBe('version not checked');
    expect(screen.queryByText('no problems')).toBeNull();
  });

  it('a length failure under Wanted names the file length, and the table region is focusable', () => {
    render(
      <EquivalenceEvidence
        entries={[entry({ accepted: false, failed: ['duration_differs'], wanted_failed: ['duration_differs'], members: [{ recording_id: MATCHED, disambiguation: '', failed: [] }] })]}
      />,
    );
    expect(screen.getByText('the file length differs by more than 4 s')).toBeTruthy();
    const region = screen.getByRole('region', { name: /Recording comparison/ });
    expect(region.getAttribute('tabindex')).toBe('0');
  });

  it('old shape without members lists the whole-tier reasons once, below the table', () => {
    render(<EquivalenceEvidence entries={[entry({ accepted: false, failed: ['title_differs'] })]} />);
    expect(screen.queryByRole('rowheader', { name: 'Problems' })).toBeNull();
    expect(screen.getAllByTestId('equivalence-failed')).toHaveLength(1);
    expect(screen.getByText('Not accepted automatically because:')).toBeTruthy();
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
