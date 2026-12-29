import { expect, test } from '../fixtures';

// The synthetic library has no cover art at all, so every album and artist frame shows the
// record-store stand-ins. Read-only: browsing only.
const PLACEHOLDERS = '/assets/record-store/placeholders/';

test.describe('artwork placeholders', () => {
  test('the bundled WebPs are served locally as images', async ({ page }) => {
    for (const file of ['album-placeholder-ivory.webp', 'album-placeholder-ivory-small.webp', 'artist-placeholder-oxblood.webp', 'artist-placeholder-oxblood-small.webp']) {
      const response = await page.request.get(`${PLACEHOLDERS}${file}`);
      expect(response.status(), file).toBe(200);
      expect(response.headers()['content-type'], file).toContain('image/webp');
    }
  });

  test('an artist with no art: the oxblood card and ivory jackets with real titles', async ({ page }) => {
    const remote: string[] = [];
    page.on('request', (request) => {
      const url = new URL(request.url());
      if (url.hostname !== '127.0.0.1' && url.hostname !== 'localhost') remote.push(request.url());
    });
    await page.addInitScript(() => {
      localStorage.setItem('library.view', 'grid');
      localStorage.setItem('library.browse', 'list');
    });
    await page.goto('/library');

    // The artist card: the album art route 404s (no art), so the catalogue card stands in.
    const card = page.getByRole('button', { name: /Synthetic Aurora artwork/ });
    const artistCard = card.getByRole('img', { name: 'Synthetic Aurora artwork, no photo' });
    await expect(artistCard).toHaveText('Synthetic Aurora');
    const cardFace = artistCard.locator('.art-ph-face');
    await expect.poll(() => cardFace.evaluate((el) => getComputedStyle(el).backgroundImage)).toContain('artist-placeholder-oxblood');

    await card.click();
    const main = page.getByRole('main');
    await expect(main.getByRole('heading', { name: 'Synthetic Aurora', level: 2 })).toBeVisible();

    const tile = main.getByRole('article').filter({ hasText: 'Glass Horizons' });
    const jacket = tile.getByTestId('sleeve-placeholder');
    await expect(jacket.locator('.art-ph-title')).toHaveText('Glass Horizons');
    await expect(jacket.locator('.art-ph-by')).toHaveText('Synthetic Aurora');
    expect(await jacket.locator('.art-ph-face').evaluate((el) => getComputedStyle(el).backgroundImage)).toContain('album-placeholder-ivory');
    // No old drawing, no lone initial, no broken-image icon.
    await expect(main.locator('.lib-sleeve-initial, .ops-sleeve-blank, .lib-groove')).toHaveCount(0);
    await expect(tile.locator('img')).toHaveCount(0);

    // The title fits inside the jacket (no clipping out of the frame).
    const box = await jacket.boundingBox();
    const text = await jacket.locator('.art-ph-title').boundingBox();
    expect(box && text && text.x >= box.x && text.x + text.width <= box.x + box.width + 0.5).toBeTruthy();

    expect(remote, 'no request leaves the app for a placeholder').toEqual([]);
  });

  test('Cover Flow sleeves without art show the jacket, and the flow still turns over', async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.removeItem('library.view');
      localStorage.removeItem('library.browse');
    });
    await page.goto(`/library?artist=${encodeURIComponent('Synthetic Aurora')}`);
    const albums = page.getByRole('region', { name: 'Albums' });
    const centred = albums.locator('[aria-current="true"]');
    await expect(centred.getByTestId('sleeve-placeholder').first()).toBeVisible();
    await albums.focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('group', { name: /, back cover$/ })).toBeVisible();
    await page.keyboard.press('Escape');
  });
});
