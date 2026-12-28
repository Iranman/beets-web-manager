import { render } from '@testing-library/react';
import { useState } from 'react';
import { MemoryRouter } from 'react-router';
import { PlaylistsPanel } from '../src/features/playlists/PlaylistsPanel';

/** Workbench > Playlists with ?playlist=/?view= held in state, as Import.tsx holds them in the URL. */
export function PlaylistsHarness({ initial = '', initialView = '' }: { initial?: string; initialView?: string }) {
  const [selected, setSelected] = useState(initial);
  const [view, setView] = useState(initialView);
  return (
    <MemoryRouter>
      <PlaylistsPanel selected={selected} view={view} onSelect={(name, next = '') => { setSelected(name); setView(next); }} />
    </MemoryRouter>
  );
}

export function renderPlaylists(initial = '', initialView = '') {
  return render(<PlaylistsHarness initial={initial} initialView={initialView} />);
}
