import { errorMessage, isEngineOffline, sentences } from './errors';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { getDedupScan, getSetupStatus, getStats } from '../api/client';
import { ApiError, apiGet, apiPost } from './api';
import type { Job } from '../types/api';
import type { DedupScanState } from '../api/types';

const JOB_POLL_MS = 3_000;
// While anything runs, the shared list is re-read at the single-job cadence: a short job (a
// page load's ~15 ms disk reconciliation) must not stay "running" on screen for 15 s (WB-01 Q1-D02).
const GLOBAL_JOBS_RUNNING_POLL_MS = JOB_POLL_MS;
const GLOBAL_JOBS_FAILED_POLL_MS = 60_000;

// ── useInterval ───────────────────────────────────────────────────────────────
// Runs a callback on a fixed interval. Pass null to pause.
export function useInterval(callback: () => void, delay: number | null): void {
  const savedCb = useRef(callback);
  useEffect(() => {
    savedCb.current = callback;
  }, [callback]);
  useEffect(() => {
    if (delay === null) return;
    const id = setInterval(() => savedCb.current(), delay);
    return () => clearInterval(id);
  }, [delay]);
}

// ── useJobPoll ────────────────────────────────────────────────────────────────
// Polls a single job until it reaches a terminal state.
export function useJobPoll(jobId: string | null, enabled = true): {
  job: Job | null;
  error: string | null;
} {
  const query = useQuery({
    queryKey: ['job', jobId],
    queryFn: () => {
      if (!jobId) throw new Error('Missing job id');
      return apiGet<Job & { ok: boolean }>(`/api/jobs/${jobId}`);
    },
    enabled: Boolean(jobId) && enabled,
    retry: (failureCount, error) => {
      if (error instanceof ApiError && error.httpStatus === 404) return false;
      return failureCount < 2;
    },
    staleTime: 1_000,
    gcTime: 5 * 60_000,
    // Keep asking while the job runs, and after a failed read (other than 404, the job is gone):
    // a status we could not read is unknown, never "still running" frozen on screen.
    // A 404 stops polling even when the last good read said "running".
    refetchInterval: (q) => {
      const err = q.state.error;
      if (err) return err instanceof ApiError && err.httpStatus === 404 ? false : JOB_POLL_MS;
      return q.state.data?.status === 'running' ? JOB_POLL_MS : false;
    },
  });

  return {
    job: jobId ? query.data ?? null : null,
    error: query.error ? (errorMessage(query.error)) : null,
  };
}

// ── useGlobalJobs ─────────────────────────────────────────────────────────────
// Keeps running/failed job counts fresh for nav badge display.
// Polls while jobs are active, and pauses when all clear.
export function useGlobalJobs(): {
  running: number;
  failed: number;
  jobs: Job[];
  /** The last job-list read failed: `jobs` is the last known list, not the current one. */
  error: boolean;
  refresh: () => void;
} {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: ['jobs'],
    queryFn: async () => {
      const d = await apiGet<{ jobs: Job[] }>('/api/jobs');
      return d.jobs ?? [];
    },
    staleTime: 5_000,
    gcTime: 5 * 60_000,
    refetchInterval: (q) => {
      const jobs = q.state.data ?? [];
      const running = jobs.filter((j) => j.status === 'running').length;
      const failed = jobs.filter((j) => j.status === 'failed').length;
      return running > 0 ? GLOBAL_JOBS_RUNNING_POLL_MS : failed > 0 ? GLOBAL_JOBS_FAILED_POLL_MS : false;
    },
  });

  const jobs = query.data ?? [];
  const { running, failed } = useMemo(() => ({
    running: jobs.filter((j) => j.status === 'running').length,
    failed: jobs.filter((j) => j.status === 'failed').length,
  }), [jobs]);

  const refresh = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['jobs'] });
  }, [queryClient]);

  useEffect(() => {
    const handleJobsChanged = () => {
      refresh();
    };
    window.addEventListener('beets:jobs-changed', handleJobsChanged);
    return () => window.removeEventListener('beets:jobs-changed', handleJobsChanged);
  }, [refresh]);

  return { running, failed, jobs, error: query.isError, refresh };
}

