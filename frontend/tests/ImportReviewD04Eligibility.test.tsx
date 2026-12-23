// D04 (ARCH-005): Review must never say "ready" / "passed" while the backend album preflight
// refused the match. The candidate track probe's own preflight.ok (any title matched) and the
// count of importable mapping rows used to turn a refused preflight into "Partial import ready".
// Every case fails on 05456ea4 except "keeps Partial import ready when the same match has a safe
// preview", which is the positive control.
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it } from 'vitest';
import type { AiSuggestion, ReviewCandidate, ReviewItem, ReviewPreflight } from '../src/api/types';
import { ReviewCard, buildAiSelectedMatch, buildCandidateSelectedMatch } from '../src/features/importReview/ImportReviewPage';
import type { SelectedMatch, TargetPreviewState, TrackRow } from '../src/features/importReview/importReviewDecision';

const RG = '11111111-2222-3333-4444-555555555555';
const REL = '66666666-7777-8888-9999-aaaaaaaaaaaa';
const OTHER_RG = '22222222-3333-4444-5555-666666666666';
const OTHER_REL = '77777777-8888-9999-aaaa-bbbbbbbbbbbb';
const WHY = 'Release Group ID matches, but no track-level evidence confirms it for the tracks present; review before attaching.';
const READY = /ready|passed/i;

// 8 of 9 release tracks have a local file; the 9th is missing.
const rows: TrackRow[] = [
  ...Array.from({ length: 8 }, (_, i) => ({
    num: i + 1, local_title: `t${i + 1}`, mb_title: `T${i + 1}`, mb_trackid: '', status: 'matched' as const,
    source_path: `/downloads/a/0${i + 1}.flac`,
  })),
  { num: 9, local_title: '', mb_title: 'T9', mb_trackid: '', status: 'missing' },
];

/** Variant B: the Release Group matches, but nothing at track level proves it. */
function variantB(manualAllowed: boolean): ReviewPreflight {
  return {
    ok: false, tracklist_ok: true, matches: 8, expected: 9, audio_count: 8, min_required: 5,
    matching_decision: { action_allowed: false, manual_import_allowed: manualAllowed, explanation: WHY },
  };
}

function suggestion(preflight: ReviewPreflight | null, extra: Partial<AiSuggestion> = {}): AiSuggestion {
  return {
    mb_valid: true, mb_albumid: REL, representative_mb_albumid: REL, mb_releasegroupid: RG,
    albumartist: 'A', album: 'B', year: 2000, confidence_score: 0.95, identity_validated: true,
    track_match_count: 8, mb_track_count: 9, local_track_count: 8,
    track_mapping: rows as unknown as AiSuggestion['track_mapping'],
    preflight, ...extra,
  };
}

const candidate: ReviewCandidate = { artist: 'A', album: 'B', mb_albumid: REL, mb_releasegroupid: RG, match_total: 0.95 } as ReviewCandidate;

// The candidate track probe: tracklist-only, so its preflight.ok is true whenever a title matched.
const trackData = {
  comparison: rows, matched_count: 8, fuzzy_count: 0, extra_count: 0, mb_track_count: 9, local_track_count: 8,
  mb_releasegroupid: RG, selected_release_group_id: RG, representative_release_id: REL, identity_validated: true,
  preflight: { ok: true, matches: 8, expected: 9 },
};

afterEach(cleanup);

