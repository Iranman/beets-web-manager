import { errorMessage, panelError } from '../lib/errors';
import { useEngineOffline } from '../components/EngineOfflineBanner';
import { WarningIcon } from '../components/WarningIcon';
import { EnableMusicBrainz } from '../components/EnableMusicBrainz';
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import { Fragment, useCallback, useEffect, useState, type ReactNode } from 'react';
import { Link } from 'react-router';
import { RecordRing } from '../components/RecordRing';
import {
  completeSetup,
  getLibrarySnapshotStatus,
  getSetupStatus,
  rescanLibrarySnapshot,
  testSetupAcoustid,
  testSetupAi,
  testSetupMusicBrainz,
  testSetupPlex,
  verifyPlugins,
} from '../api/client';
import type {
  BeetsPluginsReport,
  LibrarySnapshotRescanResponse,
  LibrarySnapshotRun,
  LibrarySnapshotStatusResponse,
  SetupIntegrationTestResponse,
  SetupStatusResponse,
} from '../api/types';
import { formatAge, formatEpochDateTime } from '../lib/dates';
import { useInterval } from '../lib/hooks';
import { EnvEditor, SECURITY_SECTION } from '../features/system/EnvEditor';

// System is the diagnostics page: one health line, then integrations and paths as rows, then
// reference material behind disclosures. Editing Beets' config.yaml and sign-in settings lives in
// Settings (config.yaml, Security); the remaining environment variables are edited here, folded away.

type IntegrationKey = 'ai' | 'musicbrainz' | 'acoustid' | 'plex';

const INTEGRATION_TESTS: Record<IntegrationKey, () => Promise<SetupIntegrationTestResponse>> = {
  ai: testSetupAi,
  musicbrainz: testSetupMusicBrainz,
  acoustid: testSetupAcoustid,
  plex: testSetupPlex,
};

const SERVICE_NAMES: Record<string, string> = { ai: 'AI', musicbrainz: 'MusicBrainz', acoustid: 'AcoustID', slskd: 'slskd' };

type IntegrationStatus = SetupStatusResponse['integrations'][string];

/** "Version 0.4.0 (abc1234)": the revision is shortened to 7 characters and
 * left out when the image was not stamped with one. */
export function versionLabel(version: string, revision?: string | null): string {
  const rev = (revision ?? '').trim();
  const short = rev && rev !== 'unknown' ? (/^[0-9a-f]{8,}$/i.test(rev) ? rev.slice(0, 7) : rev) : '';
  return `Version ${version}${short ? ` (${short})` : ''}`;
}

/** States in which Beets cannot confirm the plugin works (#892 review 8, QA R4). */
const PLUGIN_NOT_CONFIRMED = new Set(['installed_but_disabled', 'unavailable', 'plugin_loader_failed', 'dependency_plugin_missing']);

/** A connection test may only add a problem: `ready` never overrides a backend state that says the
 * service cannot work or that its plugin state is unknown. */
function shownTest(integration: IntegrationStatus, test: SetupIntegrationTestResponse | undefined) {
  return test?.status === 'ready' && PLUGIN_NOT_CONFIRMED.has(integration.state ?? '') ? undefined : test;
}

function integrationBadge(
  integration: IntegrationStatus,
  test: SetupIntegrationTestResponse | undefined,
  testing: boolean,
): { icon: ReactNode; label: string; tone: 'ok' | 'warn' | 'neutral' } {
  if (testing) return { icon: '…', label: 'testing', tone: 'neutral' };
  if (test) {
    if (test.status === 'plugin_disabled') return { icon: '○', label: 'Installed but disabled', tone: integration.required ? 'warn' : 'neutral' };
    if (test.status === 'plugin_unknown') return { icon: <WarningIcon />, label: 'Plugin state unknown', tone: 'warn' };
    if (test.status === 'ready') return { icon: '✓', label: 'Connected', tone: 'ok' };
    if (test.status === 'not_configured') return { icon: '✗', label: 'Not configured', tone: integration.required ? 'warn' : 'neutral' };
    if (test.reason === 'outbound_not_allowlisted') return { icon: <WarningIcon />, label: 'Blocked by outbound policy', tone: 'warn' };
    return { icon: <WarningIcon />, label: 'Connection test failed', tone: 'warn' };
  }
  const state = integration.state || (integration.configured ? 'configured' : 'not_configured');
  if (state === 'connected') return { icon: '✓', label: 'Connected', tone: 'ok' };
  if (state === 'configured') return { icon: '✓', label: 'Configured', tone: 'ok' };
  if (state === 'installed_but_disabled') return { icon: '○', label: 'Installed but disabled', tone: integration.required ? 'warn' : 'neutral' };
  if (state === 'dependency_plugin_missing') return { icon: <WarningIcon />, label: 'Dependency/plugin missing', tone: 'warn' };
  if (state === 'plugin_loader_failed') return { icon: <WarningIcon />, label: 'Plugin loader failed', tone: 'warn' };
  if (state === 'connection_test_failed') return { icon: <WarningIcon />, label: 'Connection test failed', tone: 'warn' };
  if (state === 'unavailable') return { icon: <WarningIcon />, label: 'Beets engine unreachable', tone: integration.required ? 'warn' : 'neutral' };
  return { icon: '✗', label: 'Not configured', tone: integration.required ? 'warn' : 'neutral' };
}

