import { formatEpochDateTime, formatShortTime, normaliseEpochSeconds } from '../../lib/dates';
import { errorMessage, sentences } from '../../lib/errors';
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import LinearProgress from '@mui/material/LinearProgress';
import { useCallback, useEffect, useState } from 'react';
import { clearRecentImports, getAiMatchHistory, getRecentImports } from '../../api/client';
import type { RecentImport } from '../../api/types';
import { useAiConfigured } from '../../lib/hooks';
import { SleeveArt, albumArtSources } from '../../components/SleeveArt';

const CONF_COLOR = {
  high:   'success',
  medium: 'warning',
  low:    'error',
} as const;

function entryTimestamp(entry: RecentImport) {
  return entry.matched_at ?? entry.imported_at;
}

/** Rows shown per section before "Show more": a full 100-entry record is a 10,000px page. */
export const HISTORY_PAGE_SIZE = 25;

/** Calendar-day heading for a group of imports: "Today", "Yesterday", or the local date. */
function dayLabel(seconds: number | null, now = new Date()): string {
  if (seconds === null) return 'Date unknown';
  const day = new Date(seconds * 1000);
  const startOf = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const diffDays = Math.round((startOf(now) - startOf(day)) / 86_400_000);
  if (diffDays === 0) return 'Today';
  if (diffDays === 1) return 'Yesterday';
  return day.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'long', year: 'numeric' });
}

/** Consecutive entries grouped by calendar day, newest-first order preserved. */
function groupByDay(entries: RecentImport[]) {
  const groups: { label: string; entries: RecentImport[] }[] = [];
  for (const entry of entries) {
    const label = dayLabel(normaliseEpochSeconds(entryTimestamp(entry)));
    const last = groups[groups.length - 1];
    if (last && last.label === label) last.entries.push(entry);
    else groups.push({ label, entries: [entry] });
  }
  return groups;
}

function HistoryRow({ entry }: { entry: RecentImport }) {
  const conf = (entry.confidence ?? '').toLowerCase() as keyof typeof CONF_COLOR;
  const mbUrl = entry.mb_url || (entry.mb_albumid ? `https://musicbrainz.org/release/${entry.mb_albumid}` : '');
  const seconds = normaliseEpochSeconds(entryTimestamp(entry));
  const path = entry.original_folder || entry.original_path || entry.aldir;

  return (
    <li className="grid grid-cols-[auto_minmax(0,1fr)] items-start gap-x-4 gap-y-1 py-3 text-sm sm:grid-cols-[auto_minmax(0,1fr)_auto]">
      <SleeveArt size={48} sources={albumArtSources({ albumId: entry.album_id || entry.art_album_id, releaseGroupId: entry.mb_releasegroupid, diskArtPath: entry.art_disk_path })} />
      <div className="min-w-0 space-y-0.5">
        <div className="font-display text-base font-semibold leading-snug text-zinc-50">{entry.album || 'Unknown album'}</div>
        <div className="text-zinc-300">
          {entry.artist || 'Unknown artist'}
          {entry.year ? <span className="text-muted"> · {entry.year}</span> : null}
        </div>
        {entry.reason && (
          <div className="text-sm text-muted">{entry.reason}</div>
        )}
        {path ? (
          <div className="truncate font-mono text-xs text-muted" title={path}>
            {path}
          </div>
        ) : null}
      </div>

      <div className="col-start-2 flex flex-wrap items-center gap-x-4 gap-y-1 sm:col-start-auto sm:flex-col sm:items-end sm:gap-1">
        {conf in CONF_COLOR && (
          <Chip
            color={CONF_COLOR[conf]}
            label={conf}
            size="small"
            variant="outlined"
          />
        )}
        {seconds !== null ? (
          <time className="text-sm tabular-nums text-muted" dateTime={new Date(seconds * 1000).toISOString()} title={formatEpochDateTime(seconds)}>
            {formatShortTime(seconds)}
          </time>
        ) : null}
        {mbUrl && (
          <a
            className="inline-flex min-h-10 items-center text-sm text-brass-300 underline underline-offset-4 hover:text-brass-200"
            href={mbUrl}
            rel="noreferrer"
            target="_blank"
          >
            MusicBrainz<span className="sr-only"> (opens in a new tab)</span>
          </a>
        )}
      </div>
    </li>
  );
}

