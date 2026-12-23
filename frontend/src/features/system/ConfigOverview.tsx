import Alert from '@mui/material/Alert';
import LinearProgress from '@mui/material/LinearProgress';
import { useCallback, useEffect, useState } from 'react';
import { getConfigOverview } from '../../api/client';
import { errorMessage } from '../../lib/errors';
import type { ConfigOverviewSetting } from '../../api/types';

// Settings > Configuration Overview (#753 D1): a read-only table of where each
// setting comes from (effective source/layer) and whether a change needs a
// restart. No edit controls — the password/username change flow is the Security
// section. Values are redacted server-side: secrets are masked and host/
// container paths are withheld, so this panel never renders a plaintext secret.

const BADGE = 'rounded px-1.5 py-0.5 border';

function sourceBadge(source: string): { label: string; className: string } {
  switch (source) {
    case 'environment':
    case 'process':
      return { label: 'Environment', className: 'bg-emerald-950/70 text-emerald-300 border-emerald-800/80' };
    case 'persisted':
    case 'file':
      return { label: 'Saved settings', className: 'bg-blue-950/70 text-blue-300 border-blue-800/80' };
    case 'runtime':
      return { label: 'Runtime', className: 'bg-cyan-950/70 text-cyan-300 border-cyan-800/80' };
    case 'default':
    case 'example':
      return { label: 'Built-in default', className: 'bg-graphite-800 text-zinc-300 border-graphite-700' };
    default:
      return { label: 'Not set', className: 'bg-zinc-900 text-zinc-400 border-zinc-800' };
  }
}

const LAYER_LABEL: Record<string, string> = {
  app: 'App setting',
  secret: 'Secret',
  host: 'Host (Compose)',
  deployment: 'Deployment (Compose)',
  container: 'Container path',
  unknown: 'Advanced (env)',
};

function layerLabel(layer: string): string {
  return LAYER_LABEL[layer] ?? layer;
}

/** The redacted value status cell. Never renders a plaintext secret (the server
 * masks them); host/container-layer values arrive as null and show presence. */
function ValueStatus({ row }: { row: ConfigOverviewSetting }) {
  if (row.missing) {
    return <span className="text-warning">Not set</span>;
  }
  if (row.secret) {
    return <span className="font-mono text-zinc-400">{row.value || 'Set'}</span>;
  }
  if (row.value === null) {
    return <span className="text-zinc-300">Set (managed outside the app)</span>;
  }
  return <span className="break-all font-mono text-zinc-200">{row.value || 'Set'}</span>;
}

export function ConfigOverview() {
  const [settings, setSettings] = useState<ConfigOverviewSetting[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await getConfigOverview();
      setSettings(res.settings ?? []);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  if (error) {
    return <Alert severity="error">{error}</Alert>;
  }
  if (loading && settings === null) {
    return <LinearProgress aria-label="Loading configuration overview" sx={{ borderRadius: 1 }} />;
  }
  if (!settings || settings.length === 0) {
    return <p className="m-0 text-sm text-muted">No configuration settings to show.</p>;
  }

  // Below sm each row becomes a stacked card (name + chips, Value, Change, then Source and Layer) so
  // a phone shows what is set and what a change needs without scrolling sideways; sm and up keep
  // the table. One DOM for both: explicit table roles keep the semantics when display changes.
  const CELL = 'px-3 py-2 max-sm:px-0 max-sm:py-0';
  const MOBILE_LABEL = 'liner-label mr-2 sm:hidden';
  return (
    <div className="crate min-w-0 overflow-x-auto rounded-sm">
      <table role="table" className="w-full border-collapse text-sm max-sm:block sm:min-w-[40rem]" aria-label="Configuration overview">
        <thead role="rowgroup" className="max-sm:sr-only">
          <tr role="row" className="border-b border-graphite-800 text-left">
            <th role="columnheader" scope="col" className="liner-label px-3 py-2">Setting</th>
            <th role="columnheader" scope="col" className="liner-label px-3 py-2">Source</th>
            <th role="columnheader" scope="col" className="liner-label px-3 py-2">Layer</th>
            <th role="columnheader" scope="col" className="liner-label px-3 py-2">Value</th>
            <th role="columnheader" scope="col" className="liner-label px-3 py-2">Change</th>
          </tr>
        </thead>
        <tbody role="rowgroup" className="max-sm:block">
          {settings.map((row) => {
            const badge = sourceBadge(row.source);
            return (
              <tr
                role="row"
                key={row.name}
                data-testid={`config-row-${row.name}`}
                data-missing={row.missing ? 'true' : undefined}
                className={`border-b border-graphite-900 align-top max-sm:flex max-sm:flex-wrap max-sm:items-center max-sm:gap-x-3 max-sm:gap-y-1.5 max-sm:px-3 max-sm:py-3 ${row.missing ? 'bg-amber-950/10' : ''}`}
              >
                <th role="rowheader" scope="row" className={`${CELL} text-left font-normal max-sm:order-1 max-sm:basis-full`}>
                  <div className="break-all font-mono font-semibold text-zinc-100">{row.name}</div>
                  <div className="mt-1 flex flex-wrap gap-1.5 text-xs font-semibold empty:hidden">
                    {row.secret && (
                      <span className={`${BADGE} bg-red-950/50 text-red-200 border-red-800/50`}>Secret</span>
                    )}
                    {row.operator && (
                      <span className={`${BADGE} bg-amber-950/60 text-amber-300 border-amber-800/60`}>Operator only</span>
                    )}
                  </div>
                </th>
                <td role="cell" className={`${CELL} max-sm:order-4`}>
                  <span aria-hidden="true" className={MOBILE_LABEL}>Source</span>
                  <span className={`${BADGE} text-xs font-semibold ${badge.className}`}>{badge.label}</span>
                </td>
                <td role="cell" className={`${CELL} text-zinc-300 max-sm:order-5 max-sm:text-xs`}>
                  <span aria-hidden="true" className={MOBILE_LABEL}>Layer</span>
                  {layerLabel(row.layer)}
                </td>
                <td role="cell" className={`${CELL} max-sm:order-2 max-sm:basis-full`}>
                  <span aria-hidden="true" className={MOBILE_LABEL}>Value</span>
                  <ValueStatus row={row} />
                </td>
                <td role="cell" className={`${CELL} max-sm:order-3 max-sm:basis-full`}>
                  <span aria-hidden="true" className={MOBILE_LABEL}>Change</span>
                  {row.restart_required ? (
                    <span className={`${BADGE} text-xs font-semibold bg-purple-950/50 text-purple-300 border-purple-800/50`}>
                      {row.apply === 'deploy' ? 'Recreate container' : 'Restart required'}
                    </span>
                  ) : (
                    <span className="text-xs text-muted">Applies live</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
