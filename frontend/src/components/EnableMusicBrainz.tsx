import { useState } from 'react';
import { applyRecommendedPlugins, previewRecommendedPlugins } from '../api/client';
import type { MusicbrainzCause, RecommendedPluginsApplyResponse, RecommendedPluginsPreview } from '../api/types';
import { errorMessage } from '../lib/errors';

const BUTTON =
  'rounded-md border border-field-border bg-graphite-850 px-3 py-1.5 text-xs font-semibold text-zinc-100 transition-colors hover:border-brass-400 hover:bg-graphite-800 disabled:opacity-50';
const PRIMARY =
  'rounded-md bg-brass-500 px-3 py-1.5 text-xs font-semibold text-graphite-950 transition-colors hover:bg-brass-400 disabled:opacity-50';
const PLUGINS = ['musicbrainz'];
const STALE = 'config.yaml changed since the preview; review again.';

function isStalePreview(err: unknown): boolean {
  return (err as { httpStatus?: number } | null)?.httpStatus === 409
    && (err as { body?: { code?: string } }).body?.code === 'config_revision_conflict';
}

/** Adds `musicbrainz` to config.yaml's `plugins:` through the backend's preview/apply edit (#892 N4).
 * Offered only when the backend says the cause is `not_listed`; the result stays visible after the
 * caller refetches (the cause then becomes `listed_not_loaded` until Web Manager restarts). */
export function EnableMusicBrainz({ cause, onApplied }: { cause?: MusicbrainzCause | null; onApplied: () => void }) {
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<RecommendedPluginsPreview | null>(null);
  const [result, setResult] = useState<RecommendedPluginsApplyResponse | null>(null);
  const [error, setError] = useState('');

  if (result) {
    return (
      <div role="status" className="mt-2 rounded-md border border-emerald-500/30 bg-emerald-950/40 p-2.5 text-xs text-emerald-200">
        {result.changed ? (
          <>
            <p>Added {result.added.join(', ')} to <code>plugins:</code> in config.yaml.</p>
            {result.backup && <p>Backup of the previous file: <code className="break-all">{result.backup}</code></p>}
            {result.message && <p>{result.message}</p>}
          </>
        ) : (
          <p>config.yaml already lists musicbrainz; nothing was changed.</p>
        )}
      </div>
    );
  }
  if (cause !== 'not_listed') return null;

  const run = async (step: () => Promise<void>) => {
    setBusy(true);
    setError('');
    try {
      await step();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const loadPreview = () => run(async () => setPreview(await previewRecommendedPlugins(PLUGINS)));
  const apply = () => run(async () => {
    if (!preview) return;
    let res: RecommendedPluginsApplyResponse;
    try {
      res = await applyRecommendedPlugins(PLUGINS, preview.revision);
    } catch (err) {
      // The file changed after the preview: drop the stale plan so the user reviews the new one.
      if (isStalePreview(err)) setPreview(null);
      throw isStalePreview(err) ? new Error(STALE) : err;
    }
    if (!res.ok) throw new Error('config.yaml was not changed.');
    setPreview(null);
    setResult(res);
    onApplied();
  });

  return (
    <div className="mt-2 text-xs">
      {error && (
        <p role="alert" className="mb-2 rounded-md border border-red-500/30 bg-red-950/40 p-2 text-red-300">
          Enable MusicBrainz failed: {error} config.yaml was not changed by this step.
        </p>
      )}
      {preview ? (
        <div className="rounded-md border border-graphite-700 p-2.5 text-zinc-300">
          {preview.would_change ? (
            <p>Adds to plugins: in config.yaml: {preview.missing.join(', ')}. A backup of config.yaml is taken first.</p>
          ) : (
            <p>config.yaml already lists musicbrainz; there is nothing to add.</p>
          )}
          <details className="mt-1">
            <summary className="cursor-pointer text-zinc-400">Show the change (secret values masked)</summary>
            <pre className="mt-1 overflow-x-auto whitespace-pre-wrap text-zinc-400">{preview.diff}</pre>
          </details>
          <div className="mt-2 flex gap-2">
            {preview.would_change && (
              <button type="button" onClick={apply} disabled={busy} className={PRIMARY}>
                {busy ? 'Applying…' : 'Apply change'}
              </button>
            )}
            <button type="button" onClick={() => setPreview(null)} disabled={busy} className={BUTTON}>
              Cancel
            </button>
          </div>
        </div>
      ) : (
        <button type="button" onClick={loadPreview} disabled={busy} className={BUTTON}>
          {busy ? 'Checking…' : 'Enable MusicBrainz'}
        </button>
      )}
    </div>
  );
}
