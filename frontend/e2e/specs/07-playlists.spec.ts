import { expect, test } from '../fixtures';

// Workbench > Playlists is the one playlist home; the old /playlists page redirects there.
test('/playlists redirects to the Workbench Playlists tab, which opens on the empty list', async ({ page }) => {
  await page.goto('/playlists');
  await expect(page).toHaveURL(/\/import\?tab=playlists$/);
  await expect(page.getByRole('tab', { name: /^Playlists/ })).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByRole('banner').getByRole('link', { name: /^Playlists/ })).toHaveCount(0);
  const main = page.getByRole('main');
  await expect(main.getByText('No playlists have been saved yet')).toBeVisible();
  // Pipeline runs belong to an open playlist.
  await expect(main.getByRole('button', { name: 'Run Pipeline' })).toHaveCount(0);
  await expect(main.getByRole('button', { name: 'Sync All to Plex' })).toBeVisible();
  await main.getByRole('button', { name: /Add or Import Playlist/ }).click();
  await expect(main.getByRole('button', { name: 'Preview Matches' })).toBeDisabled();
});

test('old links keep their playlist: ?playlist= and the Jobs review-row link', async ({ page }) => {
  await page.goto('/playlists?playlist=Gone%20Mix');
  await expect(page).toHaveURL(/\/import\?playlist=Gone\+Mix&tab=playlists$/);
  await expect(page.getByText('No saved playlist is named "Gone Mix"')).toBeVisible();
  await page.goto('/jobs?tab=playlist-repair&playlist=Gone%20Mix');
  await expect(page).toHaveURL(/\/import\?tab=playlists&playlist=Gone%20Mix&view=repair$/);
});

test('a track list previews against the library and marks what is already owned', async ({ page }) => {
  await page.goto('/import?tab=playlists');
  const main = page.getByRole('main');
  await main.getByRole('button', { name: /Add or Import Playlist/ }).click();
  await main.getByRole('textbox', { name: 'Playlist name' }).fill('E2E Mix');
  await main.getByRole('combobox', { name: 'Source', exact: true }).selectOption('text');
  await main.getByRole('textbox', { name: 'Track list' }).fill('Synthetic Aurora - First Light\nNobody Real - Not In Library');
  const parsed = page.waitForResponse((r) => r.url().includes('/api/playlist/parse'));
  await main.getByRole('button', { name: 'Preview Matches' }).click();
  const response = await parsed;
  expect(response.ok()).toBeTruthy();
  const body = (await response.json()) as { matched: { title: string; album: string }[]; missing: { title: string }[] };
  expect(body.matched.map((track) => [track.title, track.album])).toEqual([['First Light', 'Glass Horizons']]);
  expect(body.missing.map((track) => track.title)).toEqual(['Not In Library']);

  await main.getByRole('button', { name: 'Available 1' }).click();
  // Exact: the track-list textarea above holds both lines.
  const owned = main.getByText('Synthetic Aurora - First Light', { exact: true });
  const absent = main.getByText('Nobody Real - Not In Library', { exact: true });
  await expect(owned).toBeVisible();
  await expect(absent).toHaveCount(0);
  await main.getByRole('button', { name: 'Missing 1' }).click();
  await expect(absent).toBeVisible();
  await expect(owned).toHaveCount(0);
  await expect(main.getByRole('button', { name: 'Save Playlist' })).toBeEnabled();
  await expect(main.getByRole('button', { name: 'Save & Download Missing' })).toBeEnabled();

  // A tab switch keeps the half-made playlist (the panel stays mounted).
  await page.getByRole('tab', { name: /^Review Queue/ }).click();
  await page.getByRole('tab', { name: /^Playlists/ }).click();
  await expect(main.getByRole('textbox', { name: 'Playlist name' })).toHaveValue('E2E Mix');
});
