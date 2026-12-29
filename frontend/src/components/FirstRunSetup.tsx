import { errorMessage } from '../lib/errors';
import { DEFAULT_AI_BASE_URL, aiSetupEnv, effectiveAiBaseUrl } from '../lib/aiSetup';
import { useEffect, useRef, useState } from 'react';
import { NEON_SIGN_SRC } from './layout/NeonSign';
import { WarningIcon } from './WarningIcon';
import {
  completeSetup,
  getAuthMe,
  getPluginsStatus,
  getSetupStatus,
  saveSetupEnv,
  submitFirstRunSetup,
  testSetupAcoustid,
  testSetupAi,
  testSetupBeets,
  testSetupMusicBrainz,
  testSetupPlex,
  verifyPlugins,
} from '../api/client';
import type { BeetsPluginsReport, PluginHealthStatus, SetupCompleteResponse, SetupCompleteWarning, SetupStatusResponse } from '../api/types';

// Shared Record-shelf controls. One brass primary per decision (the polished-sheen contained button,
// mirroring theme.ts's MuiButton-contained); secondary and test buttons are the shelf secondary
// (walnut fill, light outline that lifts to brass on hover). Flat: borders, no shadow.
const PRIMARY_BUTTON =
  'rounded-md bg-brass-500 bg-[linear-gradient(180deg,rgba(255,244,222,0.30),rgba(255,244,222,0)_48%)] px-6 py-2.5 text-sm font-semibold text-graphite-950 transition-colors hover:bg-brass-400 disabled:cursor-not-allowed disabled:bg-graphite-900 disabled:bg-none disabled:text-graphite-400 disabled:ring-1 disabled:ring-graphite-700';
const SECONDARY_BUTTON =
  'rounded-md border border-field-border bg-graphite-850 px-4 py-2 text-sm font-semibold text-zinc-100 transition-colors hover:border-brass-400 hover:bg-graphite-800';
const TEST_BUTTON =
  'rounded-md border border-field-border bg-graphite-850 px-4 py-2 text-xs font-semibold text-zinc-100 transition-colors hover:border-brass-400 hover:bg-graphite-800 disabled:opacity-50';
const INPUT_FIELD =
  'w-full rounded-md border border-field-border bg-graphite-950 px-3.5 py-2.5 text-sm text-graphite-50 focus:border-brass-400';
const INFO_PANEL = 'rounded-lg border border-graphite-700 bg-graphite-950';

/** One required-plugin card. An unhealthy plugin shows the backend's note, which names the
 * cause and the fix (for musicbrainz: not listed, disabled_plugins, `enabled: no`, or a restart).
 * No config-writing control here: the wizard runs before the admin account exists, so those
 * endpoints would refuse it (QA B1); Enable MusicBrainz lives on System, after sign-in. */
export function RequiredPluginCard({ plugin }: { plugin: PluginHealthStatus }) {
  return (
    <div className={`${INFO_PANEL} p-2.5 text-xs`}>
      <div className="flex items-center justify-between">
        <div className="min-w-0 pr-2">
          <div className="font-semibold text-graphite-50 truncate">{plugin.display_name || plugin.name}</div>
          <div className="text-xs text-zinc-400 truncate">{plugin.description}</div>
        </div>
        <span className={`shrink-0 px-2 py-0.5 rounded-md text-xs font-bold ${
          plugin.healthy
            ? 'bg-emerald-950/80 text-emerald-400 border border-emerald-800'
            : 'bg-amber-950/80 text-amber-400 border border-amber-800'
        }`}>
          {plugin.healthy ? <><span aria-hidden="true">✓</span> Ready</> : <><WarningIcon /> Action required</>}
        </span>
      </div>
      {!plugin.healthy && plugin.note && <p className="mt-2 text-amber-200">{plugin.note}</p>}
      {plugin.cause === 'listed_not_loaded' && (
        <p className="mt-1 text-zinc-300">Restart needed: Beets loads plugins only when Web Manager starts.</p>
      )}
      {plugin.name === 'musicbrainz' && !plugin.healthy && plugin.cause !== 'listed_not_loaded' && (
        <p className="mt-1 text-zinc-300">
          {plugin.cause === 'not_listed'
            ? 'You can finish setup without it. Finish setup, then use System → Enable MusicBrainz (or Settings › config.yaml); or edit config.yaml on the server now and restart Web Manager.'
            : 'You can finish setup without it. Finish setup, then make the change the note above describes in Settings › config.yaml; or edit config.yaml on the server now and restart Web Manager.'}
        </p>
      )}
    </div>
  );
}

/** After Finish: a warning (e.g. MusicBrainz not loaded) stays until the user moves on; with none,
 * the wizard redirects as before (QA N5). */
export function SetupCompleteNotice({ warnings }: { warnings: SetupCompleteWarning[] }) {
  return (
    <div className="rounded-lg border border-emerald-500/30 bg-emerald-950/40 p-6 text-center">
      <div className="mx-auto flex size-12 items-center justify-center rounded-full bg-emerald-500/20 text-emerald-400">
        <svg aria-hidden="true" className="size-6" fill="none" viewBox="0 0 24 24" strokeWidth="2" stroke="currentColor">
          <path strokeLinecap="round" strokeLinejoin="round" d="m4.5 12.75 6 6 9-13.5" />
        </svg>
      </div>
      <h3 className="mt-3 font-display text-lg font-semibold text-emerald-200">Setup Complete!</h3>
      {warnings.length > 0 ? (
        <>
          <div role="alert" className="mt-3 space-y-1 rounded-md border border-amber-500/40 bg-amber-950/40 p-3 text-left text-sm text-amber-200">
            {warnings.map((w) => <p key={w.id}>{w.message}</p>)}
          </div>
          <a href="/" className="mt-3 inline-block text-sm font-semibold text-brass-300 underline">Continue to the library</a>
        </>
      ) : (
        <p className="mt-1 text-sm text-success">Redirecting to library dashboard…</p>
      )}
    </div>
  );
}

