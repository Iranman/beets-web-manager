// Review Queue verdict: a failed preflight used to read "Tracklist check: 8 of 9 tracks matched —
// import blocked" beside "Incomplete: 9 release tracks still need import", two counts that
// contradict each other and neither names the real blocker. One sentence now says what blocked
// the import, the count it refers to, and the next safe step.
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it } from 'vitest';
import type { AiSuggestResponse, ReviewItem, ReviewPreflight } from '../src/api/types';
import { ReviewCard, buildAiSelectedMatch, preflightBlockedVerdict } from '../src/features/importReview/ImportReviewPage';

const RG = '11111111-2222-3333-4444-555555555555';
const REL = '66666666-7777-8888-9999-aaaaaaaaaaaa';
const WHY = 'Release Group ID matches, but no track-level evidence confirms it for the tracks present; review before attaching.';

// 8 of 9 matched with 5 required: the tracklist passed, the identity decision refused.
const identityRefused: ReviewPreflight = {
  ok: false, tracklist_ok: true, matches: 8, expected: 9, audio_count: 9, min_required: 5,
  matching_decision: { action_allowed: false, explanation: WHY, reason_code: 'review_required' },
};

afterEach(cleanup);

describe('preflightBlockedVerdict', () => {
  it('names the identity refusal, not the passing count, when the tracklist passed', () => {
    expect(preflightBlockedVerdict(identityRefused)).toBe(
      'Import blocked: the tracklist passed (8 of 9 release tracks matched), but the album identity is not confirmed: '
      + 'Release Group ID matches, but no track-level evidence confirms it for the tracks present; review before attaching. '
      + 'Check the track evidence below, then confirm the match by hand or choose another candidate.',
    );
  });

  it('names the threshold when the tracklist itself failed', () => {
    expect(preflightBlockedVerdict({ ok: false, tracklist_ok: false, matches: 3, expected: 9, min_required: 5 })).toBe(
      'Import blocked: only 3 of 9 release tracks matched; at least 5 must match. Check that the folder holds this album, or choose another candidate.',
    );
  });

  it('says the check did not finish when the backend reports an error', () => {
    expect(preflightBlockedVerdict({ ok: false, matches: 0, expected: 0, error: 'Preflight failed to run.' }))
      .toBe('Import blocked: the check could not finish (Preflight failed to run). Run Find Match again, or enter a MusicBrainz ID by hand.');
  });

  it('claims no reason it was not given (older preflight without tracklist_ok)', () => {
    expect(preflightBlockedVerdict({ ok: false, matches: 8, expected: 9, min_required: 5 }))
      .toBe('Import blocked: 8 of 9 release tracks matched. Check the track evidence below, or choose another candidate.');
  });
});

describe('Review card with an identity-refused preflight', () => {
  it('shows one verdict and no contradicting "still need import" count', () => {
    const suggestion = {
      mb_valid: true, mb_albumid: REL, representative_mb_albumid: REL, mb_releasegroupid: RG,
      albumartist: 'A', album: 'B', year: '2000', confidence: 'high', identity_validated: true,
      track_match_count: 8, mb_track_count: 9, local_track_count: 9, track_mapping: [],
      preflight: identityRefused,
      preflight_note: 'Preflight failed for A - B: 8/9 release track(s) matched; 9 audio file(s) checked; needs at least 5.',
    };
    const response = { ok: true, suggestion, mb_candidates: [] } as unknown as AiSuggestResponse;
    const item = { id: 'r1', type: 'pending_ai', status: 'Pending AI', path: '/downloads/a', album: 'B', artist: 'A', mb_valid: true, mb_albumid: REL } as unknown as ReviewItem;
    const noop = () => undefined;
    render(
      <MemoryRouter>
        <ReviewCard
          item={item} mbid={RG} suggestion={response} selectedMatch={buildAiSelectedMatch(response.suggestion!)}
          targetPreviewState={{ status: 'idle' } as never} manualFocusToken={0}
          onMbidChange={noop} onUseCandidate={noop} onFocusManualEntry={noop} onValidateManualId={noop}
          onClearManualId={noop} onSuggest={noop} onApply={noop} onConfirmImport={noop}
          onDismiss={noop} onDeleteFolder={noop} onCleanupFiles={noop}
        />
      </MemoryRouter>,
    );
    expect(screen.getAllByText(/^Import blocked: the tracklist passed \(8 of 9 release tracks matched\)/)).toHaveLength(1);
    expect(screen.queryByText(/still need import/)).toBeNull();
    expect(screen.queryByText(/^Tracklist check:/)).toBeNull();
  });
});
