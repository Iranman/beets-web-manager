import { cleanup, fireEvent, render } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { SleeveArt, albumArtSources, jobArtSources } from '../src/components/SleeveArt';
import type { Job } from '../src/types/api';

afterEach(cleanup);

const RGID = '11111111-1111-4111-8111-111111111111';

describe('albumArtSources', () => {
  it('uses only the existing art endpoints, in order', () => {
    expect(albumArtSources({ coverArtUrl: `/api/release-art-cache/${RGID}?v=1`, albumId: 7, diskArtPath: '/music/a b/cover.jpg' })).toEqual([
      `/api/release-art-cache/${RGID}?v=1`,
      '/api/albums/7/art',
      '/api/disk-art?path=%2Fmusic%2Fa%20b%2Fcover.jpg',
    ]);
  });

  it('never guesses a release-art-cache URL from a release-group ID', () => {
    // Was: /api/release-art-cache/<rgid> for every row, a 404 whenever the art was never cached.
    expect(albumArtSources({ releaseGroupId: RGID })).toEqual([]);
    expect(albumArtSources({ albumId: 7, releaseGroupId: RGID })).toEqual(['/api/albums/7/art']);
  });

  it('job art: the cover GET /api/jobs reports, then the library album, nothing otherwise', () => {
    const job = (extra: Partial<Job>) => ({ job_id: 'j', label: 'l', status: 'running', created_at: 0, ...extra }) as Job;
    expect(jobArtSources(job({ metadata: { mb_releasegroupid: RGID } }))).toEqual([]);
    expect(jobArtSources(job({ metadata: { mb_releasegroupid: RGID, album_id: 3 }, cover_art_url: `/api/release-art-cache/${RGID}?v=2` })))
      .toEqual([`/api/release-art-cache/${RGID}?v=2`, '/api/albums/3/art']);
    expect(jobArtSources(job({ metadata: { existing_album_id: 5 } }))).toEqual(['/api/albums/5/art']);
    expect(jobArtSources(null)).toEqual([]);
  });

  it('skips ids that name no album and malformed release groups', () => {
    expect(albumArtSources({ albumId: 0, releaseGroupId: 'not-an-mbid' })).toEqual([]);
    expect(albumArtSources({})).toEqual([]);
  });
});

describe('SleeveArt', () => {
  it('lazy-loads at a fixed size and falls back to the next source, then the ivory jacket', () => {
    const { container } = render(<SleeveArt size={40} sources={['/a', '/b']} />);
    const img = () => container.querySelector('img');
    expect(img()?.getAttribute('src')).toBe('/a');
    expect(img()?.getAttribute('loading')).toBe('lazy');
    expect(img()?.getAttribute('width')).toBe('40');
    fireEvent.error(img()!);
    expect(img()?.getAttribute('src')).toBe('/b');
    fireEvent.error(img()!);
    expect(img()).toBeNull();
    expect(container.querySelector('[data-testid="sleeve-placeholder"]')).toBeTruthy();
    expect(container.querySelector('svg')).toBeNull();
  });

  it('is decorative unless given alt text', () => {
    const { container } = render(<SleeveArt size={40} sources={[]} />);
    expect(container.firstElementChild?.getAttribute('aria-hidden')).toBe('true');
  });
});
