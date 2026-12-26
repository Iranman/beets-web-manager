import { useEffect, useState } from 'react';
import type { Job } from '../types/api';

/**
 * Art URLs to try in order, from the existing endpoints only. Empty when the data names no album.
 * Never a guessed /api/release-art-cache URL: that 404s whenever the art was never cached. Pass the
 * `coverArtUrl` the API reports for cached art instead; `/api/albums/<id>/art` already falls back
 * to the release-art cache for a library album.
 */
export function albumArtSources({
  coverArtUrl,
  albumId,
  diskArtPath,
}: {
  coverArtUrl?: string | null;
  albumId?: number | string | null;
  /** Ignored (the guess is gone). ponytail: kept only so Import.tsx (held by #909) still compiles; drop with it. */
  releaseGroupId?: string | null;
  diskArtPath?: string | null;
}) {
  const out: string[] = [];
  if (coverArtUrl) out.push(coverArtUrl);
  if (albumId !== undefined && albumId !== null && String(albumId).trim() && Number(albumId) > 0) out.push(`/api/albums/${encodeURIComponent(String(albumId))}/art`);
  if (diskArtPath) out.push(`/api/disk-art?path=${encodeURIComponent(diskArtPath)}`);
  return out;
}

/** A job's sleeve: the cached cover GET /api/jobs reports, then its library album's art. */
export function jobArtSources(job: Job | null | undefined): string[] {
  const meta = job?.metadata;
  return albumArtSources({
    coverArtUrl: job?.cover_art_url,
    albumId: meta ? ((meta.existing_album_id ?? meta.album_id) as number | string | undefined) : null,
  });
}

/**
 * A record sleeve: the album's cover when one loads, otherwise an authored blank sleeve with a
 * record peeking out. Fixed square size so nothing shifts while art loads. Decorative by default
 * (alt=""): the album name is always printed beside it.
 */
export function SleeveArt({
  sources,
  size,
  alt = '',
  className = '',
}: {
  sources: string[];
  size: number;
  alt?: string;
  className?: string;
}) {
  const key = sources.join('|');
  const [index, setIndex] = useState(0);
  useEffect(() => setIndex(0), [key]);
  const src = sources[index];
  return (
    <span className={`ops-sleeve ${className}`} style={{ width: size, height: size }} aria-hidden={alt ? undefined : true}>
      {src ? (
        <img
          alt={alt}
          className="ops-sleeve-img"
          decoding="async"
          height={size}
          loading="lazy"
          src={src}
          width={size}
          onError={() => setIndex((value) => value + 1)}
        />
      ) : (
        <BlankSleeve />
      )}
    </span>
  );
}

/** Sleeve paper with a record half out of it: the stand-in when no cover exists. */
export function BlankSleeve() {
  return (
    <svg aria-hidden="true" className="ops-sleeve-blank" viewBox="0 0 64 64" preserveAspectRatio="xMidYMid slice">
      <circle cx="44" cy="32" r="24" className="ops-vinyl" />
      <circle cx="44" cy="32" r="19" className="ops-groove" />
      <circle cx="44" cy="32" r="14" className="ops-groove" />
      <circle cx="44" cy="32" r="7" className="ops-label" />
      <rect x="0" y="0" width="40" height="64" className="ops-paper" />
      <path d="M6 50h22M6 55h14" className="ops-print" />
    </svg>
  );
}