/** Review-screen MusicBrainz row, from /api/setup/status integrations.musicbrainz (never assumed). */
export function MusicBrainzSummaryRow({ integration }: { integration?: SetupStatusResponse['integrations'][string] }) {
  const state = integration?.state;
  const label = state === 'connected' ? 'Connected' : state ? 'Not connected' : 'Unknown';
  return (
    <div className="py-2">
      <div className="flex justify-between items-center">
        <span className="text-zinc-400">MusicBrainz</span>
        <span className={`font-semibold ${state === 'connected' ? 'text-success' : 'text-amber-400'}`}>{label}</span>
      </div>
      {state !== 'connected' && (
        <p className="mt-1 text-amber-200">
          {integration?.note || 'Setup status did not report MusicBrainz. Go back to Beets Plugins and press Recheck.'}
        </p>
      )}
    </div>
  );
}

/** Finish's three steps, resumable (#892 review 4): `progress` remembers what already succeeded,
 * so a retry after a failed env save or completion does not create the admin again (that answers
 * 409 and the session from the first attempt is already in place). */
export async function finishSetupSteps(
  progress: { adminCreated: boolean; envSaved: boolean },
  steps: {
    createAdmin: () => Promise<{ ok: boolean; error?: string | null }>;
    saveEnv: () => Promise<unknown>;
    complete: () => Promise<SetupCompleteResponse>;
  },
): Promise<SetupCompleteResponse> {
  if (!progress.adminCreated) {
    const res = await steps.createAdmin();
    if (!res.ok) throw new Error(res.error || 'Failed to create administrator account.');
    progress.adminCreated = true;
  }
  if (!progress.envSaved) {
    await steps.saveEnv();
    progress.envSaved = true;
  }
  const res = await steps.complete();
  if (!res.ok) throw new Error('Failed to mark setup complete.');
  return res;
}

