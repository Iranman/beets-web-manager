import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

// Impeccable-polish regression guard (the #853/#855/#859 convention): user-facing
// transient / status / loading / button strings use the real ellipsis "…", never ASCII
// "...". Source-level and display-only, modelled on FirstRunSetupShelf / SettingsTransientGlyphs.
//
// The assertions name the real swept strings (each must now contain "<label>…" and must NOT
// contain "<label>..."). A blanket "no '...' anywhere" would be wrong, not tautological: the
// files legitimately keep ASCII "..." in JS spreads, example URLs and id placeholders. Naming
// the labels keeps the guard meaningful — it fails if any swept string is reverted to ASCII,
// or if a new transient string reuses one of these labels with ASCII dots. Whole-line code
// comments are stripped so a comment that quotes an old label does not mask a real regression.
const read = (rel: string) =>
  readFileSync(resolve(__dirname, '..', 'src', rel), 'utf8').replace(/^\s*\/\/.*$/gm, '');

const SWEPT: Record<string, string[]> = {
  'App.tsx': ['Loading Beets Web Manager'],
  'views/Login.tsx': ['Signing In'],
  'views/Import.tsx': ['Loading', 'Checking the bin'],
  'features/playlists/AddPlaylist.tsx': ['Previewing', 'Saving'],
  'features/playlists/OpenPlaylist.tsx': ['Loading Rows', 'Reviewing'],
  'features/playlists/PlaylistTracks.tsx': ['Saving'],
  'features/playlists/PlaylistsPanel.tsx': ['Syncing to Plex'],
  'features/playlists/SavedPlaylists.tsx': ['Loading saved playlists'],
  'views/Submissions.tsx': [
    'Preparing MusicBrainz track-parser text',
    'Applying MusicBrainz IDs without moving files',
    'fingerprints to AcoustID',
  ],
  'features/acquisition/AcquisitionPanel.tsx': [
    'Starting',
    'Updating in the background',
    'Queuing',
    'Checking yt-dlp status',
    'Updating list',
  ],
  'features/intake/IntakePanel.tsx': [
    'Starting',
    'Pausing',
    'Stopping',
    'Retrying',
    'Recovering',
    'Refreshing',
    '(waiting for output',
    'Previewing',
  ],
  'features/playlists/PlaylistQualityPanel.tsx': [
    'Queueing',
    'Loading Rows',
    'Loading tracks',
  ],
  'features/playlists/PlaylistJobs.tsx': ['Starting', '(starting'],
  'features/artistAlias/ArtistAliasPanel.tsx': ['Merging', 'Rejecting', 'Running'],
};

describe('ellipsis sweep: transient strings use the real ellipsis (impeccable polish)', () => {
  for (const [rel, labels] of Object.entries(SWEPT)) {
    it(`${rel}: swept labels carry "…", never ASCII "..."`, () => {
      const src = read(rel);
      for (const label of labels) {
        expect(src, `${rel}: expected "${label}…" to be present`).toContain(`${label}…`);
        expect(src, `${rel}: ASCII "${label}..." should be gone`).not.toContain(`${label}...`);
      }
    });
  }
});