describe('D04 eligibility mirrors the backend album preflight', () => {
  it('passed: preflight ok imports, but only matching_decision.action_allowed makes it auto-import ready', () => {
    const noDecision = buildCandidateSelectedMatch(candidate, trackData, undefined, '', suggestion({ ok: true, matches: 8, expected: 9 }));
    expect(noDecision.preflight_status).toBe('passed');
    expect(noDecision.preflight_ok).toBe(true);
    expect(noDecision.is_importable).toBe(true);
    expect(noDecision.auto_fix_eligible).toBe(false);
    expect(noDecision.manual_import_allowed).toBe(false);
    expect(noDecision.auto_fix_reason).not.toMatch(/Auto-import eligible/);

    const allowed = buildCandidateSelectedMatch(candidate, trackData, undefined, '',
      suggestion({ ok: true, matches: 8, expected: 9, matching_decision: { action_allowed: true } }));
    expect(allowed.auto_fix_eligible).toBe(true);
    // The folder's deterministic verdict can still refuse automation.
    const refused = buildCandidateSelectedMatch(candidate, trackData, undefined, '', suggestion(
      { ok: true, matching_decision: { action_allowed: true } },
      { review_evidence: { deterministic_decision: { auto_import: { eligible: false, reasons: ['release_lookup_failed'] } } } },
    ));
    expect(refused.is_importable).toBe(true);
    expect(refused.auto_fix_eligible).toBe(false);
  });

  it('failed: a refused preflight stays failed despite importable rows, and shows the backend reason', () => {
    const match = buildAiSelectedMatch(suggestion(
      { ok: false, tracklist_ok: false, matches: 3, expected: 9, min_required: 5 },
      { preflight_note: 'Not automatically importable: only 3 of 9 release tracks matched; at least 5 must match.' },
    ));
    expect(match.preflight_status).toBe('failed');
    expect(match.preflight_ok).toBe(false);
    expect(match.is_importable).toBe(false);
    expect(match.auto_fix_eligible).toBe(false);
    expect(match.preflight_reason).toBe('Not automatically importable: only 3 of 9 release tracks matched; at least 5 must match.');
    expect(match.auto_fix_reason).not.toMatch(READY);
  });

  it('not_run: another candidate has no backend preflight, so it is neither passed nor importable', () => {
    const other = { ...candidate, mb_albumid: OTHER_REL, mb_releasegroupid: OTHER_RG } as ReviewCandidate;
    const data = { ...trackData, mb_releasegroupid: OTHER_RG, selected_release_group_id: OTHER_RG, representative_release_id: OTHER_REL };
    const match = buildCandidateSelectedMatch(other, data, undefined, '', suggestion({ ok: true, matching_decision: { action_allowed: true } }));
    expect(match.preflight_status).toBe('not_run');
    expect(match.preflight_ok).toBeNull();
    expect(match.is_importable).toBe(false);
    expect(match.auto_fix_eligible).toBe(false);
    expect(match.preflight_reason).not.toMatch(READY);
  });

  it('revalidation: another candidate follows the backend revalidation answer (PR #927 wording)', () => {
    const other = { ...candidate, mb_albumid: OTHER_REL, mb_releasegroupid: OTHER_RG } as ReviewCandidate;
    const data = { ...trackData, mb_releasegroupid: OTHER_RG, selected_release_group_id: OTHER_RG, representative_release_id: OTHER_REL };
    const reason = 'Not automatically importable: no track-level evidence confirms this Release Group. Confirm the match by hand to import it.';
    const match = buildCandidateSelectedMatch(other, data, undefined, '', undefined,
      { is_importable: false, manual_import_allowed: true, preflight_reason: reason });
    expect(match.preflight_status).toBe('failed');
    expect(match.preflight_ok).toBe(false);
    expect(match.is_importable).toBe(false);
    expect(match.manual_import_allowed).toBe(true);
    expect(match.preflight_reason).toBe(reason);
  });

  it('variant B: Release Group match without track-level proof is failed, never importable or ready', () => {
    for (const match of [
      buildCandidateSelectedMatch(candidate, trackData, undefined, '', suggestion(variantB(false))),
      buildAiSelectedMatch(suggestion(variantB(false))),
    ]) {
      expect(match.preflight_status).toBe('failed');
      expect(match.preflight_ok).toBe(false);
      expect(match.is_importable).toBe(false);
      expect(match.auto_fix_eligible).toBe(false);
      expect(match.manual_import_allowed).toBe(false);
      expect(match.preflight_reason).toBe(WHY);
      expect(match.auto_fix_reason).not.toMatch(READY);
    }
  });

  it('manualConfirm: only matching_decision.manual_import_allowed offers "confirm by hand", without ready wording', () => {
    const match = buildAiSelectedMatch(suggestion(variantB(true)));
    expect(match.is_importable).toBe(false);
    expect(match.manual_import_allowed).toBe(true);
    expect(buildCandidateSelectedMatch(candidate, trackData, undefined, '', suggestion(variantB(true))).manual_import_allowed).toBe(true);

    renderCard(match, previewState(true));
    expect(screen.getByTestId('review-confirm-import-button')).toBeTruthy();
    expect(screen.getByText('Confirm the match by hand')).toBeTruthy();
    expect(screen.queryByText(/import ready|auto-import ready/i)).toBeNull();
  });
});

function previewState(safe: boolean): TargetPreviewState {
  return {
    status: 'ready', key: 'k', preview: {
      ok: true, safe, status: safe ? 'safe' : 'blocked', blocked_reasons: safe ? [] : ['target folder already holds another album'],
      warnings: [], tracks_to_import_count: 8, real_conflict_count: 0, unmatched_extra_count: 0,
      tracks: rows.filter((row) => row.source_path).map((row) => ({ source_path: row.source_path })),
    },
  } as unknown as TargetPreviewState;
}

function renderCard(selectedMatch: SelectedMatch, targetPreviewState: TargetPreviewState) {
  const noop = () => undefined;
  const item = {
    id: 'r1', type: 'pending_ai', status: 'Pending AI', path: '/downloads/a', album: 'B', artist: 'A', mb_valid: true, mb_albumid: REL,
    evidence: { deterministic_decision: { auto_import: { eligible: true, reasons: [] } } },
  } as unknown as ReviewItem;
  render(
    <MemoryRouter>
      <ReviewCard
        item={item} mbid={RG} selectedMatch={selectedMatch} targetPreviewState={targetPreviewState} manualFocusToken={0}
        onMbidChange={noop} onUseCandidate={noop} onFocusManualEntry={noop} onValidateManualId={noop}
        onClearManualId={noop} onSuggest={noop} onApply={noop} onConfirmImport={noop}
        onDismiss={noop} onDeleteFolder={noop} onCleanupFiles={noop}
      />
    </MemoryRouter>,
  );
}

describe('D04 Review card: no ready wording beside a Blocked target preview', () => {
  it('drops "Partial import ready" and the auto-import chip while the preview is Blocked', () => {
    const match = buildAiSelectedMatch(suggestion({ ok: true, matches: 8, expected: 9, matching_decision: { action_allowed: true } }));
    expect(match.is_partial_import).toBe(true);
    expect(match.auto_fix_eligible).toBe(true);

    renderCard(match, previewState(false));
    expect(screen.queryByText(/import ready/i)).toBeNull();
    expect(screen.queryByText('Auto-import eligible')).toBeNull();
    expect(screen.getByText('Blocked by the target preview')).toBeTruthy();
    expect(screen.queryByText('Ready match')).toBeNull();
  });

  it('keeps "Partial import ready" when the same match has a safe preview', () => {
    const match = buildAiSelectedMatch(suggestion({ ok: true, matches: 8, expected: 9, matching_decision: { action_allowed: true } }));
    renderCard(match, previewState(true));
    expect(screen.getAllByText(/Partial (auto-)?import ready/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('Ready match')).toBeTruthy();
  });
});