export default function FirstRunSetup() {
  const [currentStep, setCurrentStep] = useState<number>(1);
  const [setupStatus, setSetupStatus] = useState<SetupStatusResponse | null>(null);

  // Admin credentials state
  const [username, setUsername] = useState('admin');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);

  // Connection testing states
  const [beetsStatus, setBeetsStatus] = useState<{ testing: boolean; ok?: boolean; message?: string; error?: string }>({ testing: false });
  const [showBeetsDetails, setShowBeetsDetails] = useState(false);

  // Plugins state
  const [pluginsReport, setPluginsReport] = useState<BeetsPluginsReport | null>(null);
  const [pluginsLoading, setPluginsLoading] = useState(false);
  const [pluginsActionMessage, setPluginsActionMessage] = useState<{ text: string; ok: boolean } | null>(null);

  // MusicBrainz state
  const [mbStatus, setMbStatus] = useState<{ testing: boolean; ok?: boolean; message?: string; error?: string }>({ testing: false });

  // AcoustID state
  const [acoustidKey, setAcoustidKey] = useState('');
  const [acoustidStatus, setAcoustidStatus] = useState<{ testing: boolean; ok?: boolean; message?: string; error?: string }>({ testing: false });
  const [acoustidSkipped, setAcoustidSkipped] = useState(false);

  // AI state
  const [aiApiKey, setAiApiKey] = useState('');
  const [aiBaseUrl, setAiBaseUrl] = useState(DEFAULT_AI_BASE_URL);
  const [aiModel, setAiModel] = useState('gpt-4o-mini');
  const [aiStatus, setAiStatus] = useState<{ testing: boolean; ok?: boolean; message?: string; error?: string }>({ testing: false });
  const [aiSkipped, setAiSkipped] = useState(false);

  // Plex state
  const [plexUrl, setPlexUrl] = useState('');
  const [plexToken, setPlexToken] = useState('');
  const [plexStatus, setPlexStatus] = useState<{ testing: boolean; ok?: boolean; message?: string; error?: string }>({ testing: false });
  const [plexSkipped, setPlexSkipped] = useState(false);

  // Wizard execution state
  const [finishing, setFinishing] = useState(false);
  const [finishError, setFinishError] = useState<string | null>(null);
  const [finishSuccess, setFinishSuccess] = useState(false);
  const [finishWarnings, setFinishWarnings] = useState<SetupCompleteWarning[]>([]);
  const finishProgress = useRef({ adminCreated: false, envSaved: false });
  // Mirrors finishProgress.adminCreated for rendering: the account exists, so the fields lock.
  const [adminCreated, setAdminCreated] = useState(false);

  useEffect(() => {
    getSetupStatus().then((status) => {
      setSetupStatus(status);
      if (status.plugins) {
        setPluginsReport(status.plugins);
      }
      if (status.beets?.version) {
        setBeetsStatus({ testing: false, ok: true, message: `Embedded Beets ${status.beets.version}` });
      }
    }).catch(() => {
      // Ignore
    });
    // #892 QA R1: after a reload or restart the Finish progress is gone. Signed in with first-run
    // no longer required means the admin account already exists: resume from there.
    getAuthMe().then((me) => {
      if (me.authenticated && me.first_run_required === false) {
        finishProgress.current.adminCreated = true;
        setAdminCreated(true);
      }
    }).catch(() => {});
  }, []);

  // Password requirements calculation
  const minLength = 16;
  const hasLength = password.length >= minLength;
  const passwordsMatch = password !== '' && password === confirmPassword;
  // The account already exists (locked fields): nothing left to validate here.
  const adminFormValid = adminCreated || (username.trim() !== '' && passwordsMatch && hasLength);

  // Actions
  const handleTestBeets = async () => {
    setBeetsStatus({ testing: true });
    try {
      const res = await testSetupBeets();
      if (res.ok) {
        setBeetsStatus({ testing: false, ok: true, message: res.message || `Embedded Beets ${res.beets_version || res.version}` });
      } else {
        setBeetsStatus({ testing: false, ok: false, error: res.error || 'Embedded Beets failed its check. Review the Beets config.yaml and the /config, /music and /downloads mounts.' });
      }
    } catch (err: unknown) {
      const msg = errorMessage(err, 'Could not run the embedded Beets check.');
      setBeetsStatus({ testing: false, ok: false, error: msg });
    }
  };

  const handleTestMB = async () => {
    setMbStatus({ testing: true });
    try {
      const res = await testSetupMusicBrainz();
      if (res.ok) {
        setMbStatus({ testing: false, ok: true, message: 'MusicBrainz connection successful.' });
      } else {
        setMbStatus({ testing: false, ok: false, error: res.error || 'Could not reach MusicBrainz.' });
      }
    } catch (err: unknown) {
      const msg = errorMessage(err, 'MusicBrainz test failed.');
      setMbStatus({ testing: false, ok: false, error: msg });
    }
  };

  const handleTestAcoustid = async () => {
    setAcoustidStatus({ testing: true });
    try {
      const res = await testSetupAcoustid({ api_key: acoustidKey });
      if (res.ok) {
        setAcoustidStatus({ testing: false, ok: true, message: 'AcoustID ready.' });
      } else {
        setAcoustidStatus({ testing: false, ok: false, error: res.error || 'AcoustID check failed.' });
      }
    } catch (err: unknown) {
      const msg = errorMessage(err, 'AcoustID test failed.');
      setAcoustidStatus({ testing: false, ok: false, error: msg });
    }
  };

  const handleTestAi = async () => {
    setAiStatus({ testing: true });
    try {
      const res = await testSetupAi({ api_key: aiApiKey, base_url: effectiveAiBaseUrl(aiBaseUrl), model: aiModel });
      if (res.ok) {
        setAiStatus({ testing: false, ok: true, message: `Connected to AI Provider (${aiModel}).` });
      } else {
        setAiStatus({ testing: false, ok: false, error: res.error || 'Authentication failed. Check your API key.' });
      }
    } catch (err: unknown) {
      const msg = errorMessage(err, 'AI connection test failed.');
      setAiStatus({ testing: false, ok: false, error: msg });
    }
  };

  const handleTestPlex = async () => {
    setPlexStatus({ testing: true });
    try {
      const res = await testSetupPlex({ url: plexUrl, token: plexToken });
      if (res.ok) {
        const libs = res.music_libraries?.length ? res.music_libraries.join(', ') : 'Music';
        setPlexStatus({ testing: false, ok: true, message: `Connected to Plex (Libraries: ${libs}).` });
      } else {
        setPlexStatus({ testing: false, ok: false, error: res.error || 'Could not connect to Plex.' });
      }
    } catch (err: unknown) {
      const msg = errorMessage(err, 'Plex test failed.');
      setPlexStatus({ testing: false, ok: false, error: msg });
    }
  };

  const fetchPlugins = async () => {
    setPluginsLoading(true);
    try {
      const res = await getPluginsStatus();
      setPluginsReport(res);
    } catch {
      // Ignore
    } finally {
      setPluginsLoading(false);
    }
  };

  useEffect(() => {
    if (currentStep === 8 && !pluginsReport) {
      void fetchPlugins();
    }
  }, [currentStep, pluginsReport]);

  const handleVerifyPlugins = async () => {
    setPluginsLoading(true);
    setPluginsActionMessage(null);
    try {
      const res = await verifyPlugins();
      setPluginsReport(res);
      getSetupStatus().then(setSetupStatus).catch(() => {});
      setPluginsActionMessage({
        text: res.ok ? 'All required plugins verified healthy.' : 'Some plugins have unresolved issues.',
        ok: res.ok,
      });
    } catch (err: unknown) {
      const msg = errorMessage(err, 'Plugin verification failed.');
      setPluginsActionMessage({ text: msg, ok: false });
    } finally {
      setPluginsLoading(false);
    }
  };

  const handleFinishSetup = async () => {
    setFinishing(true);
    setFinishError(null);
    try {
      const completeRes = await finishSetupSteps(finishProgress.current, {
        createAdmin: () => submitFirstRunSetup({ username: username.trim(), password }),
        saveEnv: async () => {
          const envUpdates: Record<string, string> = {};
          if (acoustidKey && !acoustidSkipped) envUpdates['ACOUSTID_API_KEY'] = acoustidKey;
          if (aiApiKey && !aiSkipped) Object.assign(envUpdates, aiSetupEnv(aiApiKey, aiBaseUrl, aiModel));
          if (plexUrl && plexToken && !plexSkipped) {
            envUpdates['PLEX_URL'] = plexUrl;
            envUpdates['PLEX_TOKEN'] = plexToken;
          }
          if (Object.keys(envUpdates).length > 0) await saveSetupEnv({ variables: envUpdates });
        },
        complete: completeSetup,
      });

      const warnings = completeRes.warnings ?? [];
      setFinishWarnings(warnings);
      setFinishSuccess(true);
      if (warnings.length === 0) {
        setTimeout(() => {
          window.location.href = '/';
        }, 1500);
      }
    } catch (err: unknown) {
      const msg = errorMessage(err, 'An error occurred while finishing setup.');
      setFinishError(msg);
    } finally {
      setAdminCreated(finishProgress.current.adminCreated);
      setFinishing(false);
    }
  };

  const steps = [
    { num: 1, title: 'Welcome' },
    { num: 2, title: 'Admin' },
    { num: 3, title: 'Beets' },
    { num: 4, title: 'Library Paths' },
    { num: 5, title: 'MusicBrainz' },
    { num: 6, title: 'AcoustID' },
    { num: 7, title: 'AI Provider' },
    { num: 8, title: 'Plugins' },
    { num: 9, title: 'Plex' },
    { num: 10, title: 'Review' },
  ];

  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-graphite-950 px-4 py-8 text-graphite-50">
      <div className="w-full max-w-2xl space-y-6">
        {/* Header */}
        <div className="flex flex-col items-center text-center">
          {/* The owner's neon sign (the actual file, unaltered); the h1 below names the page. */}
          <img alt="" className="login-sign w-64 max-w-full" decoding="async" height={362} src={NEON_SIGN_SRC} width={1086} />
          <h1 className="mt-3 font-display text-2xl font-semibold text-graphite-50 sm:text-3xl">
            Beets Web Manager Setup
          </h1>
          <p className="mt-1 text-sm text-zinc-400">
            Initial application configuration & engine verification
          </p>
        </div>

        {/* Step Indicator */}
        <div className="flex items-center justify-between rounded-lg border border-graphite-700 bg-graphite-900 p-2.5">
          {steps.map((s) => {
            const isCurrent = s.num === currentStep;
            const isDone = s.num < currentStep;
            return (
              <button
                key={s.num}
                onClick={() => {
                  if (isDone) setCurrentStep(s.num);
                }}
                disabled={!isDone}
                title={s.title}
                aria-label={`Step ${s.num}: ${s.title}`}
                aria-current={isCurrent ? 'step' : undefined}
                className={`flex size-7 items-center justify-center rounded-md text-xs font-semibold transition-colors ${
                  isCurrent
                    ? 'bg-brass-500 text-graphite-950'
                    : isDone
                    ? 'cursor-pointer border border-brass-700 bg-graphite-900 text-brass-300 hover:border-brass-400 hover:bg-graphite-850'
                    : 'border border-graphite-700 bg-graphite-900 text-muted'
                }`}
              >
                {isDone ? '✓' : s.num}
              </button>
            );
          })}
        </div>

        {/* Wizard Card Body */}
        <div className="rounded-lg border border-graphite-700 border-t-brass-700/70 bg-graphite-900 p-6 sm:p-8">
          {/* STEP 1: Welcome */}
          {currentStep === 1 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">Welcome to Beets Web Manager</h2>
                <p className="mt-2 text-sm leading-relaxed text-zinc-300">
                  This application runs Beets in-process (embedded in the same container) against your existing Beets library and configuration, and provides a browser-based interface for importing, matching, reviewing, cleaning, and managing your music library.
                </p>
              </div>

              {/* Architecture Representation — open composition on a rule, not a nested panel */}
              <div className="my-6 border-t border-graphite-700 pt-5 text-center">
                <p className="mb-3 text-xs font-semibold text-muted">
                  System architecture
                </p>
                <div className="flex flex-wrap items-center justify-center gap-3 text-sm font-mono text-zinc-200">
                  <span className="rounded-md border border-graphite-700 bg-graphite-800 px-3 py-1.5">Browser</span>
                  <span className="font-bold text-brass-400">&rarr;</span>
                  <span className="rounded-md border border-brass-700/80 bg-brass-950/80 px-3 py-1.5 font-semibold text-brass-200">beets-web-manager</span>
                  <span className="font-bold text-brass-400">&rarr;</span>
                  <span className="rounded-md border border-graphite-700 bg-graphite-800 px-3 py-1.5">Beets (embedded)</span>
                </div>
              </div>

              <div className="pt-2 flex justify-end">
                <button
                  type="button"
                  onClick={() => setCurrentStep(2)}
                  className={PRIMARY_BUTTON}
                >
                  Get Started &rarr;
                </button>
              </div>
            </div>
          )}

          {/* STEP 2: Administrator Account */}
          {currentStep === 2 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">Create Administrator Account</h2>
                <p className="mt-1 text-sm text-zinc-400">
                  Set the primary username and password used to sign in to Beets Web Manager.
                </p>
                {adminCreated && (
                  <p role="status" className="mt-2 text-sm text-amber-200">
                    The administrator account already exists. To change its username or password, finish setup,
                    then open Settings › Account (in the user menu at the top right).
                  </p>
                )}
              </div>

              <div className="space-y-4">
                <div>
                  <label htmlFor="setup-username" className="block text-xs font-semibold text-zinc-300">
                    Username
                  </label>
                  <input
                    id="setup-username"
                    name="username"
                    autoComplete="username"
                    type="text"
                    value={username}
                    onChange={(e) => setUsername(e.target.value)}
                    className={`mt-1.5 ${INPUT_FIELD}`}
                    disabled={adminCreated}
                    required
                  />
                </div>

                <div>
                  <label htmlFor="setup-password" className="block text-xs font-semibold text-zinc-300">
                    Password
                  </label>
                  <div className="relative mt-1.5">
                    <input
                      id="setup-password"
                      name="new-password"
                      autoComplete="new-password"
                      type={showPassword ? 'text' : 'password'}
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      className="w-full rounded-md border border-field-border bg-graphite-950 py-2.5 pl-3.5 pr-10 text-sm text-graphite-50 focus:border-brass-400"
                      disabled={adminCreated}
                      required
                    />
                    <button
                      type="button"
                      aria-controls="setup-password"
                      aria-pressed={showPassword}
                      aria-label={showPassword ? 'Hide password' : 'Show password'}
                      onClick={() => setShowPassword(!showPassword)}
                      className="absolute inset-y-0 right-0 flex items-center pr-3 text-xs font-medium text-zinc-400 hover:text-zinc-200"
                    >
                      {showPassword ? 'Hide' : 'Show'}
                    </button>
                  </div>
                </div>

                <div>
                  <label htmlFor="setup-confirm-password" className="block text-xs font-semibold text-zinc-300">
                    Confirm password
                  </label>
                  <input
                    id="setup-confirm-password"
                    name="confirm-password"
                    autoComplete="new-password"
                    type="password"
                    value={confirmPassword}
                    onChange={(e) => setConfirmPassword(e.target.value)}
                    className={`mt-1.5 ${INPUT_FIELD}`}
                    disabled={adminCreated}
                    required
                  />
                  {confirmPassword && !passwordsMatch && (
                    <p className="mt-1 text-xs text-danger-text">Passwords do not match</p>
                  )}
                </div>

                {/* Password Requirements — open on a rule, not a nested panel */}
                <div className="border-t border-graphite-700 pt-4 text-xs">
                  <p className="mb-2 font-semibold text-zinc-400">Password Requirements:</p>
                  <ul className="space-y-1 text-zinc-400">
                    <li className={`flex items-center gap-1.5 ${hasLength ? 'font-medium text-success' : ''}`}>
                      <span>{hasLength ? '✓' : '•'}</span> At least {minLength} characters
                    </li>
                    <li className="flex items-center gap-1.5 text-muted">
                      Long passphrases are supported; uppercase, numbers, and symbols are not mandatory.
                    </li>
                  </ul>
                </div>
              </div>

              <div className="pt-2 flex justify-between">
                <button
                  type="button"
                  onClick={() => setCurrentStep(1)}
                  className={SECONDARY_BUTTON}
                >
                  &larr; Back
                </button>
                <button
                  type="button"
                  onClick={() => setCurrentStep(3)}
                  disabled={!adminFormValid}
                  className={PRIMARY_BUTTON}
                >
                  Continue &rarr;
                </button>
              </div>
            </div>
          )}

          {/* STEP 3: Embedded Beets check */}
          {currentStep === 3 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">Embedded Beets Check</h2>
                <p className="mt-1 text-sm text-zinc-400">
                  Verify that the Beets library embedded in Web Manager loads your Beets config.yaml and opens its library database. There is no separate Beets container.
                </p>
              </div>

              <div className={`${INFO_PANEL} space-y-3 p-4`}>
                <div className="flex items-center justify-between">
                  <div>
                    <span className="block text-xs font-semibold text-zinc-400">Runtime</span>
                    <span className="text-sm font-mono text-graphite-50">in-process</span>
                  </div>
                  <div>
                    <span className="block text-xs font-semibold text-zinc-400">Status</span>
                    {beetsStatus.testing ? (
                      <span className="text-xs font-medium text-amber-400">Checking…</span>
                    ) : beetsStatus.ok ? (
                      <span className="inline-flex items-center gap-1 text-xs font-bold text-success">
                        <span>✓</span> Ready
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 text-xs font-bold text-danger-text">
                        <span>✕</span> Not Ready
                      </span>
                    )}
                  </div>
                </div>

                {beetsStatus.message && (
                  <div className="rounded-md border border-emerald-500/30 bg-emerald-950/40 p-3 text-xs text-emerald-300">
                    {beetsStatus.message}
                  </div>
                )}

                {beetsStatus.error && (
                  <div className="rounded-md border border-red-500/30 bg-red-950/40 p-3 text-xs text-red-300 space-y-2">
                    <p>{beetsStatus.error}</p>
                    <button
                      type="button"
                      onClick={() => setShowBeetsDetails(!showBeetsDetails)}
                      className="text-xs underline text-danger-text hover:text-red-200"
                    >
                      {showBeetsDetails ? 'Hide technical details' : 'Show technical details'}
                    </button>
                    {showBeetsDetails && (
                      <div className="font-mono text-xs text-zinc-400 bg-graphite-950 p-2 rounded-md border border-graphite-700">
                        Beets: {setupStatus?.beets?.path || 'Beets inside Web Manager'}<br />
                        Available: {setupStatus?.beets?.available ? 'Yes' : 'No'}
                      </div>
                    )}
                  </div>
                )}

                <button
                  type="button"
                  onClick={handleTestBeets}
                  disabled={beetsStatus.testing}
                  className={TEST_BUTTON}
                >
                  {beetsStatus.testing ? 'Checking…' : 'Run Check'}
                </button>
              </div>

              <div className="pt-2 flex justify-between">
                <button
                  type="button"
                  onClick={() => setCurrentStep(2)}
                  className={SECONDARY_BUTTON}
                >
                  &larr; Back
                </button>
                <button
                  type="button"
                  onClick={() => setCurrentStep(4)}
                  disabled={!beetsStatus.ok}
                  className={PRIMARY_BUTTON}
                >
                  Continue &rarr;
                </button>
              </div>
            </div>
          )}

          {/* STEP 4: Library Paths */}
          {currentStep === 4 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">Library Paths</h2>
                <p className="mt-1 text-sm text-zinc-400">
                  Detected path configuration and read/write availability for Beets.
                </p>
              </div>

              <div className="space-y-3">
                {[
                  { name: 'Beets Configuration', key: 'beets_config', path: setupStatus?.paths?.beets_config?.path || '/config/config.yaml', exists: setupStatus?.paths?.beets_config?.exists },
                  { name: 'Music Library', key: 'music_library', path: setupStatus?.paths?.music_library?.path || '/music', readable: setupStatus?.paths?.music_library?.readable, writable: setupStatus?.paths?.music_library?.writable },
                  { name: 'Import / Staging Directory', key: 'downloads', path: setupStatus?.paths?.downloads?.path || '/downloads', readable: setupStatus?.paths?.downloads?.readable, writable: setupStatus?.paths?.downloads?.writable },
                ].map((item) => (
                  <div key={item.key} className={`${INFO_PANEL} p-3.5 flex items-center justify-between text-xs`}>
                    <div>
                      <span className="block font-semibold text-graphite-50">{item.name}</span>
                      <span className="font-mono text-zinc-400 text-xs">{item.path}</span>
                    </div>
                    <div>
                      {item.writable !== undefined ? (
                        item.writable ? (
                          <span className="rounded-md bg-emerald-950 border border-emerald-800 px-2 py-1 text-emerald-400 font-semibold">Available</span>
                        ) : item.readable ? (
                          <span className="rounded-md bg-amber-950 border border-amber-800 px-2 py-1 text-amber-400 font-semibold">Read Only</span>
                        ) : (
                          <span className="rounded-md bg-red-950 border border-red-800 px-2 py-1 text-danger-text font-semibold">Missing / Permission Error</span>
                        )
                      ) : item.exists ? (
                        <span className="rounded-md bg-emerald-950 border border-emerald-800 px-2 py-1 text-emerald-400 font-semibold">Found</span>
                      ) : (
                        <span className="rounded-md bg-amber-950 border border-amber-800 px-2 py-1 text-amber-400 font-semibold">Not Found</span>
                      )}
                    </div>
                  </div>
                ))}
              </div>

              <div className="pt-2 flex justify-between">
                <button
                  type="button"
                  onClick={() => setCurrentStep(3)}
                  className={SECONDARY_BUTTON}
                >
                  &larr; Back
                </button>
                <button
                  type="button"
                  onClick={() => setCurrentStep(5)}
                  className={PRIMARY_BUTTON}
                >
                  Continue &rarr;
                </button>
              </div>
            </div>
          )}

          {/* STEP 5: MusicBrainz */}
          {currentStep === 5 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">MusicBrainz Metadata</h2>
                <p className="mt-1 text-sm text-zinc-400">
                  MusicBrainz is used as the authoritative identity evidence source.
                </p>
              </div>

              <div className={`${INFO_PANEL} space-y-3 p-4`}>
                <p className="text-xs text-zinc-300">
                  Public MusicBrainz lookups do not require user credentials.
                </p>

                {mbStatus.message && (
                  <div className="rounded-md border border-emerald-500/30 bg-emerald-950/40 p-3 text-xs text-emerald-300">
                    {mbStatus.message}
                  </div>
                )}

                {mbStatus.error && (
                  <div className="rounded-md border border-red-500/30 bg-red-950/40 p-3 text-xs text-red-300">
                    {mbStatus.error}
                  </div>
                )}

                <button
                  type="button"
                  onClick={handleTestMB}
                  disabled={mbStatus.testing}
                  className={TEST_BUTTON}
                >
                  {mbStatus.testing ? 'Testing…' : 'Test MusicBrainz'}
                </button>
              </div>

              <div className="pt-2 flex justify-between">
                <button
                  type="button"
                  onClick={() => setCurrentStep(4)}
                  className={SECONDARY_BUTTON}
                >
                  &larr; Back
                </button>
                <button
                  type="button"
                  onClick={() => setCurrentStep(6)}
                  className={PRIMARY_BUTTON}
                >
                  Continue &rarr;
                </button>
              </div>
            </div>
          )}

          {/* STEP 6: AcoustID */}
          {currentStep === 6 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">AcoustID (Optional)</h2>
                <p className="mt-1 text-sm text-zinc-400">
                  AcoustID audio fingerprinting lookups. Use an <em>application</em> key from acoustid.org/new-application;
                  your account's user key is only for submissions and is set separately (ACOUSTID_USER_KEY).
                </p>
              </div>

              <div className="space-y-4">
                <div>
                  <label htmlFor="setup-acoustid-key" className="block text-xs font-semibold text-zinc-300">
                    AcoustID application API key
                  </label>
                  <input
                    id="setup-acoustid-key"
                    type="text"
                    value={acoustidKey}
                    onChange={(e) => setAcoustidKey(e.target.value)}
                    placeholder="Optional application key"
                    className={`mt-1.5 ${INPUT_FIELD}`}
                  />
                </div>

                {acoustidStatus.message && (
                  <div className="rounded-md border border-emerald-500/30 bg-emerald-950/40 p-3 text-xs text-emerald-300">
                    {acoustidStatus.message}
                  </div>
                )}

                {acoustidStatus.error && (
                  <div className="rounded-md border border-amber-500/30 bg-amber-950/40 p-3 text-xs text-amber-300">
                    {acoustidStatus.error}
                  </div>
                )}

                <button
                  type="button"
                  onClick={handleTestAcoustid}
                  disabled={acoustidStatus.testing}
                  className={TEST_BUTTON}
                >
                  {acoustidStatus.testing ? 'Testing…' : 'Test AcoustID'}
                </button>
              </div>

              <div className="pt-2 flex justify-between">
                <button
                  type="button"
                  onClick={() => setCurrentStep(5)}
                  className={SECONDARY_BUTTON}
                >
                  &larr; Back
                </button>
                <div className="flex gap-2">
                  <button
                    type="button"
                    onClick={() => {
                      setAcoustidSkipped(true);
                      setCurrentStep(7);
                    }}
                    className={SECONDARY_BUTTON}
                  >
                    Skip for now
                  </button>
                  <button
                    type="button"
                    onClick={() => setCurrentStep(7)}
                    className={PRIMARY_BUTTON}
                  >
                    Continue &rarr;
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* STEP 7: AI Provider Setup */}
          {currentStep === 7 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">AI Provider (Optional)</h2>
                <p className="mt-1 text-sm text-zinc-400">
                  Configure an optional AI provider for supplemental matching suggestions. Matching and
                  import use MusicBrainz and AcoustID and work without one, so you can leave this blank.
                </p>
              </div>

              <div className="space-y-4">
                <div>
                  <label htmlFor="setup-ai-key" className="block text-xs font-semibold text-zinc-300">
                    API key
                  </label>
                  <input
                    id="setup-ai-key"
                    type="password"
                    value={aiApiKey}
                    onChange={(e) => setAiApiKey(e.target.value)}
                    placeholder="sk-..."
                    className={`mt-1.5 ${INPUT_FIELD}`}
                  />
                </div>

                <div className="grid grid-cols-2 gap-4">
                  <div>
                    <label htmlFor="setup-ai-base-url" className="block text-xs font-semibold text-zinc-300">
                      Base URL
                    </label>
                    <input
                      id="setup-ai-base-url"
                      type="text"
                      value={aiBaseUrl}
                      onChange={(e) => setAiBaseUrl(e.target.value)}
                      className={`mt-1.5 ${INPUT_FIELD}`}
                    />
                  </div>
                  <div>
                    <label htmlFor="setup-ai-model" className="block text-xs font-semibold text-zinc-300">
                      Model
                    </label>
                    <input
                      id="setup-ai-model"
                      type="text"
                      value={aiModel}
                      onChange={(e) => setAiModel(e.target.value)}
                      className={`mt-1.5 ${INPUT_FIELD}`}
                    />
                  </div>
                </div>

                {aiStatus.message && (
                  <div className="rounded-md border border-emerald-500/30 bg-emerald-950/40 p-3 text-xs text-emerald-300">
                    {aiStatus.message}
                  </div>
                )}

                {aiStatus.error && (
                  <div className="rounded-md border border-red-500/30 bg-red-950/40 p-3 text-xs text-red-300">
                    {aiStatus.error}
                  </div>
                )}

                <button
                  type="button"
                  onClick={handleTestAi}
                  disabled={aiStatus.testing || !aiApiKey}
                  className={TEST_BUTTON}
                >
                  {aiStatus.testing ? 'Testing…' : 'Test AI Connection'}
                </button>
              </div>

              <div className="pt-2 flex justify-between">
                <button
                  type="button"
                  onClick={() => setCurrentStep(6)}
                  className={SECONDARY_BUTTON}
                >
                  &larr; Back
                </button>
                <div className="flex gap-2">
                  <button
                    type="button"
                    onClick={() => {
                      setAiSkipped(true);
                      setCurrentStep(8);
                    }}
                    className={SECONDARY_BUTTON}
                  >
                    Skip for now
                  </button>
                  <button
                    type="button"
                    onClick={() => setCurrentStep(8)}
                    className={PRIMARY_BUTTON}
                  >
                    Continue &rarr;
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* STEP 8: Beets Plugins */}
          {currentStep === 8 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">Beets Plugins</h2>
                <p className="mt-1 text-sm text-zinc-400">
                  Beets runs inside Web Manager with its required plugins built in. Add optional plugins to `plugins:` in config.yaml.
                </p>
              </div>

              {/* Status & Actions Banner */}
              {pluginsReport && (
                <div className={`rounded-lg border p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 ${
                  pluginsReport.all_required_healthy
                    ? 'border-emerald-500/30 bg-emerald-950/30 text-emerald-200'
                    : 'border-amber-500/40 bg-amber-950/40 text-amber-200'
                }`}>
                  <div className="flex items-center gap-3">
                    <span className={`flex size-8 shrink-0 items-center justify-center rounded-md font-bold text-sm ${
                      pluginsReport.all_required_healthy ? 'bg-emerald-500/20 text-emerald-300' : 'bg-amber-500/20 text-amber-300'
                    }`}>
                      {pluginsReport.all_required_healthy ? '✓' : <WarningIcon />}
                    </span>
                    <div>
                      <div className="text-sm font-bold">
                        {pluginsReport.verification_failed
                          ? 'Beets plugins could not be verified'
                          : pluginsReport.all_required_healthy
                          ? `All ${pluginsReport.required_count} required plugins healthy`
                          : `${pluginsReport.required_healthy_count} of ${pluginsReport.required_count} required plugins ready`}
                      </div>
                      <div className="text-xs opacity-80">
                        {pluginsReport.verification_failed
                          ? 'Their state is unknown. Check the server log, then press Verify again.'
                          : pluginsReport.all_required_healthy
                          ? 'Beets plugin configuration and runtime dependencies are verified.'
                          : 'See the plugin notes below, fix config.yaml on the server, and restart Web Manager.'}
                      </div>
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={handleVerifyPlugins}
                      disabled={pluginsLoading}
                      className="rounded-md border border-field-border bg-graphite-850 px-3 py-1.5 text-xs font-semibold text-zinc-100 transition-colors hover:border-brass-400 hover:bg-graphite-800 disabled:opacity-50"
                    >
                      {pluginsLoading ? 'Checking…' : 'Recheck'}
                    </button>
                  </div>
                </div>
              )}

              {pluginsActionMessage && (
                <div className={`rounded-md border p-3 text-xs ${
                  pluginsActionMessage.ok
                    ? 'border-emerald-500/30 bg-emerald-950/40 text-emerald-300'
                    : 'border-red-500/30 bg-red-950/40 text-red-300'
                }`}>
                  {pluginsActionMessage.text}
                </div>
              )}

              {/* Group 1: Required Core Plugins */}
              <div>
                <div className="flex items-center justify-between pb-1 mb-2 border-b border-graphite-700">
                  <h3 className="text-xs font-bold text-zinc-300">
                    Required core plugins ({pluginsReport?.categories?.required?.length || 0})
                  </h3>
                  <span className="text-xs text-muted">web and webmanager built in; musicbrainz must be in <code>plugins:</code></span>
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  {(pluginsReport?.categories?.required || []).map((plugin) => (
                    <RequiredPluginCard key={plugin.name} plugin={plugin} />
                  ))}
                </div>
              </div>

              {/* Group 2: Web Manager Bundled Extensions */}
              <div>
                <div className="flex items-center justify-between pb-1 mb-2 border-b border-graphite-700">
                  <h3 className="text-xs font-bold text-zinc-300">
                    Bundled Web Manager extensions
                  </h3>
                  <span className="text-xs text-muted">Shared /config/beetsplug</span>
                </div>
                <div className={`${INFO_PANEL} p-3 flex items-center justify-between text-xs`}>
                  <div>
                    <div className="font-semibold text-graphite-50">discpath (Multi-Disc Subfolders)</div>
                    <div className="text-xs text-zinc-400">
                      Web Manager multi-disc album directory formatting (<code>disc_subfolder</code> template field).
                    </div>
                  </div>
                  <span className={`shrink-0 px-2 py-0.5 rounded-md text-xs font-bold ${
                    pluginsReport?.categories?.required?.find((p) => p.name === 'discpath')?.healthy
                      ? 'bg-emerald-950/80 text-emerald-400 border border-emerald-800'
                      : 'bg-amber-950/80 text-amber-400 border border-amber-800'
                  }`}>
                    {pluginsReport?.categories?.required?.find((p) => p.name === 'discpath')?.healthy ? '✓ Loaded' : <><WarningIcon /> Not loaded</>}
                  </span>
                </div>
              </div>

              {/* Group 3: Optional & Integration Plugins */}
              <div>
                <div className="flex items-center justify-between pb-1 mb-2 border-b border-graphite-700">
                  <h3 className="text-xs font-bold text-zinc-300">
                    Optional & integration plugins ({((pluginsReport?.categories?.optional?.length || 0) + (pluginsReport?.categories?.integration?.length || 0))})
                  </h3>
                  <span className="text-xs text-muted">Enabled on demand via settings / token</span>
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  {[...(pluginsReport?.categories?.optional || []), ...(pluginsReport?.categories?.integration || [])].map((plugin) => (
                    <div
                      key={plugin.name}
                      className={`${INFO_PANEL} p-2.5 flex items-center justify-between text-xs`}
                    >
                      <div className="min-w-0 pr-2">
                        <div className="font-semibold text-graphite-50 truncate">{plugin.display_name || plugin.name}</div>
                        <div className="text-xs text-zinc-400 truncate">{plugin.description}</div>
                      </div>
                      <span className={`shrink-0 px-2 py-0.5 rounded-md text-xs font-bold ${
                        plugin.enabled
                          ? 'bg-emerald-950/80 text-emerald-400 border border-emerald-800'
                          : 'bg-graphite-800 text-zinc-400'
                      }`}>
                        {plugin.enabled ? <><span aria-hidden="true">✓</span> Enabled</> : <><span aria-hidden="true">○</span> Available</>}
                      </span>
                    </div>
                  ))}
                </div>
              </div>

              <div className="pt-2 flex justify-between">
                <button
                  type="button"
                  onClick={() => setCurrentStep(7)}
                  className={SECONDARY_BUTTON}
                >
                  &larr; Back
                </button>
                <button
                  type="button"
                  onClick={() => setCurrentStep(9)}
                  className={PRIMARY_BUTTON}
                >
                  Continue &rarr;
                </button>
              </div>
            </div>
          )}

          {/* STEP 9: Plex Integration */}
          {currentStep === 9 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">Plex Integration (Optional)</h2>
                <p className="mt-1 text-sm text-zinc-400">
                  Connect Plex Media Server to trigger library updates after library changes.
                </p>
              </div>

              <div className="space-y-4">
                <div>
                  <label htmlFor="setup-plex-url" className="block text-xs font-semibold text-zinc-300">
                    Plex URL
                  </label>
                  <input
                    id="setup-plex-url"
                    type="text"
                    value={plexUrl}
                    onChange={(e) => setPlexUrl(e.target.value)}
                    placeholder="http://plex.local:32400"
                    className={`mt-1.5 ${INPUT_FIELD}`}
                  />
                </div>

                <div>
                  <label htmlFor="setup-plex-token" className="block text-xs font-semibold text-zinc-300">
                    Plex token
                  </label>
                  <input
                    id="setup-plex-token"
                    type="password"
                    value={plexToken}
                    onChange={(e) => setPlexToken(e.target.value)}
                    placeholder="Token"
                    className={`mt-1.5 ${INPUT_FIELD}`}
                  />
                </div>

                {plexStatus.message && (
                  <div className="rounded-md border border-emerald-500/30 bg-emerald-950/40 p-3 text-xs text-emerald-300">
                    {plexStatus.message}
                  </div>
                )}

                {plexStatus.error && (
                  <div className="rounded-md border border-red-500/30 bg-red-950/40 p-3 text-xs text-red-300">
                    {plexStatus.error}
                  </div>
                )}

                <button
                  type="button"
                  onClick={handleTestPlex}
                  disabled={plexStatus.testing || !plexUrl || !plexToken}
                  className={TEST_BUTTON}
                >
                  {plexStatus.testing ? 'Testing…' : 'Test Plex'}
                </button>
              </div>

              <div className="pt-2 flex justify-between">
                <button
                  type="button"
                  onClick={() => setCurrentStep(8)}
                  className={SECONDARY_BUTTON}
                >
                  &larr; Back
                </button>
                <div className="flex gap-2">
                  <button
                    type="button"
                    onClick={() => {
                      setPlexSkipped(true);
                      setCurrentStep(10);
                    }}
                    className={SECONDARY_BUTTON}
                  >
                    Skip for now
                  </button>
                  <button
                    type="button"
                    onClick={() => setCurrentStep(10)}
                    className={PRIMARY_BUTTON}
                  >
                    Review &rarr;
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* STEP 10: Review Configuration & Finish */}
          {currentStep === 10 && (
            <div className="space-y-5">
              <div>
                <h2 className="font-display text-xl font-semibold text-graphite-50">Review Configuration</h2>
                <p className="mt-1 text-sm text-zinc-400">
                  Review your selections before completing setup.
                </p>
              </div>

              {finishError && (
                <div className="rounded-md border border-red-500/40 bg-red-950/60 p-3.5 text-xs text-red-200">
                  <span className="font-semibold">Setup Error: </span>{finishError}
                </div>
              )}

              {finishSuccess ? (
                <SetupCompleteNotice warnings={finishWarnings} />
              ) : (
                <>
                  <div className={`${INFO_PANEL} p-4 divide-y divide-graphite-700 text-xs`}>
                    <div className="py-2 flex justify-between items-center">
                      <span className="text-zinc-400">Administrator</span>
                      <span className="font-semibold text-graphite-50">{username} (Configured)</span>
                    </div>
                    <div className="py-2 flex justify-between items-center">
                      <span className="text-zinc-400">Embedded Beets</span>
                      <span className={`font-semibold ${beetsStatus.ok ? 'text-success' : 'text-amber-400'}`}>
                        {beetsStatus.ok ? beetsStatus.message : 'Checking/Unverified'}
                      </span>
                    </div>
                    <div className="py-2 flex justify-between items-center">
                      <span className="text-zinc-400">Beets Plugins</span>
                      <span className={`font-semibold ${pluginsReport?.all_required_healthy ? 'text-success' : 'text-amber-400'}`}>
                        {pluginsReport?.verification_failed
                          ? 'Could not verify'
                          : pluginsReport?.all_required_healthy
                          ? `All ${pluginsReport.required_count} required plugins ready`
                          : `${pluginsReport?.required_healthy_count || 0}/${pluginsReport?.required_count || 0} required plugins ready`}
                      </span>
                    </div>
                    <div className="py-2 flex justify-between items-center">
                      <span className="text-zinc-400">Music Library</span>
                      <span className="font-mono text-zinc-300">{setupStatus?.paths?.music_library?.path || '/music'}</span>
                    </div>
                    <MusicBrainzSummaryRow integration={setupStatus?.integrations?.musicbrainz} />
                    <div className="py-2 flex justify-between items-center">
                      <span className="text-zinc-400">AcoustID</span>
                      <span className="font-semibold text-zinc-300">
                        {acoustidSkipped ? 'Not configured (Skipped)' : (acoustidKey ? 'Configured' : 'Default test key')}
                      </span>
                    </div>
                    <div className="py-2 flex justify-between items-center">
                      <span className="text-zinc-400">AI Provider</span>
                      <span className="font-semibold text-zinc-300">
                        {aiSkipped ? 'Not configured (Skipped)' : (aiApiKey ? `Configured (${aiModel})` : 'Not configured')}
                      </span>
                    </div>
                    <div className="py-2 flex justify-between items-center">
                      <span className="text-zinc-400">Plex</span>
                      <span className="font-semibold text-zinc-300">
                        {plexSkipped ? 'Not configured (Skipped)' : (plexUrl && plexToken ? 'Configured' : 'Not configured')}
                      </span>
                    </div>
                  </div>

                  <div className="pt-2 flex justify-between">
                    <button
                      type="button"
                      onClick={() => setCurrentStep(9)}
                      className={SECONDARY_BUTTON}
                    >
                      &larr; Back
                    </button>
                    <button
                      type="button"
                      onClick={handleFinishSetup}
                      disabled={finishing}
                      className={PRIMARY_BUTTON}
                    >
                      {finishing ? 'Finishing Setup…' : 'Finish Setup'}
                    </button>
                  </div>
                </>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
