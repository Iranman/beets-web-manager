import { describe, expect, it } from 'vitest';
import { queueArtSources } from '../src/views/Submissions';
import type { ReviewItem } from '../src/api/types';

const RGID = '11111111-1111-4111-8111-111111111111';

describe('queueArtSources', () => {
  it('never guesses a release-art-cache URL for a row the server reports no cached art for', () => {
    const row = { id: 'pending:/d/a', type: 'pending_ai', mb_releasegroupid: RGID } as ReviewItem;
    expect(queueArtSources(row)).toEqual([]);
  });

  it('uses the cached cover the server reports, then the library album art', () => {
    const row = { id: 'x', type: 'pending_ai', mb_releasegroupid: RGID, album_id: 7,
      cover_art_url: `/api/release-art-cache/${RGID}?v=1` } as ReviewItem;
    expect(queueArtSources(row)).toEqual([`/api/release-art-cache/${RGID}?v=1`, '/api/albums/7/art']);
    expect(queueArtSources(null, 9)).toEqual(['/api/albums/9/art']);
  });
});
