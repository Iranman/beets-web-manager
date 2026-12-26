import { useCallback, useEffect, useRef, useState } from 'react';
import type { LibraryTrack } from '../types/api';

// Listening on the back cover: one native <audio> element per open sleeve, one track at a time,
// streamed from GET /api/items/<id>/audio (Range-capable, so the browser can seek). The Review
// track comparison reuses it with its own keys and stream URLs (pending, not-imported files).

export type PlaybackStatus = 'idle' | 'loading' | 'playing' | 'paused' | 'error';
/** Anything with a stable key; a Library track (its Beets item id) or a Review file. */
export interface PlayableTrack {
  id: number | string;
}
export interface Playback {
  trackId: number | string | null;
  title: string;
  status: PlaybackStatus;
  error: string;
}

const IDLE: Playback = { trackId: null, title: '', status: 'idle', error: '' };

export function trackAudioUrl(id: number | string) {
  return `/api/items/${encodeURIComponent(String(id))}/audio`;
}

/** A row Beets holds a file for. Tracks only expected (not imported, disk-only) have nothing to stream. */
export function trackIsPlayable(track: LibraryTrack) {
  return Number(track.id) > 0 && !track.disk_only && !['not_imported', 'expected_missing'].includes(String(track.status || ''));
}

function mediaErrorText(audio: HTMLAudioElement | null) {
  // MEDIA_ERR_DECODE: the bytes arrived but the browser cannot play them.
  if (audio?.error?.code === 3) return 'this browser cannot decode the file.';
  return 'the file may be missing on disk or unreadable.';
}

export function useSleevePlayer() {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [playback, setPlayback] = useState<Playback>(IDLE);
  const current = useRef<Playback>(IDLE);
  current.current = playback;

  const update = useCallback((patch: Partial<Playback>) => setPlayback((prev) => ({ ...prev, ...patch })), []);

  /** ``src`` defaults to the Library item stream for ``track.id``. */
  const toggle = useCallback((track: PlayableTrack, title: string, src?: string) => {
    const audio = audioRef.current;
    if (!audio) return;
    const same = current.current.trackId === track.id;
    if (same && (current.current.status === 'playing' || current.current.status === 'loading')) {
      audio.pause();
      return;
    }
    if (!same) {
      audio.src = src ?? trackAudioUrl(track.id);
      setPlayback({ trackId: track.id, title, status: 'loading', error: '' });
    } else {
      update({ status: 'loading', error: '' });
    }
    audio.play().catch((err: unknown) => {
      // A pause() or a switch to another track interrupts play(): not an error.
      if (err instanceof DOMException && err.name === 'AbortError') return;
      if (current.current.trackId !== track.id) return;
      const blocked = err instanceof DOMException && err.name === 'NotAllowedError';
      update({ status: 'error', error: blocked ? 'the browser blocked playback. Press play again.' : mediaErrorText(audio) });
    });
  }, [update]);

  /** Stop and forget the track (another album opened, or the sleeve closed). */
  const reset = useCallback(() => {
    audioRef.current?.pause();
    setPlayback(IDLE);
  }, []);
  useEffect(() => () => audioRef.current?.pause(), []);

  const audio = (
    <audio
      ref={audioRef}
      preload="none"
      hidden
      onWaiting={() => update({ status: 'loading' })}
      onPlaying={() => {
        // One track at a time on the page, even with several players open (Review cards).
        document.querySelectorAll('audio').forEach((other) => { if (other !== audioRef.current) other.pause(); });
        update({ status: 'playing', error: '' });
      }}
      onPause={() => {
        if (current.current.status !== 'error') update({ status: 'paused' });
      }}
      onEnded={() => setPlayback(IDLE)}
      onError={() => {
        if (current.current.trackId !== null) update({ status: 'error', error: mediaErrorText(audioRef.current) });
      }}
    />
  );
  return { playback, toggle, reset, audio };
}

function PlayGlyph({ status }: { status: PlaybackStatus }) {
  if (status === 'loading') {
    return (
      <svg aria-hidden="true" className="sleeve-play-glyph is-loading" viewBox="0 0 16 16">
        <circle cx="8" cy="8" r="6" className="sleeve-play-track" />
        <path d="M8 2a6 6 0 0 1 6 6" className="sleeve-play-arc" />
      </svg>
    );
  }
  if (status === 'playing') {
    return (
      <svg aria-hidden="true" className="sleeve-play-glyph" viewBox="0 0 16 16">
        <rect x="4" y="3" width="2.75" height="10" rx="0.5" />
        <rect x="9.25" y="3" width="2.75" height="10" rx="0.5" />
      </svg>
    );
  }
  return (
    <svg aria-hidden="true" className="sleeve-play-glyph" viewBox="0 0 16 16">
      <path d="M5 3.25v9.5a.5.5 0 0 0 .76.43l7.6-4.75a.5.5 0 0 0 0-.86l-7.6-4.75A.5.5 0 0 0 5 3.25Z" />
    </svg>
  );
}

/** The per-track play/pause control, printed in the sleeve ink. */
export function SleevePlayButton<T extends PlayableTrack>({
  track,
  title,
  missing,
  playback,
  onToggle,
  playable,
  src,
}: {
  track: T;
  title: string;
  missing: boolean;
  playback: Playback;
  onToggle: (track: T, title: string, src?: string) => void;
  /** Default: trackIsPlayable, for a Library track. */
  playable?: boolean;
  src?: string;
}) {
  if (!(playable ?? trackIsPlayable(track as unknown as LibraryTrack))) {
    return <span aria-hidden="true" className="sleeve-play-spacer" />;
  }
  const mine = playback.trackId === track.id;
  const status: PlaybackStatus = mine ? playback.status : 'idle';
  const label = missing
    ? `${title}: file missing on disk, cannot play`
    : status === 'playing' ? `Pause ${title}`
    : status === 'loading' ? `Loading ${title}, press to stop`
    : `Play ${title}`;
  return (
    <button
      aria-label={label}
      className="sleeve-play"
      data-status={status}
      disabled={missing}
      type="button"
      onClick={() => onToggle(track, title, src)}
    >
      <span aria-hidden="true" className="sleeve-play-disc"><PlayGlyph status={status} /></span>
    </button>
  );
}

/** What is playing, in words: always present so screen readers hear changes; visible when it says something. */
export function SleeveNowPlaying({ playback }: { playback: Playback }) {
  const { status, title, error } = playback;
  const text = status === 'error' ? `Could not play ${title}: ${error}`
    : status === 'loading' ? `Loading ${title}…`
    : status === 'playing' ? `Playing ${title}`
    : status === 'paused' ? `Paused ${title}`
    : '';
  return (
    <p aria-live="polite" className={status === 'error' ? 'sleeve-now is-error' : 'sleeve-now'} role="status">
      {text}
    </p>
  );
}