function HistoryList({ entries }: { entries: RecentImport[] }) {
  const [shown, setShown] = useState(HISTORY_PAGE_SIZE);
  if (entries.length === 0) return <div className="py-4 text-sm text-muted">No entries yet.</div>;
  const remaining = entries.length - shown;
  return (
    <div className="space-y-6">
      {groupByDay(entries.slice(0, shown)).map((group, g) => (
        <section key={`${g}-${group.label}`} aria-label={group.label}>
          <h3 className="liner-label m-0 border-b border-graphite-700 pb-2">
            {group.label}
          </h3>
          <ul className="ops-track-list">
            {group.entries.map((entry, i) => (
              <HistoryRow
                key={`${i}-${entryTimestamp(entry) ?? ''}-${entry.original_path ?? entry.aldir ?? ''}`}
                entry={entry}
              />
            ))}
          </ul>
        </section>
      ))}
      {remaining > 0 ? (
        <Button size="small" variant="outlined" onClick={() => setShown((value) => value + HISTORY_PAGE_SIZE)}>
          Show {Math.min(HISTORY_PAGE_SIZE, remaining)} more ({remaining} not shown)
        </Button>
      ) : null}
    </div>
  );
}

export function HistoryPanel() {
  // AI history is fetched and shown only once setup status confirms an AI provider;
  // while unknown or off, the section does not exist.
  const aiOn = useAiConfigured() === true;
  const [recent, setRecent] = useState<RecentImport[]>([]);
  const [aiHistory, setAiHistory] = useState<RecentImport[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  // The lists failed to load: they are unknown, not empty (#618).
  const [listFailed, setListFailed] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [r, h] = await Promise.all([
        getRecentImports(),
        aiOn ? getAiMatchHistory(50) : Promise.resolve({ history: [] }),
      ]);
      setRecent(r.imports ?? []);
      setAiHistory(h.history ?? []);
      setListFailed(false);
    } catch (err) {
      setListFailed(true);
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, [aiOn]);

  useEffect(() => { void load(); }, [load]);

  const handleClearRecent = async () => {
    if (!window.confirm('Clear the recently imported list? This only clears the history shown here; imported albums and files stay in the library.')) return;
    try {
      await clearRecentImports();
    } catch (err) {
      setError(sentences(`Could not clear the recently imported list: ${errorMessage(err)}`, 'Click Refresh to see the current list, then try again.'));
      return;
    }
    void load();
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-x-4 gap-y-2">
        <div>
          <h2 className="ops-section-title">Recently imported</h2>
          {!loading && !listFailed ? (
            <p className="mt-1 text-sm text-muted">
              {recent.length === 1 ? '1 album' : `${recent.length} albums`} that entered the library, newest first.
            </p>
          ) : null}
        </div>
        <div className="flex items-center gap-2">
          <Button size="small" variant="outlined" onClick={load} disabled={loading}>
            Refresh
          </Button>
          {!loading && !listFailed && recent.length > 0 ? (
            <Button color="error" size="small" variant="text" onClick={handleClearRecent}>
              Clear
            </Button>
          ) : null}
        </div>
      </div>

      {loading && <LinearProgress sx={{ borderRadius: 1 }} />}
      {error && <Alert severity="error">{error}</Alert>}

      {!loading && !listFailed && (
        <div className="space-y-10">
          <HistoryList entries={recent} />
          {aiOn ? (
            <section aria-labelledby="ai-history-title" className="space-y-3">
              <h3 id="ai-history-title" className="font-display text-lg font-semibold text-zinc-100">
                AI-matched imports <span className="text-sm font-normal text-muted">({aiHistory.length})</span>
              </h3>
              <HistoryList entries={aiHistory} />
            </section>
          ) : null}
        </div>
      )}
    </div>
  );
}
