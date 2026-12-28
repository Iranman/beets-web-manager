import {
  cleanAllPanel, confirmCleanAll, expect, fileHashes, holdCleanAll, libraryAlbums, releaseCleanAll, root, startFreshCleanAll, test,
} from '../fixtures';

const albumsAndTrackCounts = async (page: import('@playwright/test').Page) =>
  (await libraryAlbums(page)).map((album) => `${album.album}:${album.track_count}`).sort();

test.describe.configure({ mode: 'serial' });
test.afterAll(releaseCleanAll);

const resumeInfo = async (page: import('@playwright/test').Page) =>
  (await (await page.request.get('/api/jobs/maintenance-runner/report?summary=1')).json()) as {
    resumable: boolean;
    resume: { previous_status?: string; next_task?: string; completed_count?: number };
  };

test('start runs on the synthetic library; a second start is impossible while running', async ({ page }) => {
  holdCleanAll();
  await page.goto('/jobs');
  await startFreshCleanAll(page);
  const panel = cleanAllPanel(page);
  await expect(panel.getByText('Running', { exact: true })).toBeVisible();
  await expect(panel.getByRole('button', { name: 'Clean All', exact: true })).toBeDisabled();
  await expect(panel.getByRole('button', { name: 'Stop' })).toBeEnabled();
});

test('Stop cancels and leaves a resumable checkpoint at the next task', async ({ page }) => {
  await page.goto('/jobs');
  const panel = cleanAllPanel(page);
  await panel.getByRole('button', { name: 'Stop' }).click();
  // A cancelled run is never resumed silently: Start fresh is primary, resume is an explicit choice.
  await expect(panel.getByRole('button', { name: 'Resume from Root Folder Repair' })).toBeVisible({ timeout: 30_000 });
  await expect(panel.getByRole('button', { name: 'Start fresh', exact: true })).toBeVisible();
  await expect(panel).toContainText('The last run was cancelled');

  const report = await resumeInfo(page);
  expect(report.resumable).toBe(true);
  expect(report.resume).toMatchObject({ previous_status: 'cancelled', next_task: 'root_folder_repair', completed_count: 2 });
});

test('Resume skips the checkpointed tasks and runs to the end without losing data', async ({ page }) => {
  const filesBefore = fileHashes(root('music'));
  const albumsBefore = await albumsAndTrackCounts(page);

  await page.goto('/jobs');
  const panel = cleanAllPanel(page);
  await panel.getByRole('button', { name: 'Resume from Root Folder Repair' }).click();
  await confirmCleanAll(page, 'Resume from Root Folder Repair');
  const activity = page.locator('section').filter({ has: page.getByRole('heading', { name: 'Current activity' }) });
  await expect(activity).toContainText('Resuming from checkpoint: 2 completed task(s); next: Root Folder Repair');
  await expect(activity).toContainText('Library DB Health Check already complete');

  releaseCleanAll();
  await expect(panel.getByRole('button', { name: 'Stop' })).toHaveCount(0, { timeout: 75_000 });
  await expect(panel.getByRole('button', { name: 'Resume Clean All' })).toHaveCount(0);
  await expect(panel.getByRole('button', { name: 'Clean All', exact: true })).toBeEnabled();
  await expect(panel).toContainText(/Complete/);

  // The clean fixture has nothing to repair: Clean All must not have touched it.
  expect(await albumsAndTrackCounts(page)).toEqual(albumsBefore);
  expect(fileHashes(root('music'))).toEqual(filesBefore);
  expect((await resumeInfo(page)).resumable).toBe(false);
});