// ── useEngineProbe ────────────────────────────────────────────────────────────
// One shared check of whether the Beets engine is up (GET /api/stats answers
// 503 ENGINE_OFFLINE when it is not). True only on that answer; any other
// failure or a pending check stays false, so nothing is disabled on a guess.
// Re-checks every 15 s while down so the page recovers on its own.
export function useEngineProbe(): boolean {
  const query = useQuery({
    queryKey: ['engine-probe'],
    queryFn: () => getStats(),
    retry: false,
    staleTime: 60_000,
    refetchInterval: (q) => (isEngineOffline(q.state.error) ? 15_000 : false),
  });
  return isEngineOffline(query.error);
}

// ── useDedupScan ──────────────────────────────────────────────────────────────
// Polls GET /api/dedup/scan/<jid> (separate from the regular job system).
export function useDedupScan(jid: string | null): {
  scan: (DedupScanState & { ok: boolean }) | null;
  error: string | null;
} {
  const [scan, setScan] = useState<(DedupScanState & { ok: boolean }) | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!jid) { setScan(null); setError(null); return; }
    const scanJid = jid;
    let active = true;

    async function poll() {
      while (active) {
        try {
          const s = await getDedupScan(scanJid);
          if (!active) return;
          setScan(s);
          if (s.status === 'done') return;
        } catch (err) {
          if (!active) return;
          setError(errorMessage(err));
          return;
        }
        await new Promise<void>((r) => setTimeout(r, 1500));
      }
    }

    poll();
    return () => { active = false; };
  }, [jid]);

  return { scan, error };
}

// ── useDownloadsRoot ──────────────────────────────────────────────────────────
// The server's configured DOWNLOADS_ROOT, as reported by GET /api/setup/status
// (paths.downloads.path). `root` is '' while loading, on error, or when the
// server reports no path -- callers must never substitute a hard-coded path.
export function useDownloadsRoot(): { root: string; ok: boolean | undefined; loading: boolean; error: string | null } {
  const query = useQuery({
    queryKey: ['setup-status'],
    queryFn: () => getSetupStatus(),
    staleTime: 60_000,
  });
  const err = query.error;
  return {
    root: query.data?.paths?.downloads?.path?.trim() ?? '',
    // Server-reported usability. `undefined` when loading or an older server
    // omits it -- callers must warn only on an explicit `false`, never on unknown.
    ok: query.data?.paths?.downloads?.ok,
    loading: query.isPending,
    error: err ? (errorMessage(err)) : null,
  };
}

/**
 * Whether the optional AI provider is configured, from GET /api/setup/status
 * (integrations.ai.configured). `null` while loading or when the status is
 * unavailable -- callers must not treat unknown as "not configured".
 */
export function useAiConfigured(): boolean | null {
  const query = useQuery({
    queryKey: ['setup-status'],
    queryFn: () => getSetupStatus(),
    staleTime: 60_000,
  });
  const configured = query.data?.integrations?.ai?.configured;
  return typeof configured === 'boolean' ? configured : null;
}

/** User-facing problem text for a failed/empty/unusable downloads root, or '' when fine or still loading. */
export function downloadsRootProblem({ root, ok, loading, error }: ReturnType<typeof useDownloadsRoot>): string {
  if (loading) return '';
  if (!root) {
    return error
      ? sentences(`Could not load the configured downloads folder (DOWNLOADS_ROOT) from setup status: ${error}`, 'Enter a path manually, or check System setup.')
      : 'The server reported no downloads folder (DOWNLOADS_ROOT). Set it in the container environment, or enter a path manually.';
  }
  // A path is configured but the server reports it is not usable -- typically
  // DOWNLOADS_ROOT is not mounted into the container, or is not readable/writable.
  // Prefilling it anyway (as Intake/Dedup do) then yields a confusing empty scan,
  // so surface the real problem. Warn only on an explicit false, never on unknown.
  if (ok === false) {
    return sentences(
      `The configured downloads folder (DOWNLOADS_ROOT) "${root}" is not usable -- it may not be mounted into the container, or is not readable/writable.`,
      'Fix the mount in the container environment, or enter a path manually, then check System setup.',
    );
  }
  return '';
}

// ── useJobKill ────────────────────────────────────────────────────────────────
export function useJobKill(): {
  kill: (jobId: string) => Promise<void>;
  killing: string | null;
} {
  const [killing, setKilling] = useState<string | null>(null);

  const kill = useCallback(async (jobId: string) => {
    setKilling(jobId);
    try {
      await apiPost(`/api/jobs/${jobId}/kill`);
    } finally {
      setKilling(null);
    }
  }, []);

  return { kill, killing };
}