const TONE_TEXT = { ok: 'text-success', warn: 'text-warning', neutral: 'text-zinc-300' } as const;

/** The fpcalc row reads only what the server reports: an available fpcalc
 * with no reported path is "available", never "not found on PATH", and an
 * unknown state (Beets unavailable) is not shown as missing. */
export function fpcalcRow(fpcalc: SetupStatusResponse['fpcalc']): { tone: keyof typeof TONE_TEXT; state: string; detail: string } {
  if (fpcalc.available) return { tone: 'ok', state: 'ok', detail: fpcalc.path || 'available (path not reported)' };
  if (fpcalc.state === 'unknown') return { tone: 'neutral', state: 'unknown', detail: 'not checked: Beets is unavailable' };
  return { tone: 'warn', state: 'missing', detail: 'not found on PATH' };
}

/** Reflects the backend-reported plugin-loader probe state only (never
 * recomputed client-side from configured_plugins/plugin_failures) --
 * `beets.available`/`plugin_loader_timed_out`/`plugin_loader_ok` are the
 * single sources of truth from /api/setup/status. */
function pluginLoaderLabel(beets: NonNullable<SetupStatusResponse['beets']>): string {
  if (!beets.available) return 'unavailable';
  if (beets.plugin_loader_timed_out) return 'timed out';
  if (beets.plugin_loader_ok) return 'loaded';
  return 'failed';
}

/** The health line's problem list. Readiness is the backend's call: its blocking reasons come
 * first, word for word. Two things it does not block on are added: a required integration that is
 * not working, and required Beets plugins that report unhealthy. */
export function healthProblems(
  status: SetupStatusResponse,
  plugins: BeetsPluginsReport | null,
  tests: Partial<Record<IntegrationKey, SetupIntegrationTestResponse>> = {},
): string[] {
  const problems = [...(status.blocking_reasons ?? [])];
  for (const [name, integration] of Object.entries(status.integrations ?? {})) {
    if (!integration.required) continue;
    // Beets-plugin integrations are summarised by the aggregate plugin line below; counting them
    // here too would show the same failure twice and inflate the "N problems" badge.
    if (integration.category === 'beets_plugin') continue;
    const badge = integrationBadge(integration, shownTest(integration, tests[name as IntegrationKey]), false);
    if (badge.tone === 'warn') problems.push(`${SERVICE_NAMES[name] ?? name}: ${badge.label}.`);
  }
  // Verification that could not run is already a blocking reason, not "0 of 0" (#892 G6).
  if (plugins && !plugins.all_required_healthy && !plugins.verification_failed) {
    const unhealthy = plugins.required_count - plugins.required_healthy_count;
    problems.push(`${unhealthy} of ${plugins.required_count} required Beets plugins report a problem. Open Beets plugins below.`);
  }
  // A blocking reason and a derived line can phrase the same failure identically; show each once.
  return [...new Set(problems)];
}

function Row({ name, state, tone, children }: { name: ReactNode; state: ReactNode; tone: keyof typeof TONE_TEXT; children?: ReactNode }) {
  return (
    <li className="grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-4 gap-y-0.5 px-3 py-2 sm:grid-cols-[9rem_minmax(0,1fr)_auto]">
      <span className="min-w-0 truncate text-sm font-medium text-zinc-100">{name}</span>
      {/* State precedes the detail in the DOM so text and screen readers get "name, state, detail"; grid placement keeps the visual order. */}
      <span className={`col-start-2 row-start-1 flex items-center gap-1 justify-self-end whitespace-nowrap text-xs font-semibold sm:col-start-3 ${TONE_TEXT[tone]}`}>{state}</span>
      <span className="col-span-2 col-start-1 row-start-2 min-w-0 text-xs text-zinc-300 sm:col-span-1 sm:row-start-1 sm:col-start-2">{children}</span>
    </li>
  );
}

