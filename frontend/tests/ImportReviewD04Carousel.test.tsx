// D04 QA F1: the candidate carousel inside a Review card ignored the card's Blocked target
// preview and still said "Partial auto-import ready" in a green box. Also N1 (a disabled primary
// labelled "Import 8 matched tracks") and N5 (a green match count beside a blocked verdict).
// The first case fails on 62acdc2a; the loading/idle and Missing-IDs cases (QA F2, N7, F3) fail on 64c8f9b8.
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AiSuggestion, ReviewItem } from '../src/api/types';
import type { SelectedMatch } from '../src/features/importReview/importReviewDecision';

vi.mock('../src/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/lib/api')>();
  return { ...actual, apiGet: vi.fn() };
});

import { apiGet } from '../src/lib/api';
import { ReviewCard, buildAiSelectedMatch } from '../src/features/importReview/ImportReviewPage';
import type { TargetPreviewState, TrackRow } from '../src/features/importReview/importReviewDecision';

const RG = '11111111-2222-3333-4444-555555555555';
const REL = '66666666-7777-8888-9999-aaaaaaaaaaaa';

const rows: TrackRow[] = [
  ...Array.from({ length: 8 }, (_, i) => ({
    num: i + 1, local_title: `t${i + 1}`, mb_title: `T${i + 1}`, mb_trackid: '', status: 'matched' as const,
    source_path: `/downloads/a/0${i + 1}.flac`,
  })),
  { num: 9, local_title: '', mb_title: 'T9', mb_trackid: '', status: 'missing' },
];

// The backend passed the album and allows the action: on its own this is auto-import ready.
const suggestion: AiSuggestion = {
  mb_valid: true, mb_albumid: REL, representative_mb_albumid: REL, mb_releasegroupid: RG,
  albumartist: 'A', album: 'B', year: 2000, confidence_score: 0.95, identity_validated: true,
  track_match_count: 8, mb_track_count: 9, local_track_count: 8,
  track_mapping: rows as unknown as AiSuggestion['track_mapping'],
  preflight: { ok: true, matches: 8, expected: 9, matching_decision: { action_allowed: true } },
};

const tracks = {
  ok: true, comparison: rows, matched_count: 8, fuzzy_count: 0, extra_count: 0, mb_track_count: 9, local_track_count: 8,
  mb_releasegroupid: RG, selected_release_group_id: RG, representative_release_id: REL, identity_validated: true,
  preflight: { ok: true, matches: 8, expected: 9 },
};

const blockedPreview = {
  status: 'ready', key: 'k', preview: {
    ok: true, safe: false, status: 'blocked', blocked_reasons: ['target folder already holds another album'],
    warnings: [], tracks_to_import_count: 8, real_conflict_count: 1, unmatched_extra_count: 0, tracks: [],
  },
} as unknown as TargetPreviewState;

afterEach(cleanup);

describe('D04 F1: carousel and primary action respect a Blocked target preview', () => {
  it('shows no ready chip, ready text or green box, and labels the disabled primary "Import blocked"', async () => {
    vi.mocked(apiGet).mockResolvedValue(tracks);
    const item = {
      id: 'r1', type: 'pending_ai', status: 'Pending AI', path: '/downloads/a', album: 'B', artist: 'A',
      mb_valid: true, mb_albumid: REL, suggestion,
      evidence: {
        top_candidates: [{ artist: 'A', album: 'B', mb_albumid: REL, mb_releasegroupid: RG, match_total: 0.95, tracks: 9 }],
        deterministic_decision: { auto_import: { eligible: true, reasons: [] } },
      },
    } as unknown as ReviewItem;
    const noop = () => undefined;
    render(
      <MemoryRouter>
        <ReviewCard
          item={item} mbid={RG} selectedMatch={buildAiSelectedMatch(suggestion)} targetPreviewState={blockedPreview}
          manualFocusToken={0}
          onMbidChange={noop} onUseCandidate={noop} onFocusManualEntry={noop} onValidateManualId={noop}
          onClearManualId={noop} onSuggest={noop} onApply={noop} onConfirmImport={noop}
          onDismiss={noop} onDeleteFolder={noop} onCleanupFiles={noop}
        />
      </MemoryRouter>,
    );
    // The carousel has its track comparison.
    await waitFor(() => expect(screen.getByText('8 / 9 tracks matched')).toBeTruthy());

    expect(screen.queryByText(/import ready/i)).toBeNull();
    expect(screen.queryByText('Auto-import eligible')).toBeNull();
    const refused = screen.getAllByText('The match itself passed, but the target path preview refused this import.');
    expect(refused.length).toBeGreaterThanOrEqual(2); // the card summary and the carousel box
    for (const box of refused) expect(box.className).not.toMatch(/emerald/);

    const primary = screen.getByRole('button', { name: 'Import blocked' }) as HTMLButtonElement;
    expect(primary.disabled).toBe(true);
    expect(screen.queryByRole('button', { name: /Import \d+ matched track/ })).toBeNull();

    expect(screen.getByText('8/9 tracks matched').className).not.toMatch(/emerald/);
  });
});

