import { expect, libraryAlbums, test } from '../fixtures';

// These specs walk the artist List and the album Grid. Crates and Cover Flow are the defaults and
// have their own walkthrough at the end of this file.
test.describe('list and grid', () => {
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem('library.view', 'grid');
    localStorage.setItem('library.browse', 'list');
  });
});

test('search narrows artists; clearing brings them back', async ({ page }) => {
  await page.goto('/library');
  const search = page.getByRole('textbox', { name: 'Search' });
  await search.fill('Flight Recorder');
  await expect(page.getByRole('button', { name: /The Test Pilots artwork/ })).toBeVisible();
  await expect(page.getByRole('button', { name: /Synthetic Aurora artwork/ })).toHaveCount(0);
  await search.fill('');
  await expect(page.getByRole('button', { name: /Synthetic Aurora artwork/ })).toBeVisible();
});

test('letter index filters artists and disables letters with none', async ({ page }) => {
  await page.goto('/library');
  await expect(page.getByRole('button', { name: 'Q', exact: true })).toBeDisabled();
  await page.getByRole('button', { name: 'T', exact: true }).click();
  await expect(page.getByRole('button', { name: /The Test Pilots artwork/ })).toBeVisible();
  await expect(page.getByRole('button', { name: /Unknown Quantity artwork/ })).toHaveCount(0);
});

test('artist page lists that artist\'s albums with the right counts', async ({ page }) => {
  await page.goto('/library');
  await page.getByRole('button', { name: /Synthetic Aurora artwork/ }).click();
  const main = page.getByRole('main');
  await expect(main.getByRole('heading', { name: 'Synthetic Aurora', level: 2 })).toBeVisible();
  const cards = main.getByRole('article');
  await expect(cards).toHaveCount(2);
  await expect(cards.filter({ hasText: 'Glass Horizons' })).toContainText('3 tracks');
  await expect(cards.filter({ hasText: 'Static Bloom' })).toContainText('2 tracks');

  await main.getByRole('button', { name: 'Artists', exact: true }).click();
  await expect(page.getByRole('button', { name: /The Test Pilots artwork/ })).toBeVisible();
});

test('album details show the tracks stored in Beets, with canonical release-group identity', async ({ page }) => {
  await page.goto('/library');
  await page.getByRole('button', { name: /Synthetic Aurora artwork/ }).click();
  await page.getByRole('article').filter({ hasText: 'Glass Horizons' }).getByRole('button', { name: 'Open Glass Horizons' }).click();
  const dialog = page.getByRole('group', { name: 'Glass Horizons, back cover' });
  await expect(dialog.getByText('3 tracks', { exact: true })).toBeVisible();
  // One disc: no invented Side A / Side B headings.
  await expect(dialog.getByRole('heading', { name: /^Side / })).toHaveCount(0);
  for (const title of ['First Light', 'Paper Moons', 'Long Exposure']) {
    await expect(dialog.getByText(title)).toBeVisible();
  }
  await dialog.getByRole('button', { name: 'Flip to cover' }).click();
  await expect(dialog).toHaveCount(0);

  const album = (await libraryAlbums(page)).find((candidate) => candidate.album === 'Glass Horizons');
  expect(album?.mb_releasegroupid).toBe('11111111-1111-4111-8111-111111111111');
});

test('a track plays from the back cover through the item stream, one at a time', async ({ page }) => {
  await page.goto('/library');
  await page.getByRole('button', { name: /Synthetic Aurora artwork/ }).click();
  await page.getByRole('article').filter({ hasText: 'Glass Horizons' }).getByRole('button', { name: 'Open Glass Horizons' }).click();
  const dialog = page.getByRole('group', { name: 'Glass Horizons, back cover' });
  await expect(dialog.locator('audio')).toHaveCount(1);
  const stream = page.waitForResponse((res) => /\/api\/items\/\d+\/audio$/.test(new URL(res.url()).pathname));
  await dialog.getByRole('button', { name: 'Play First Light' }).click();
  expect([200, 206]).toContain((await stream).status());
  // The fixture track is one second long: it advances, then ends and the control returns to Play.
  await expect.poll(() => dialog.locator('audio').evaluate((el: HTMLAudioElement) => el.currentTime)).toBeGreaterThan(0);
  await expect(dialog.getByRole('button', { name: 'Play First Light' })).toBeVisible();
  await expect(dialog.getByRole('button', { name: 'Play Paper Moons' })).toBeEnabled();
  await dialog.getByRole('button', { name: 'Flip to cover' }).click();
  await expect(dialog).toHaveCount(0);
});

