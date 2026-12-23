// QA (PR #899 blocking N1): no Review Queue confirmation may name a folder
// Beets will not use. A preview path is named only when Beets computed it
// (destination_source "beets") for exactly the submitted Release Group and
// edition; a carrier-backed Repair names the existing album's folder.
import { describe, expect, it } from 'vitest';
import type { ReviewItem } from '../src/api/types';
import { applySubmission, confirmImportSubmission } from '../src/features/importReview/ImportReviewPage';
import type { SelectedMatch, TargetPreviewState } from '../src/features/importReview/importReviewDecision';

const RG = '11111111-1111-4111-8111-111111111111';
const REL = '44444444-4444-4444-8444-444444444444';
const WM_PATH = '/music/112/Forever (2020) {wm-layout}';
const CARRIER_PATH = '/music/112/Forever';
const TEMPLATE = /Beets path template/;

const preview: TargetPreviewState = {
  status: 'ready', key: 'k', preview: { album_path: WM_PATH } as never,
};
const snapshot = { mbid: RG, targetPreviewState: preview };
const base = { id: 'i1', type: 'pending_ai', path: '/downloads/112 - Forever', artist: '112', album: 'Forever' };

describe('confirmation destination never shows preview.album_path', () => {
  it('new import', () => {
    const s = applySubmission(base as unknown as ReviewItem, snapshot);
    expect(s.request.kind).toBe('import');
    expect(s.destination).not.toContain(WM_PATH);
    expect(s.destination).toMatch(TEMPLATE);
  });

  it('Confirm match & import', () => {
    const sm = { release_group_id: RG, representative_release_id: REL } as unknown as SelectedMatch;
    const s = confirmImportSubmission(base as unknown as ReviewItem, RG, REL, sm, preview);
    expect(s.destination).not.toContain(WM_PATH);
    expect(s.destination).toMatch(TEMPLATE);
  });

  it('Repair (reimport) without a recovery carrier', () => {
    const s = applySubmission({ ...base, existing_album_id: 7 } as unknown as ReviewItem, snapshot);
    expect(s.request.kind).toBe('reimport');
    expect(s.destination).not.toContain(WM_PATH);
    expect(s.destination).toMatch(TEMPLATE);
  });

  it('Repair (reimport) with a recovery carrier names the existing album folder', () => {
    const item = {
      ...base,
      evidence: { recovery_carrier: { recovery: true, existing_album_id: 7, mb_releasegroupid: RG, release_id: REL, destination_album_path: CARRIER_PATH } },
    };
    const s = applySubmission(item as unknown as ReviewItem, snapshot);
    expect(s.request.kind).toBe('reimport');
    expect(s.destination).toBe(CARRIER_PATH);
  });

  it('Match album', () => {
    const item = { ...base, type: 'library_no_mb', album_id: 9 };
    const s = applySubmission(item as unknown as ReviewItem, snapshot);
    expect(s.request.kind).toBe('match_album');
    expect(s.destination).not.toContain(WM_PATH);
  });
});

describe('confirmation names the folder Beets computed', () => {
  const BEETS_PATH = '/music/112/Forever';
  const beetsPreview = (over: Record<string, unknown> = {}): TargetPreviewState => ({
    status: 'ready', key: 'k',
    preview: {
      destination_source: 'beets', album_path: BEETS_PATH, release_group_id: RG, representative_release_id: REL, ...over,
    } as never,
  });
  const sm = { release_group_id: RG, representative_release_id: REL } as unknown as SelectedMatch;

  it('Confirm match & import shows the Beets-computed folder', () => {
    const s = confirmImportSubmission(base as unknown as ReviewItem, RG, REL, sm, beetsPreview());
    expect(s.destination).toBe(BEETS_PATH);
  });

  it('new import with the selected match shows the Beets-computed folder', () => {
    const s = applySubmission(base as unknown as ReviewItem, { mbid: RG, selectedMatch: sm, targetPreviewState: beetsPreview() });
    expect(s.request.kind).toBe('import');
    expect(s.destination).toBe(BEETS_PATH);
  });

  it('falls back to the generic wording when Beets could not compute it', () => {
    const s = confirmImportSubmission(base as unknown as ReviewItem, RG, REL, sm,
      beetsPreview({ destination_source: 'unavailable', album_path: '' }));
    expect(s.destination).toMatch(TEMPLATE);
  });

  it('falls back when the preview is for another edition', () => {
    const other = '55555555-5555-4555-8555-555555555555';
    const s = confirmImportSubmission(base as unknown as ReviewItem, RG, other, sm, beetsPreview());
    expect(s.destination).toMatch(TEMPLATE);
  });

  it('Repair (reimport) keeps the generic wording even with a Beets preview', () => {
    const s = applySubmission({ ...base, existing_album_id: 7 } as unknown as ReviewItem,
      { mbid: RG, selectedMatch: sm, targetPreviewState: beetsPreview() });
    expect(s.request.kind).toBe('reimport');
    expect(s.destination).toMatch(TEMPLATE);
  });
});