function Disclosure({ title, hint, children }: { title: string; hint?: ReactNode; children: ReactNode }) {
  return (
    <details className="group py-1">
      <summary className="flex min-h-11 cursor-pointer list-none flex-wrap items-baseline gap-x-3 gap-y-0.5 rounded-sm py-2 [&::-webkit-details-marker]:hidden">
        <span aria-hidden="true" className="inline-block w-3 text-brass-300 transition-transform group-open:rotate-90 motion-reduce:transition-none">›</span>
        <span className="font-display text-base font-semibold text-zinc-100">{title}</span>
        {hint && <span className="min-w-0 text-xs text-muted">{hint}</span>}
      </summary>
      <div className="pb-4 pl-6">{children}</div>
    </details>
  );
}

// ── Maintenance › Library folders ─────────────────────────────────────────────
// The Library is served from a saved snapshot of the music folder; the backend owns the schedule,
// deferral and retries. This panel only reports that state and asks for a full rescan.

const SNAPSHOT_POLL_MS = 5_000;

const TRIGGER_LABELS: Record<string, string> = {
  initial: 'first start',
  scheduled: 'daily schedule',
  manual: 'manual rescan',
  retry: 'automatic retry',
  change: 'library change',
};

const LIDARR_ERRORS: Record<string, string> = {
  unavailable: 'Lidarr did not respond',
  rate_limited: 'Lidarr rate-limited the request',
  authentication_error: 'Lidarr rejected the API key; check LIDARR_API_KEY',
  transient_error: 'a temporary error reading Lidarr',
  rejected: 'Lidarr refused the request',
  bad_data: 'Lidarr returned history Web Manager could not read',
};

const RESCAN_MESSAGES: Record<LibrarySnapshotRescanResponse['status'], string> = {
  started: 'Full rescan started. The Library keeps showing the saved snapshot until it finishes.',
  queued: 'Full rescan queued. It starts when the Library update that is running now finishes.',
  deferred: 'Full rescan requested. It waits for the running import, Clean All or Find Music build, and runs anyway once the wait limit passes.',
  busy: 'Full rescan requested. Another Library update is finishing; the rescan starts right after it.',
  already_running: 'A full rescan is already running.',
};

const triggerLabel = (trigger?: string | null) => (trigger ? TRIGGER_LABELS[trigger] ?? trigger : 'unknown trigger');

const when = (epoch?: number | null) => (epoch ? formatEpochDateTime(epoch) : '');
const whenAgo = (epoch?: number | null) => (epoch ? `${formatEpochDateTime(epoch)} (${formatAge(Date.now() / 1000 - epoch)})` : 'never');

