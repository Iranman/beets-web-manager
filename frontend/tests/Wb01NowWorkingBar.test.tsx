// WB-01 T1.3: the bottom activity bar. It links to the exact job, says when no step has been
// reported instead of guessing "Preparing", counts other running jobs, and stops claiming
// "running" once the job list can no longer be read.
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import NowWorkingBar from '../src/components/NowWorkingBar';
import type { Job } from '../src/types/api';

afterEach(cleanup);

const state = vi.hoisted(() => ({
  value: { running: 0, failed: 0, jobs: [] as Job[], error: false, refresh: () => {} },
}));
vi.mock('../src/lib/hooks', () => ({ useGlobalJobs: () => state.value }));

const job = (over: Partial<Job>): Job => ({ job_id: 'j1', label: 'Soulseek Import: 112 – Part III', status: 'running', created_at: 0, metadata: {}, state: {}, log: [], ...over });

function renderBar(jobs: Job[], error = false) {
  state.value = { running: jobs.filter((j) => j.status === 'running').length, failed: 0, jobs, error, refresh: () => {} };
  return render(<MemoryRouter><NowWorkingBar /></MemoryRouter>);
}

describe('Now Working bar (WB-01)', () => {
  it('links Jobs to the exact running job', () => {
    renderBar([job({ job_id: 'child-7' })]);
    expect(screen.getByRole('link', { name: /Jobs/ }).getAttribute('href')).toBe('/jobs?job=child-7');
  });

  it('says progress is not reported instead of a guessed "Preparing" step', () => {
    renderBar([job({ log: [] })]);
    expect(screen.queryByText('Preparing')).toBeNull();
    expect(screen.getByText('Progress not reported yet')).toBeTruthy();
  });

  it('counts the other running jobs', () => {
    renderBar([job({ job_id: 'child-7' }), job({ job_id: 'batch-1', label: 'Acquire Download All: 24 item(s)' })]);
    expect(screen.getByText('+1 more running')).toBeTruthy();
  });

  it('a finished job that waits in Review says so and links the Review queue, not "Completed" (#889 round 12)', () => {
    const view = renderBar([job({ job_id: 'child-7' })]);
    state.value = { running: 0, failed: 0, jobs: [job({ job_id: 'child-7', status: 'success', result_summary: { type: 'dict', scalars: { queued_for_review: true } } })], error: false, refresh: () => {} };
    view.rerender(<MemoryRouter><NowWorkingBar /></MemoryRouter>);
    expect(screen.getByText('Waiting in Review')).toBeTruthy();
    expect(screen.queryByText('Completed')).toBeNull();
    expect(screen.getByRole('link', { name: 'Open Review queue' }).getAttribute('href')).toBe('/import?tab=review');
  });

  it.each([
    ['failed', 'Download failed', 'text-danger-text'],
    ['staged', 'Downloaded, not imported', 'text-warning'],
    ['not_imported', 'Downloaded, not imported', 'text-warning'],
    ['already_complete', 'Already in your library', 'text-success'],
    ['review', 'Waiting in Review', 'text-warning'],
    ['imported', 'Completed', 'text-success'],
  ])('a finished download with outcome %s reads "%s", in the full result and the list scalars (#890 QA B1)', (outcome, label, tone) => {
    for (const shape of [{ result: { outcome } }, { result_summary: { type: 'dict', scalars: { outcome } } }]) {
      const view = renderBar([job({ job_id: 'child-7' })]);
      state.value = { running: 0, failed: 0, jobs: [job({ job_id: 'child-7', status: 'success', ...shape } as Partial<Job>)], error: false, refresh: () => {} };
      view.rerender(<MemoryRouter><NowWorkingBar /></MemoryRouter>);
      expect(screen.getByText(label).className).toContain(tone);
      if (outcome !== 'imported') expect(screen.queryByText('Completed')).toBeNull();
      cleanup();
    }
  });

  it('stops claiming running when the job list cannot be refreshed', () => {
    const { container } = renderBar([job({ job_id: 'child-7' })], true);
    expect(screen.getAllByText(/Job status could not be refreshed/).length).toBeGreaterThan(0);
    expect(screen.getByText("Status unknown")).toBeTruthy();
    expect(container.querySelector('.record-ring.is-spinning')).toBeNull();
    expect(screen.getByRole('link', { name: /Jobs/ }).getAttribute('href')).toBe('/jobs?job=child-7');
  });
});
