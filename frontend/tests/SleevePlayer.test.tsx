import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SleeveNowPlaying, SleevePlayButton, trackIsPlayable, useSleevePlayer } from '../src/components/SleevePlayer';
import type { LibraryTrack } from '../src/types/api';

const track = (id: number, extra: Partial<LibraryTrack> = {}) =>
  ({ id, title: `Song ${id}`, track: id, disc: 1, path: `/music/${id}.flac`, mb_trackid: '', ok: true, missing: false, ...extra }) as LibraryTrack;

function Harness({ tracks }: { tracks: LibraryTrack[] }) {
  const player = useSleevePlayer();
  return (
    <div>
      {tracks.map((t) => (
        <SleevePlayButton key={t.id} missing={t.missing} playback={player.playback} title={t.title} track={t} onToggle={player.toggle} />
      ))}
      <SleeveNowPlaying playback={player.playback} />
      {player.audio}
    </div>
  );
}

let play: ReturnType<typeof vi.fn>;
let pause: ReturnType<typeof vi.fn>;

beforeEach(() => {
  play = vi.fn(() => Promise.resolve());
  pause = vi.fn();
  Object.defineProperty(HTMLMediaElement.prototype, 'play', { configurable: true, value: play });
  Object.defineProperty(HTMLMediaElement.prototype, 'pause', { configurable: true, value: pause });
});
afterEach(cleanup);

const audioEl = (c: HTMLElement) => c.querySelector('audio') as HTMLAudioElement;

describe('SleevePlayer', () => {
  it('uses one audio element and plays one track at a time from the item stream', () => {
    const { container } = render(<Harness tracks={[track(1), track(2)]} />);
    expect(container.querySelectorAll('audio')).toHaveLength(1);
    expect(audioEl(container).getAttribute('preload')).toBe('none');

    fireEvent.click(screen.getByRole('button', { name: 'Play Song 1' }));
    expect(audioEl(container).getAttribute('src')).toBe('/api/items/1/audio');
    expect(screen.getByRole('status').textContent).toBe('Loading Song 1…');
    act(() => { fireEvent.playing(audioEl(container)); });
    expect(screen.getByRole('button', { name: 'Pause Song 1' })).toBeTruthy();
    expect(screen.getByRole('status').textContent).toBe('Playing Song 1');

    // Another track replaces the first; only one can be playing.
    fireEvent.click(screen.getByRole('button', { name: 'Play Song 2' }));
    expect(audioEl(container).getAttribute('src')).toBe('/api/items/2/audio');
    act(() => { fireEvent.playing(audioEl(container)); });
    expect(screen.getByRole('button', { name: 'Play Song 1' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Pause Song 2' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Pause Song 2' }));
    expect(pause).toHaveBeenCalled();
    act(() => { fireEvent.pause(audioEl(container)); });
    expect(screen.getByRole('status').textContent).toBe('Paused Song 2');
  });

  it('shows a stream failure in words', () => {
    const { container } = render(<Harness tracks={[track(3)]} />);
    fireEvent.click(screen.getByRole('button', { name: 'Play Song 3' }));
    act(() => { fireEvent.error(audioEl(container)); });
    expect(screen.getByRole('status').textContent).toBe('Could not play Song 3: the file may be missing on disk or unreadable.');
    expect(screen.getByRole('button', { name: 'Play Song 3' })).toBeTruthy();
  });

  it('disables a track whose file is missing on disk and names why', () => {
    render(<Harness tracks={[track(4, { missing: true, status: 'missing_file' })]} />);
    const button = screen.getByRole('button', { name: 'Song 4: file missing on disk, cannot play' }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    expect(play).not.toHaveBeenCalled();
  });

  it('offers no control for rows Beets holds no file for', () => {
    expect(trackIsPlayable(track(5, { status: 'not_imported' }))).toBe(false);
    expect(trackIsPlayable(track(0))).toBe(false);
    expect(trackIsPlayable(track(6, { disk_only: true }))).toBe(false);
    expect(trackIsPlayable(track(7, { status: 'imported' }))).toBe(true);
    render(<Harness tracks={[track(5, { status: 'not_imported' })]} />);
    expect(screen.queryByRole('button')).toBeNull();
  });
});
