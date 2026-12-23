import { describe, expect, it } from 'vitest';
import { isFailedReviewTrack, isWaitingImportTrack } from '../src/features/playlists/playlistShared';
import type { PlaylistTrack } from '../src/api/types';

const track = (extra: Partial<PlaylistTrack>): PlaylistTrack => ({ artist: 'A', title: 'T', ...extra } as PlaylistTrack);

describe('playlist track groups follow the server', () => {
  it('puts a staged row with an old failure reason in Waiting Import only', () => {
    const row = track({ pipeline_status: 'downloaded', staged_path: '/dl/t.flac', failure_reason: 'no source' });
    expect(isWaitingImportTrack(row)).toBe(true);
    expect(isFailedReviewTrack(row)).toBe(false);
  });

  it('keeps failed and review rows in Failed/Review', () => {
    expect(isFailedReviewTrack(track({ pipeline_status: 'failed' }))).toBe(true);
    expect(isFailedReviewTrack(track({ pipeline_status: 'missing', failure_reason: 'no source' }))).toBe(true);
    expect(isFailedReviewTrack(track({ pipeline_status: 'review_required' }))).toBe(true);
    expect(isWaitingImportTrack(track({ pipeline_status: 'failed' }))).toBe(false);
  });
});
