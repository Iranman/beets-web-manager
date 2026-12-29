import { useState, type ReactNode, type SyntheticEvent } from 'react';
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
 * The record-store stand-ins, bundled with the app (served from /assets/, never fetched remotely).
 * Presentation only: never written to tags, files, Plex or MusicBrainz, and never counted as art.
 */
const PLACEHOLDER_DIR = '/assets/record-store/placeholders';
export const ARTWORK_PLACEHOLDERS = {
  album: `${PLACEHOLDER_DIR}/album-placeholder-ivory.webp`,
  albumSmall: `${PLACEHOLDER_DIR}/album-placeholder-ivory-small.webp`,
  artist: `${PLACEHOLDER_DIR}/artist-placeholder-oxblood.webp`,
  artistSmall: `${PLACEHOLDER_DIR}/artist-placeholder-oxblood-small.webp`,
} as const;

/**
 * The first source that has not failed, or '' once every one has (show the placeholder then).
 * Failures belong to one list of URLs: a new or cache-busted URL starts again from the first, so
 * real art that appears later replaces the placeholder. Each source fails at most once, so a broken
 * URL can never loop; an error from an <img> whose src has already moved on is ignored.
 */
export function useArtSource(sources: ReadonlyArray<string | null | undefined>) {
  const list = sources.filter((s): s is string => Boolean(s && s.trim()));
  const key = list.join('\n');
  const [failed, setFailed] = useState({ key, count: 0 });
  const count = failed.key === key ? failed.count : 0;
  const src = list[count] ?? '';
  const onError = (event: SyntheticEvent<HTMLImageElement>) => {
    if (event.currentTarget.getAttribute('src') !== src) return;
    setFailed({ key, count: count + 1 });
  };
  return { src, onError };
}

/**
 * Real art first, then `fallback`. While a real image loads the frame shows its plain ground (no
 * placeholder flash); the frame's size is set by the caller, so nothing shifts when art arrives.
 */
export function Artwork({
  src,
  fallbackSrc = '',
  label,
  fallback,
  className = '',
}: {
  src: string;
  fallbackSrc?: string;
  label: string;
  fallback: ReactNode;
  className?: string;
}) {
  const art = useArtSource([src, fallbackSrc]);
  return (
    <div className={`flex shrink-0 items-center justify-center overflow-hidden bg-graphite-900 ${className}`}>
      {art.src ? (
        <img alt={label} className="h-full w-full object-cover" decoding="async" loading="lazy" src={art.src} onError={art.onError} />
      ) : (
        fallback
      )}
    </div>
  );
}

// East Asian wide characters take about two Latin widths.
const WIDE_CHAR = /[\u1100-\u115f\u2e80-\ua4cf\uac00-\ud7a3\uf900-\ufaff\ufe30-\ufe4f\uff00-\uff60\uffe0-\uffe6]/u;

/** A fixed type size step for the printed name, from its length only: the same name always sets the same way. */
export function printScale(text: string): 'xs' | 's' | 'm' | 'l' | 'xl' {
  let width = 0;
  for (const ch of text) width += WIDE_CHAR.test(ch) ? 2 : 1;
  if (width <= 3) return 'xs';
  if (width <= 8) return 's';
  if (width <= 18) return 'm';
  if (width <= 40) return 'l';
  return 'xl';
}

/**
 * No cover: the ivory stock jacket with the real title printed in tobacco ink and the artist as a
 * quieter second line where there is room (both hide on thumbnails, where the label beside the
 * sleeve already names the album). Text is live and decorative: the screen reader hears
 * "No cover art", and the title from the control around it.
 */
export function AlbumPlaceholder({ title = '', artist = '' }: { title?: string; artist?: string }) {
  const name = title.trim();
  const by = artist.trim();
  return (
    <span className="art-ph art-ph-album" data-testid="sleeve-placeholder">
      <span className="art-ph-face">
        {name ? (
          <span aria-hidden="true" className="art-ph-print">
            <span className="art-ph-title" data-scale={printScale(name)} dir="auto">{name}</span>
            {by ? <span className="art-ph-by" dir="auto">{by}</span> : null}
          </span>
        ) : null}
      </span>
      <span className="sr-only">No cover art</span>
    </span>
  );
}

/**
 * No artist photo: the oxblood catalogue card with the real name in warm ivory. Never a face, a
 * silhouette or invented details. Named as an image so a card named by its art reads the same.
 */
export function ArtistPlaceholder({ name = '', label }: { name?: string; label: string }) {
  const shown = name.trim();
  return (
    <span aria-label={label} className="art-ph art-ph-artist" data-testid="artist-placeholder" role="img">
      <span className="art-ph-face">
        {shown ? (
          <span className="art-ph-print">
            <span className="art-ph-title" data-scale={printScale(shown)} dir="auto">{shown}</span>
          </span>
        ) : null}
      </span>
    </span>
  );
}

/**
 * A record sleeve at a fixed square size: the album's cover when one loads, otherwise the ivory
 * jacket. Decorative by default (alt=""): the album name is always printed beside it.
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
  const art = useArtSource(sources);
  return (
    <span className={`ops-sleeve ${className}`} style={{ width: size, height: size }} aria-hidden={alt ? undefined : true}>
      {art.src ? (
        <img
          alt={alt}
          className="ops-sleeve-img"
          decoding="async"
          height={size}
          loading="lazy"
          src={art.src}
          width={size}
          onError={art.onError}
        />
      ) : (
        <AlbumPlaceholder />
      )}
    </span>
  );
}