// Desktop and tablet (touch included) keep the text; phones, held either way, get the icon.
for (const [width, height, hasTouch, iconOnly] of [
  [1440, 900, false, false],
  [1024, 768, true, false],
  [390, 844, false, true],
  [844, 390, true, true],
] as const) {
  test.describe(`${width}x${height}${hasTouch ? ' touch' : ''}`, () => {
  test.use({ viewport: { width, height }, hasTouch });
  test(`flip button: ${iconOnly ? 'icon only with a 44px target' : 'the "Flip to cover" text'}`, async ({ page }, info) => {
    await page.goto('/library');
    // The touch cases really emulate a coarse pointer, so the tablet case covers the QA F1 regression.
    expect(await page.evaluate(() => matchMedia('(pointer: coarse)').matches)).toBe(hasTouch);
    await page.getByRole('button', { name: /Synthetic Aurora artwork/ }).click();
    await page.getByRole('article').filter({ hasText: 'Glass Horizons' }).getByRole('button', { name: 'Open Glass Horizons' }).click();
    const dialog = page.getByRole('group', { name: 'Glass Horizons, back cover' });
    // The same accessible name and tooltip at every size.
    const flip = dialog.getByRole('button', { name: 'Flip to cover' });
    await expect(flip).toHaveAttribute('title', 'Flip to cover');
    await expect(dialog.getByText('First Light')).toBeVisible();
    await page.screenshot({ path: info.outputPath(`flip-${width}x${height}.png`) });
    const label = await flip.locator('.sleeve-flip-label').boundingBox();
    const icon = flip.locator('.sleeve-flip-icon');
    if (iconOnly) {
      await expect(icon).toBeVisible();
      expect(label!.width).toBeLessThanOrEqual(1);
      // Layout size, which the sleeve's lift animation (a scale transform) does not shrink.
      const size = await flip.evaluate((el: HTMLElement) => [el.offsetWidth, el.offsetHeight]);
      expect(Math.min(...size)).toBeGreaterThanOrEqual(44);
      // And on screen, once the lift has settled.
      await expect.poll(async () => { const b = (await flip.boundingBox())!; return Math.min(b.width, b.height); }).toBeGreaterThanOrEqual(44);
    } else {
      await expect(icon).toBeHidden();
      expect(label!.width).toBeGreaterThan(40);
    }
    await flip.click();
    await expect(dialog).toHaveCount(0);
  });
  });
}

test('album without IDs shows no issue marker or fix link in Library, and appears under Missing IDs', async ({ page }) => {
  await page.goto('/library');
  const main = page.getByRole('main');
  // Role-agnostic: no button, link or text offering a fix anywhere on the page.
  await expect(main).not.toContainText(/Missing MusicBrainz IDs|Manage on Import/);
  await page.getByRole('button', { name: /Unknown Quantity artwork/ }).click();
  const tile = page.getByRole('article').filter({ hasText: 'Untagged Sessions' });
  await expect(tile).not.toContainText(/Needs IDs|review/);
  await expect(tile.getByRole('button')).toHaveCount(1);
  await tile.getByRole('button', { name: 'Open Untagged Sessions' }).click();
  const dialog = page.getByRole('group', { name: 'Untagged Sessions, back cover' });
  await expect(dialog).not.toContainText(/Manage on Import|Missing MusicBrainz IDs|Needs IDs|Review information/);
  await dialog.getByRole('button', { name: 'Flip to cover' }).click();
  await expect(dialog).toHaveCount(0);
  await page.goto('/import?tab=missing-ids');
  await expect(page.getByRole('main')).toContainText('Untagged Sessions');
  await expect(page.getByRole('main')).not.toContainText('Glass Horizons');
});
});

