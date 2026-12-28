import {
  cleanAllPanel, expect, fileHashes, holdCleanAll, libraryAlbums, releaseCleanAll, root, startFreshCleanAll, test,
} from '../fixtures';

test.afterAll(releaseCleanAll);

// Artist Folder Merge only previews inside Clean All (artist_consolidation_v1): it plans Preview transactions,
// moves nothing, and the moves wait for an explicit apply of those transactions.
test('Clean All finishes; Artist Folder Merge only previews and moves nothing', async ({ page }) => {
  test.setTimeout(120_000);
  expect((await libraryAlbums(page)).map((album) => album.album)).toContain('Review Album');
  const filesBefore = fileHashes(root('music'));
  holdCleanAll();
  await page.goto('/jobs');
  const jobId = await startFreshCleanAll(page);
  releaseCleanAll();

  const panel = cleanAllPanel(page);
  await expect(panel.getByRole('button', { name: 'Stop' })).toHaveCount(0, { timeout: 75_000 });
  await expect(panel.getByRole('button', { name: 'Resume Clean All' })).toHaveCount(0);
  await expect(panel).toContainText(/Complete/);
  await panel.getByRole('button', { name: /Show technical checks/ }).click();
  await expect(panel).toContainText('Artist Folder Merge: complete');

  // Out of band: the job record, not what the page rendered.
  const job = (await (await page.request.get(`/api/jobs/${jobId}`)).json()) as {
    status: string;
    log: string[];
    state: { maintenance_status: string; maintenance_tasks: { id: string; status: string; detail: string }[] };
  };
  expect(job.status).toBe('success');
  expect(job.state.maintenance_status).toBe('complete');
  const task = job.state.maintenance_tasks.find((row) => row.id === 'artist_folder_merge');
  expect(task?.status).toBe('complete');
  expect(task?.detail).toMatch(/^Preview: .* Nothing was moved\.$/);
  expect(job.log.join('\n')).not.toContain('Delegated');
  expect(fileHashes(root('music'))).toEqual(filesBefore);
});
