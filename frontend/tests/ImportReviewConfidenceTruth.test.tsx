/**
 * Review card confidence must reflect the identity evidence actually present.
 * Production shape (Aaron Neville "Everybody Plays the Fool", RG 2aa86160): the
 * MusicBrainz search score is 100 and the title match is good, but AcoustID
 * returned no_result (target_hits 0) for the selected Release Group. The card
 * read "High confidence (100%)" next to "Blocked" / "Needs decision". A text or
 * MB-score-only match is "unverified", never high, never shown as 100%.
 */
import { describe, expect, it } from 'vitest';
import type { AiSuggestion, ReviewCandidate } from '../src/api/types';
import { buildAiSelectedMatch, buildCandidateSelectedMatch } from '../src/features/importReview/ImportReviewPage';

const RG = '2aa86160-6085-4d36-9c40-a6c17f51f5c0';
const REL = '196a8c25-f7e8-4ef4-ba2f-d5c0555cc321';

const mbCandidate = {
  album: 'Everybody Plays the Fool',
  artist: 'Aaron Neville',
  mb_albumid: REL,
  mb_releasegroupid: RG,
  score: 100,
  tracks: 5,
  acoustid_hits: 0,
  acoustid_release_hits: 0,
} as unknown as ReviewCandidate;

const textOnlyTrackData = {
  ok: true,
  comparison: [
    { num: 1, local_title: 'a', mb_title: 'A', mb_trackid: '', status: 'matched', source_path: '/d/01.flac' },
    { num: 4, local_title: 'b', mb_title: 'B', mb_trackid: '', status: 'matched', source_path: '/d/04.flac' },
    { num: 5, local_title: 'c', mb_title: 'C', mb_trackid: '', status: 'matched', source_path: '/d/05.flac' },
  ],
  matched_count: 3,
  fuzzy_count: 0,
  extra_count: 1,
  mb_track_count: 5,
  local_track_count: 4,
  mb_releasegroupid: RG,
  representative_release_id: REL,
  identity_validated: true,
  release_group_diagnostics: { fingerprint_matches: 0 },
  preflight: { ok: true, matches: 3, expected: 5, audio_count: 4, match_ratio: 0.6, source_match_ratio: 0.75, is_partial_import: true, extra_count: 1 },
};

// Release train v0.20.0 (with #922/#927 D04): eligibility comes from the backend album
// preflight, never the track probe's preflight.ok, so the "passed" scenarios carry one.
const albumPreflightPassed = {
  mb_releasegroupid: RG,
  identity_validated: true,
  preflight: { ok: true, matching_decision: { action_allowed: true } },
} as never;

describe('review card confidence follows fingerprint evidence', () => {
  it('an MB score of 100 with no fingerprint hit is not high confidence, before the comparison', () => {
    const match = buildCandidateSelectedMatch(mbCandidate, null, 'not_run');
    expect(match.confidence_level).not.toBe('high');
    expect(match.confidence_level).toBe('unverified');
  });

  it('stays unverified after a text-only track comparison passes', () => {
    const match = buildCandidateSelectedMatch(mbCandidate, textOnlyTrackData as never, undefined, '', albumPreflightPassed);
    expect(match.confidence_level).toBe('unverified');
  });

  it('a fingerprint-confirmed candidate can still read high', () => {
    const match = buildCandidateSelectedMatch({ ...mbCandidate, acoustid_hits: 3 } as ReviewCandidate, null, 'not_run');
    expect(match.confidence_level).toBe('high');
  });

  it('AI suggestion with fingerprint status no_result is not high or auto-import eligible', () => {
    const suggestion = {
      album: 'Everybody Plays the Fool',
      albumartist: 'Aaron Neville',
      mb_albumid: REL,
      mb_releasegroupid: RG,
      confidence: 'medium',
      identity_validated: true,
      preflight: { ok: false, matches: 3, expected: 5, audio_count: 4, acoustid_target_hits: 0, acoustid_mismatch: false },
      track_mapping: [],
    } as unknown as AiSuggestion;
    const match = buildAiSelectedMatch({ ...suggestion, confidence: 'high' } as AiSuggestion);
    expect(match.confidence_level).not.toBe('high');
    expect(match.auto_fix_eligible).toBe(false);
    const noPreflight = buildAiSelectedMatch({ ...suggestion, preflight: undefined, confidence: 'high' } as unknown as AiSuggestion);
    expect(noPreflight.confidence_level).not.toBe('high');
    const passedNoFingerprint = buildAiSelectedMatch({
      ...suggestion,
      preflight: { ...suggestion.preflight, ok: true, matching_decision: { action_allowed: true } },
      confidence: 'high',
    } as unknown as AiSuggestion);
    expect(passedNoFingerprint.confidence_level).toBe('unverified');
  });

  it('an eligible text-only match never claims a percent confidence in its reason (QA #962)', () => {
    const fullTrackData = {
      ...textOnlyTrackData,
      comparison: [1, 2, 3, 4, 5].map((num) => ({ num, local_title: `t${num}`, mb_title: `t${num}`, mb_trackid: '', status: 'matched', source_path: `/d/0${num}.flac` })),
      matched_count: 5, extra_count: 0, local_track_count: 5,
      preflight: { ok: true, matches: 5, expected: 5, audio_count: 5 },
    };
    const match = buildCandidateSelectedMatch(mbCandidate, fullTrackData as never, undefined, '', albumPreflightPassed);
    expect(match.confidence_level).toBe('unverified');
    expect(match.auto_fix_eligible).toBe(true); // gate unchanged
    expect(match.auto_fix_reason).not.toMatch(/\d+% confidence/);
    expect(match.auto_fix_reason).toContain('no fingerprint confirmation');
    const confirmed = buildCandidateSelectedMatch({ ...mbCandidate, acoustid_hits: 5 } as ReviewCandidate, fullTrackData as never, undefined, '', albumPreflightPassed);
    expect(confirmed.auto_fix_reason).toBe('Auto-import eligible — 100% confidence.');
  });
});