test.describe('record store crates and Cover Flow (defaults)', () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.removeItem('library.view');
      localStorage.removeItem('library.browse');
    });
  });

  test('crates open by initial, a divider card opens the artist, and Back returns to the crate', async ({ page }) => {
    await page.goto('/library');
    const crates = page.getByRole('region', { name: 'Browse artists by initial' });
    await expect(crates.getByRole('button', { name: /^Q: no artists$/ })).toBeDisabled();
    await crates.getByRole('button', { name: /^S: \d+ artists?$/ }).click();
    await expect(page).toHaveURL(/[?&]letter=S/);
    await expect(page.getByRole('heading', { name: 'Artists — S' })).toBeVisible();
    await page.getByTestId('artist-divider').filter({ hasText: 'Synthetic Aurora' }).click();
    await expect(page.getByRole('region', { name: 'Albums' })).toBeVisible();
    await page.goBack();
    await expect(page.getByRole('heading', { name: 'Artists — S' })).toBeVisible();
    await page.reload();
    await expect(page.getByRole('heading', { name: 'Artists — S' })).toBeVisible();
    await page.getByRole('button', { name: /All crates/ }).click();
    await expect(crates).toBeVisible();
  });

  test('the centred sleeve turns over in place to its tracklist and lays face up again', async ({ page }) => {
    await page.goto(`/library?artist=${encodeURIComponent('Synthetic Aurora')}`);
    const albums = page.getByRole('region', { name: 'Albums' });
    const centred = albums.locator('[aria-current="true"]');
    const before = await centred.getAttribute('aria-label');
    await albums.focus();
    await page.keyboard.press('Enter');
    const back = page.getByRole('group', { name: /, back cover$/ });
    await expect(back.getByRole('region', { name: 'Tracklist' })).toBeVisible();
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(centred).toHaveAttribute('aria-label', before ?? '');
    await page.keyboard.press('Escape');
    await expect(back).toHaveCount(0);
    await expect(albums).toBeVisible();
  });
});

test.describe('Grid opens the album in Cover Flow, turned over', () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('library.view', 'grid');
      localStorage.setItem('library.browse', 'list');
    });
  });

  test('Grid -> Cover Flow (flipped) -> Grid keeps the search, the sort and the scroll position', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 600 });
    await page.goto(`/library?artist=${encodeURIComponent('Synthetic Aurora')}`);
    const search = page.getByRole('textbox', { name: 'Search' });
    await search.fill('Glass');
    const tile = page.getByRole('article').filter({ hasText: 'Glass Horizons' });
    await expect(page.getByRole('article')).toHaveCount(1);
    await tile.scrollIntoViewIfNeeded();
    await page.evaluate(() => window.scrollBy(0, 120));
    const scrollBefore = await page.evaluate(() => window.scrollY);

    await tile.getByRole('button', { name: 'Open Glass Horizons' }).click();
    const back = page.getByRole('group', { name: 'Glass Horizons, back cover' });
    await expect(back.getByRole('region', { name: 'Tracklist' })).toBeVisible();
    await expect(page).toHaveURL(/[?&]from=grid/);
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(page.getByRole('group', { name: 'Library view' }).getByRole('button', { name: 'Cover Flow' })).toHaveAttribute('aria-pressed', 'true');

    await page.getByRole('button', { name: /Back to Grid/ }).click();
    await expect(page).not.toHaveURL(/from=grid/);
    await expect(search).toHaveValue('Glass');
    await expect(page.getByRole('article')).toHaveCount(1);
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(scrollBefore);

    // Browser Back works the same way.
    await tile.getByRole('button', { name: 'Open Glass Horizons' }).click();
    await expect(back).toBeVisible();
    await page.goBack();
    await expect(page.getByRole('button', { name: 'Open Glass Horizons' })).toBeVisible();
    await expect(search).toHaveValue('Glass');
    expect(await page.evaluate(() => localStorage.getItem('library.view'))).toBe('grid');
  });
});