const noop = () => undefined;

function renderCard(item: ReviewItem, mbid: string, selectedMatch: SelectedMatch | undefined, targetPreviewState?: TargetPreviewState) {
  render(
    <MemoryRouter>
      <ReviewCard
        item={item} mbid={mbid} selectedMatch={selectedMatch} targetPreviewState={targetPreviewState}
        manualFocusToken={0}
        onMbidChange={noop} onUseCandidate={noop} onFocusManualEntry={noop} onValidateManualId={noop}
        onClearManualId={noop} onSuggest={noop} onApply={noop} onConfirmImport={noop}
        onDismiss={noop} onDeleteFolder={noop} onCleanupFiles={noop}
      />
    </MemoryRouter>,
  );
}

const importItem = {
  id: 'r1', type: 'pending_ai', status: 'Pending AI', path: '/downloads/a', album: 'B', artist: 'A',
  mb_valid: true, mb_albumid: REL, suggestion,
  evidence: {
    top_candidates: [{ artist: 'A', album: 'B', mb_albumid: REL, mb_releasegroupid: RG, match_total: 0.95, tracks: 9 }],
    deterministic_decision: { auto_import: { eligible: true, reasons: [] } },
  },
} as unknown as ReviewItem;

describe('D04 F2: no ready wording while the target preview is still pending', () => {
  for (const [name, state] of [
    ['loading', { status: 'loading', key: 'k' } as TargetPreviewState],
    ['idle', { status: 'idle', key: '' } as TargetPreviewState],
    ['not requested', undefined],
  ] as const) {
    it(`${name}: neutral waiting text, no ready chip, text or green, and a waiting hint`, async () => {
      vi.mocked(apiGet).mockResolvedValue(tracks);
      renderCard(importItem, RG, buildAiSelectedMatch(suggestion), state);
      await waitFor(() => expect(screen.getByText('8 / 9 tracks matched')).toBeTruthy());

      expect(screen.queryByText(/import ready/i)).toBeNull();
      expect(screen.queryByText('Auto-import eligible')).toBeNull();
      expect(screen.queryByText(/refused/)).toBeNull();
      const waiting = screen.getAllByText('Waiting for the target path preview before this match can import.');
      expect(waiting.length).toBeGreaterThanOrEqual(2); // the card summary and the carousel box
      for (const box of waiting) expect(box.className).not.toMatch(/emerald/);
      expect(screen.getByText('Waiting for the target preview')).toBeTruthy();
      expect(screen.queryByText(/Fix the target path conflict/)).toBeNull();
      expect(screen.getByText(/Wait for the target path preview to finish/)).toBeTruthy();
      expect(screen.getByText('8/9 tracks matched').className).not.toMatch(/emerald/);
    });
  }
});

describe('D04 F3: Missing-IDs cards keep their own action labels', () => {
  it('library album and recording targets are not relabelled "Import blocked"', () => {
    renderCard({ id: 'l1', type: 'library_no_mb', target_kind: 'album', album_id: 7, album: 'B', artist: 'A' } as unknown as ReviewItem, '', undefined);
    expect(screen.getByRole('button', { name: 'Match album' })).toBeTruthy();
    cleanup();
    renderCard({ id: 'l2', type: 'library_no_mb', target_kind: 'item', album_id: 7, item_id: 3, title: 'T', artist: 'A' } as unknown as ReviewItem, '', undefined);
    expect(screen.getByRole('button', { name: 'Attach recording ID' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Import blocked' })).toBeNull();
  });
});