export function formatDurationSeconds(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return '';
  if (seconds < 60) return `${Math.round(seconds)} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min ${Math.round(seconds % 60)} s`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

/** "Full walk · manual rescan · 6 min 2 s · 15,000 folders examined" plus the counts that are not zero. */
export function snapshotRunSummary(run: LibrarySnapshotRun): string[] {
  const head = [
    run.scope === 'full' ? 'Full walk' : 'Targeted update',
    triggerLabel(run.trigger),
    formatDurationSeconds(run.duration_seconds),
    run.folders_examined !== undefined ? `${plural(run.folders_examined, 'folder')} examined` : '',
  ].filter(Boolean).join(' · ');
  const d = run.discrepancies ?? {};
  const c = run.changes ?? {};
  const found = [
    d.missing_files ? plural(d.missing_files, 'file missing on disk', 'files missing on disk') : '',
    d.disk_only_albums ? plural(d.disk_only_albums, 'disk-only album folder') : '',
    d.path_unavailable ? plural(d.path_unavailable, 'path unavailable', 'paths unavailable') : '',
  ].filter(Boolean);
  const changed = [
    c.items_added ? `${plural(c.items_added, 'track')} added` : '',
    c.items_removed ? `${plural(c.items_removed, 'track')} removed` : '',
    c.items_moved ? `${plural(c.items_moved, 'track')} moved` : '',
    c.folders_changed ? `${plural(c.folders_changed, 'folder')} changed` : '',
    c.paths_reported ? `${plural(c.paths_reported, 'path')} reported` : '',
  ].filter(Boolean);
  return [
    head,
    found.length ? `Found: ${found.join(', ')}.` : 'No discrepancies found.',
    ...(changed.length ? [`Changes: ${changed.join(', ')}.`] : []),
  ];
}

export function LibrarySnapshotPanel() {
  const engineOffline = useEngineOffline();
  const [snap, setSnap] = useState<LibrarySnapshotStatusResponse | null>(null);
  const [error, setError] = useState('');
  const [rescanning, setRescanning] = useState(false);
  const [rescanMsg, setRescanMsg] = useState('');
  const [rescanError, setRescanError] = useState('');

  const load = useCallback(async () => {
    try {
      setSnap(await getLibrarySnapshotStatus());
      setError('');
    } catch (err) {
      setError(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const active = Boolean(snap && (snap.status !== 'ready' || snap.running || snap.manual_requested_at));
  useInterval(() => void load(), active ? SNAPSHOT_POLL_MS : null);

  const rescan = async () => {
    setRescanning(true);
    setRescanMsg('');
    setRescanError('');
    try {
      const res = await rescanLibrarySnapshot();
      setRescanMsg(RESCAN_MESSAGES[res.status] ?? `Rescan request answered: ${res.status}.`);
      await load();
    } catch (err) {
      setRescanError(`The rescan could not be requested: ${errorMessage(err)}. The saved snapshot is unchanged; try again, or check System status above.`);
    } finally {
      setRescanning(false);
    }
  };

  const fullRunning = snap?.running?.scope === 'full';
  const run = snap?.last_run ?? null;
  const settings = snap?.settings;

  return (
    <div className="min-w-0 space-y-2">
      <div className="flex min-h-9 flex-wrap items-center justify-between gap-2">
        <h3 className="m-0 font-display text-base font-semibold text-zinc-100">Library folders</h3>
        <Button variant="outlined" size="small" onClick={() => void rescan()} disabled={rescanning || !snap || fullRunning}>
          {rescanning ? 'Requesting…' : fullRunning ? 'Rescan running…' : 'Rescan library folders'}
        </Button>
      </div>
      <p className="m-0 text-xs text-muted">
        The Library shows a saved snapshot of the music folder. Changes Web Manager makes and Lidarr imports update only the
        folders they touch; a full walk of every folder runs once a day.
      </p>
      {rescanMsg && <Alert severity="info">{rescanMsg}</Alert>}
      {rescanError && <Alert severity="error">{rescanError}</Alert>}
      {panelError(error, engineOffline) && (
        <Alert severity="error">{`Library snapshot status could not be loaded: ${error}. The Library still shows its saved snapshot.`}</Alert>
      )}
      {snap && (
        <ul aria-label="Library snapshot" className="crate m-0 list-none divide-y divide-walnut-950 rounded-sm p-0">
          <Row
            name="Snapshot"
            tone={snap.status === 'ready' ? 'ok' : 'neutral'}
            state={snap.status === 'initializing' ? 'Building' : snap.status === 'updating' ? 'Updating' : 'Ready'}
          >
            {snap.snapshot.exists
              ? `Saved ${whenAgo(snap.snapshot.built_at)} · ${plural(snap.snapshot.top_level_folders, 'top-level folder')} · ${(snap.snapshot.size_bytes / 1_000_000).toFixed(1)} MB`
              : 'No saved snapshot yet. The first full walk builds it in the background; until then the Library shows the albums Beets knows about.'}
          </Row>
          {snap.running && (
            <Row name="Running" tone="neutral" state={snap.running.scope === 'full' ? 'Full walk' : 'Targeted update'}>
              {`Started ${whenAgo(snap.running.started_at)} by ${triggerLabel(snap.running.trigger)}.`}
            </Row>
          )}
          <Row name="Last full walk" tone={snap.last_full_success_at ? 'ok' : 'neutral'} state={snap.last_full_success_at ? 'ok' : 'none yet'}>
            {snap.last_full_success_at ? whenAgo(snap.last_full_success_at) : 'No full walk has finished yet.'}
            {snap.last_success_at && snap.last_success_at !== snap.last_full_success_at ? ` Last update of any kind: ${whenAgo(snap.last_success_at)}.` : ''}
          </Row>
          <Row name="Next full walk" tone="neutral" state={snap.next_full_at ? 'scheduled' : 'off'}>
            {snap.next_full_at
              ? `${when(snap.next_full_at)} (daily at ${settings?.full_time ?? '04:00'})`
              : 'Automatic updates are off (LIBRARY_SNAPSHOT_AUTO). Changes Web Manager makes are still applied; use Rescan for outside changes.'}
          </Row>
          {run && (
            <Row
              name="Last run"
              tone={run.status === 'success' ? 'ok' : run.status === 'running' ? 'neutral' : 'warn'}
              state={run.status === 'success' ? 'succeeded' : run.status}
            >
              {snapshotRunSummary(run).map((line) => <span key={line} className="block">{line}</span>)}
              {run.error ? <span className="block text-warning">{`Reason: ${run.error}`}</span> : null}
            </Row>
          )}
          {snap.deferred && (
            <Row name="Deferred" tone="neutral" state="waiting">
              {`Waiting for ${snap.deferred.reason || 'a running job'} since ${when(snap.deferred.since)}; runs anyway by ${when(snap.deferred.until)}.`}
            </Row>
          )}
          {snap.retry && (
            <Row name="Retry" tone="warn" state={plural(snap.retry.attempts, 'failed attempt')}>
              {`Last error: ${snap.retry.error || 'unknown'}. `}
              {snap.retry.at
                ? `It retries automatically at ${when(snap.retry.at)}.`
                : 'Automatic retries are used up; it waits for the next daily walk.'}
              {' If it keeps failing, check that the music folder is mounted (Paths above) and read the container log.'}
            </Row>
          )}
          {snap.last_folder_check && (
            <Row name="Folder check" tone={snap.last_folder_check.ok ? 'ok' : 'warn'} state={snap.last_folder_check.ok ? 'ok' : 'failed'}>
              {snap.last_folder_check.ok
                ? `${whenAgo(snap.last_folder_check.at)}: ${plural(snap.last_folder_check.changed, 'folder')} changed.`
                : `${whenAgo(snap.last_folder_check.at)}: the music folder could not be read. Check that it is mounted.`}
              {settings?.folder_check_minutes ? ` Every ${settings.folder_check_minutes} min.` : ' Turned off.'}
            </Row>
          )}
          <Row
            name="Lidarr imports"
            tone={snap.lidarr.last_error ? 'warn' : snap.lidarr.enabled ? 'ok' : 'neutral'}
            state={snap.lidarr.last_error ? 'error' : snap.lidarr.enabled ? 'polling' : 'off'}
          >
            {!settings?.lidarr_configured
              ? 'Lidarr is not configured; its imports show after the daily walk or the folder check.'
              : !snap.lidarr.enabled
                ? 'Polling is off (LIBRARY_SNAPSHOT_LIDARR_POLL_MINUTES is 0).'
                : [
                    `Last read ${whenAgo(snap.lidarr.last_success_at)}.`,
                    snap.lidarr.last_error ? `Last attempt failed: ${LIDARR_ERRORS[snap.lidarr.last_error] ?? snap.lidarr.last_error}.` : '',
                    snap.lidarr.next_poll_at ? `Next read ${when(snap.lidarr.next_poll_at)}.` : '',
                  ].filter(Boolean).join(' ')}
          </Row>
        </ul>
      )}
      <p className="m-0 text-xs text-muted">
        The daily time, the wait limit and the check intervals are the LIBRARY_SNAPSHOT_* settings under Environment variables below.
      </p>
    </div>
  );
}

const notSecurity = (section: string) => section !== SECURITY_SECTION;

export default function System() {
  const engineOffline = useEngineOffline();
  const [status, setStatus] = useState<SetupStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [completing, setCompleting] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [envKey, setEnvKey] = useState(0);
  const [integrationTests, setIntegrationTests] = useState<Partial<Record<IntegrationKey, SetupIntegrationTestResponse>>>({});
  const [integrationTesting, setIntegrationTesting] = useState<Partial<Record<IntegrationKey, boolean>>>({});
  const [pluginsReport, setPluginsReport] = useState<BeetsPluginsReport | null>(null);
  const [pluginsLoading, setPluginsLoading] = useState(false);
  const [pluginsMsg, setPluginsMsg] = useState('');
  const [pluginsError, setPluginsError] = useState('');

  const loadStatus = useCallback(async () => {
    try {
      const nextStatus = await getSetupStatus();
      setStatus(nextStatus);
      if (nextStatus.plugins) setPluginsReport(nextStatus.plugins);
    } catch (err) {
      setError(errorMessage(err));
    }
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    await loadStatus();
    setLoading(false);
  }, [loadStatus]);

  useEffect(() => {
    void load();
  }, [load]);

  const refreshSystem = () => {
    void load();
    setEnvKey((key) => key + 1);
  };

  const runIntegrationTests = useCallback(() => {
    (Object.keys(INTEGRATION_TESTS) as IntegrationKey[]).forEach((key) => {
      setIntegrationTesting((current) => ({ ...current, [key]: true }));
      // Each integration is tested independently: one provider timing out or
      // failing must never block or hide the result of the others.
      INTEGRATION_TESTS[key]()
        .then((result) => {
          setIntegrationTests((current) => ({ ...current, [key]: result }));
        })
        .catch((err) => {
          setIntegrationTests((current) => ({
            ...current,
            [key]: { ok: false, status: 'failed', error: errorMessage(err) },
          }));
        })
        .finally(() => {
          setIntegrationTesting((current) => ({ ...current, [key]: false }));
        });
    });
  }, []);

  const handleVerifyPlugins = async () => {
    setPluginsLoading(true);
    setPluginsMsg('');
    setPluginsError('');
    try {
      const res = await verifyPlugins();
      setPluginsReport(res);
      setPluginsMsg(res.ok ? 'All required Beets plugins verified healthy.' : 'Plugin verification found issues.');
    } catch (err) {
      setPluginsError(errorMessage(err));
    } finally {
      setPluginsLoading(false);
    }
  };

  const markComplete = async () => {
    setCompleting(true);
    setError('');
    setMessage('');
    try {
      const res = await completeSetup();
      setStatus((current) => current ? { ...current, setup_complete: true } : current);
      // QA N5: setup completes without musicbrainz but says so.
      setMessage(['System readiness marked complete.', ...(res.warnings ?? []).map((w) => w.message)].join(' '));
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setCompleting(false);
    }
  };

  if (loading && !status) {
    return (
      <div className="system-bolder flex min-h-[24rem] flex-col items-center justify-center gap-3" aria-busy="true">
        {/* The record ring is the Bolder Shelf's loading motif; it is decorative, so the visible
            caption below carries the accessible name. It uses aria-live rather than role="status" so
            it never collides with the health line's status region once the page loads. */}
        <RecordRing spinning className="size-10" />
        <span aria-live="polite" className="liner-label">Loading diagnostics…</span>
      </div>
    );
  }

  const testingAny = Object.values(integrationTesting).some(Boolean);
  const problems = status ? healthProblems(status, pluginsReport, integrationTests) : [];
  const integrations = Object.entries(status?.integrations ?? {});
  const services = integrations.filter(([, integration]) => integration.category !== 'beets_plugin');
  const pluginIntegrations = integrations.filter(([, integration]) => integration.category === 'beets_plugin');
  const beets = status?.beets;
  const paths = status
    ? [
        { label: 'Config', path: status.paths.config.path, ok: status.paths.config.writable === true, bad: 'not writable' },
        { label: 'Music library', path: status.paths.music_library.path, ok: status.paths.music_library.exists, bad: 'missing' },
        { label: 'Downloads', path: status.paths.downloads.path, ok: status.paths.downloads.writable === true, bad: 'not writable' },
        { label: 'Beets config', path: status.paths.beets_config.path, ok: status.paths.beets_config.exists, bad: 'missing' },
      ]
    : [];
  const fpcalc = status ? fpcalcRow(status.fpcalc) : null;

  return (
    <div className="system-bolder touch-controls min-w-0 space-y-6 overflow-x-clip">
      <header className="flex flex-wrap items-start justify-between gap-3 border-b border-graphite-800 pb-4">
        <div className="min-w-0">
          <h1 className="lib-title">Diagnostics</h1>
          <p className="lib-catalog">
            <span>{status?.version ? versionLabel(status.version, status.revision) : 'Version unknown'}</span>
            <span>Beets {beets?.version || (beets?.available ? 'available' : 'unavailable')}</span>
            {status?.demo_mode ? <span>Demo mode</span> : null}
            {status ? (
              <span role="status" className={`lib-review ${problems.length ? 'is-flag' : 'is-ok'}`}>
                {problems.length ? `${problems.length} ${problems.length === 1 ? 'problem' : 'problems'}` : 'All systems OK'}
              </span>
            ) : null}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          {status && !status.setup_complete ? (
            <Button variant="contained" size="small" disabled={completing} onClick={() => void markComplete()}>
              {completing ? 'Marking…' : 'Mark system ready'}
            </Button>
          ) : null}
          <Button variant="outlined" size="small" onClick={refreshSystem} disabled={loading}>
            Refresh
          </Button>
        </div>
      </header>

      {panelError(error, engineOffline) && <Alert severity="error">{`System status could not be loaded: ${error}`}</Alert>}
      {message && <Alert severity="success">{message}</Alert>}

      {problems.length > 0 && (
        <ul aria-label="Problems" className="m-0 list-none space-y-1 p-0">
          {problems.map((problem, index) => (
            <li key={index} className="flex gap-2 text-sm text-zinc-100">
              <span className="shrink-0 font-semibold text-warning">Problem</span>
              <span className="min-w-0 break-words">{problem}</span>
            </li>
          ))}
        </ul>
      )}

      {status && (
        <div className="grid gap-x-8 gap-y-6 lg:grid-cols-2">
          <section aria-labelledby="system-integrations" className="min-w-0 space-y-2">
            <div className="flex min-h-9 flex-wrap items-center justify-between gap-2">
              <h2 id="system-integrations" className="m-0 font-display text-lg font-semibold text-zinc-100">Integrations</h2>
              <Button variant="outlined" size="small" onClick={runIntegrationTests} disabled={testingAny}>
                {testingAny ? 'Testing…' : 'Test connections'}
              </Button>
            </div>
            <ul className="crate m-0 list-none divide-y divide-walnut-950 rounded-sm p-0">
              {services.map(([name, integration]) => {
                const key = name as IntegrationKey;
                const test = shownTest(integration, integrationTests[key]);
                const badge = integrationBadge(integration, test, Boolean(integrationTesting[key]));
                const reason = test?.error || (!test && (integration.detail || integration.note)) || (integration.required ? 'Required' : '');
                return (
                  <Row
                    key={name}
                    name={<span className="capitalize">{SERVICE_NAMES[name] ?? name}</span>}
                    tone={badge.tone}
                    state={<><span aria-hidden="true">{badge.icon}</span>{badge.label}</>}
                  >
                    {reason}
                  </Row>
                );
              })}
            </ul>
            <p className="m-0 text-xs text-muted">Each integration is tested on its own; one failing does not stop the others.</p>
          </section>

          <section aria-labelledby="system-paths" className="min-w-0 space-y-2">
            <h2 id="system-paths" className="m-0 flex min-h-9 items-center font-display text-lg font-semibold text-zinc-100">Paths</h2>
            <ul className="crate m-0 list-none divide-y divide-walnut-950 rounded-sm p-0">
              {paths.map((row) => (
                <Row key={row.label} name={row.label} tone={row.ok ? 'ok' : 'warn'} state={row.ok ? 'ok' : row.bad}>
                  <code className="block truncate text-zinc-300" title={row.path}>{row.path || 'not configured'}</code>
                </Row>
              ))}
              {fpcalc && (
                <Row name="fpcalc" tone={fpcalc.tone} state={fpcalc.state}>
                  <code className="block truncate text-zinc-300" title={status.fpcalc.path}>{fpcalc.detail}</code>
                </Row>
              )}
            </ul>
          </section>
        </div>
      )}

      <section aria-labelledby="system-maintenance" className="min-w-0 space-y-2">
        <h2 id="system-maintenance" className="m-0 font-display text-lg font-semibold text-zinc-100">Maintenance</h2>
        <LibrarySnapshotPanel />
      </section>

      <section aria-label="Reference" className="divide-y divide-graphite-800 border-y border-graphite-800">
        {beets && (
          <Disclosure
            title="Beets plugins"
            hint={`${beets.configured_plugins?.length ?? 0} enabled · loader ${pluginLoaderLabel(beets)}${
              pluginsReport ? ` · ${pluginsReport.required_healthy_count} of ${pluginsReport.required_count} required healthy` : ''
            }`}
          >
            <div className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <p className="m-0 text-xs text-muted">
                  Read-only. Plugin actions live in <Link className="text-brass-300 underline underline-offset-2" to="/config#plugins">Settings › Plugins</Link>.
                </p>
                <Button variant="outlined" size="small" onClick={() => void handleVerifyPlugins()} disabled={pluginsLoading}>
                  {pluginsLoading ? 'Checking…' : 'Recheck plugins'}
                </Button>
              </div>
              {pluginsMsg && <Alert severity="success">{pluginsMsg}</Alert>}
              {panelError(pluginsError, engineOffline) && <Alert severity="error">{pluginsError}</Alert>}
              <dl className="m-0 grid gap-x-6 gap-y-1 text-xs text-zinc-300 sm:grid-cols-2">
                <div><dt className="liner-label inline">Plugin path:</dt> <dd className="inline m-0">{beets.pluginpath?.join(' then ') || 'not configured'}</dd></div>
                <div><dt className="liner-label inline">ReplayGain:</dt> <dd className="inline m-0">{beets.replaygain_backend || beets.replaygain_command || 'not configured'}</dd></div>
                <div><dt className="liner-label inline">Enabled plugins:</dt> <dd className="inline m-0">{beets.configured_plugins?.length ?? 0}</dd></div>
                <div>
                  <dt className="liner-label inline">Plugin loader:</dt>{' '}
                  <dd className={`inline m-0 font-semibold ${pluginLoaderLabel(beets) === 'loaded' ? 'text-success' : 'text-danger-text'}`}>{pluginLoaderLabel(beets)}</dd>
                </div>
              </dl>
              {beets.plugin_failures?.length ? (
                <Alert severity="warning">{beets.plugin_failures.join(' ')}</Alert>
              ) : beets.plugin_loader_error ? (
                <Alert severity="warning">{beets.plugin_loader_error}</Alert>
              ) : null}
              {pluginsReport && (
                <div className="grid gap-x-8 gap-y-3 lg:grid-cols-2">
                  <div className="min-w-0">
                    <h3 className="liner-label m-0 mb-1">
                      Required core plugins ({pluginsReport.required_healthy_count} of {pluginsReport.required_count} healthy)
                    </h3>
                    <ul className="crate m-0 list-none divide-y divide-walnut-950 rounded-sm p-0">
                      {pluginsReport.categories.required.map((plugin) => (
                        <Fragment key={plugin.name}>
                        <Row name={plugin.display_name || plugin.name} tone={plugin.healthy ? 'ok' : 'warn'} state={plugin.healthy ? <><span aria-hidden="true">✓</span> Ready</> : <><WarningIcon /> Issue</>}>
                          {/* An unhealthy plugin's note names the cause and the fix (#892). */}
                          {!plugin.healthy && plugin.note ? plugin.note : plugin.description}
                          {plugin.cause === 'listed_not_loaded' && ' Restart needed: Beets loads plugins only when Web Manager starts.'}
                        </Row>
                        {plugin.name === 'musicbrainz' && (
                          <li className="list-none px-3 pb-2 empty:hidden">
                            <EnableMusicBrainz cause={plugin.cause} onApplied={() => void loadStatus()} />
                          </li>
                        )}
                        </Fragment>
                      ))}
                    </ul>
                  </div>
                  <div className="min-w-0">
                    <h3 className="liner-label m-0 mb-1">Optional & integration plugins</h3>
                    <ul className="crate m-0 list-none divide-y divide-walnut-950 rounded-sm p-0">
                      {[...pluginsReport.categories.optional, ...pluginsReport.categories.integration].map((plugin) => (
                        <Row key={plugin.name} name={plugin.display_name || plugin.name} tone={plugin.enabled ? 'ok' : 'neutral'} state={plugin.enabled ? <><span aria-hidden="true">✓</span> Enabled</> : <><span aria-hidden="true">○</span> Available</>}>
                          {plugin.description}
                        </Row>
                      ))}
                    </ul>
                  </div>
                </div>
              )}
              {pluginIntegrations.length > 0 && (
                <div className="min-w-0">
                  <h3 className="liner-label m-0 mb-1">Plugins used by Web Manager features</h3>
                  <ul className="crate m-0 list-none divide-y divide-walnut-950 rounded-sm p-0">
                    {pluginIntegrations.map(([name, integration]) => {
                      const badge = integrationBadge(integration, undefined, false);
                      return (
                        <Row key={name} name={name} tone={badge.tone} state={<><span aria-hidden="true">{badge.icon}</span>{badge.label}</>}>
                          {integration.detail || integration.note}
                        </Row>
                      );
                    })}
                  </ul>
                </div>
              )}
            </div>
          </Disclosure>
        )}

        <Disclosure title="Environment variables" hint="Values Web Manager runs with. Secrets stay masked.">
          <p className="m-0 mb-3 text-xs text-muted">
            Sign-in, API token and outbound policy variables are edited in{' '}
            <Link className="text-brass-300 underline underline-offset-2" to="/config#security">Settings › Security</Link>.
          </p>
          <EnvEditor key={envKey} include={notSecurity} onSaved={() => void loadStatus()} />
        </Disclosure>

        {status && (
          <Disclosure title="Beets config" hint={status.paths.beets_config.path || 'not configured'}>
            <dl className="m-0 grid gap-y-1 text-xs text-zinc-300">
              <div><dt className="liner-label inline">Config file:</dt> <dd className="inline m-0 break-all"><code>{status.paths.beets_config.path || 'not configured'}</code> {status.paths.beets_config.exists ? '(found)' : '(missing)'}</dd></div>
              {beets?.path ? <div><dt className="liner-label inline">Beets:</dt> <dd className="inline m-0 break-all"><code>{beets.path}</code></dd></div> : null}
              {beets?.engine_compatibility?.message ? <div><dt className="liner-label inline">Compatibility:</dt> <dd className="inline m-0">{beets.engine_compatibility.message}</dd></div> : null}
              <div><dt className="liner-label inline">Readiness marker:</dt> <dd className="inline m-0">{status.setup_complete ? 'complete' : 'open'}</dd></div>
            </dl>
            <p className="m-0 mt-3 text-xs text-muted">
              Edit, reload or revert config.yaml in{' '}
              <Link className="text-brass-300 underline underline-offset-2" to="/config#config-yaml">Settings › config.yaml</Link>.
            </p>
          </Disclosure>
        )}
      </section>
    </div>
  );
}
