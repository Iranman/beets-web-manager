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

  it('stops claiming running when the job list cannot be refreshed', () => {
    const { container } = renderBar([job({ job_id: 'child-7' })], true);
    expect(screen.getAllByText(/Job status could not be refreshed/).length).toBeGreaterThan(0);
    expect(screen.getByText("Status unknown")).toBeTruthy();
    expect(container.querySelector('.record-ring.is-spinning')).toBeNull();
    expect(screen.getByRole('link', { name: /Jobs/ }).getAttribute('href')).toBe('/jobs?job=child-7');
  });
});
