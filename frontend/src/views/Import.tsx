import { useInterval } from '../lib/hooks';
import { failedBecause, sentences } from '../lib/errors';
import { Tab, TabGroup, TabList, TabPanel, TabPanels } from '@headlessui/react';
import LinearProgress from '@mui/material/LinearProgress';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, Navigate, useSearchParams } from 'react-router';
import { apiJson, getAcquisitionQueue, getLibraryMissingMbIds, getRecentImports, getReviewQueue } from '../api/client';
import type { AcquisitionQueueCache, AcquisitionQueueResponse, RecentImport } from '../api/types';
import { AcquisitionPanel, type SourceFilter } from '../features/acquisition/AcquisitionPanel';
import { HistoryPanel } from '../features/history/HistoryPanel';
import { ImportReviewPage } from '../features/importReview/ImportReviewPage';
import type { QueueFilter } from '../features/importReview/ImportReviewPage';
import { IntakePanel } from '../features/intake/IntakePanel';
import { PlaylistsPanel } from '../features/playlists/PlaylistsPanel';
import { SleeveArt, albumArtSources } from '../components/SleeveArt';
import { RecordRing } from '../components/RecordRing';
import type { Job, JobListResponse } from '../types/api';
import LibraryChanges from './LibraryChanges';

const TABS = [
  { id: 'intake', label: 'Import Source' },
  { id: 'acquire', label: 'Find Music' },
  { id: 'playlists', label: 'Playlists' },
  { id: 'review', label: 'Review Queue' },
  { id: 'history', label: 'Recently Imported' },
  { id: 'missing-ids', label: 'Missing IDs' },
  { id: 'changes', label: 'Library Changes' },
] as const;

const TAB_NAMES = TABS.map((tab) => tab.id);
type TabId = (typeof TABS)[number]['id'];
const REVIEW_FILTERS: QueueFilter[] = ['all', 'pending_ai', 'skipped'];
const SOURCE_FILTERS: SourceFilter[] = ['all', 'beets', 'lidarr', 'merged', 'unmonitored'];
export const MISSING_IDS_PATH = '/import?tab=missing-ids';

type SummaryState = {
  loading: boolean;
  error: string;
  acquireTotal: number;
  missingMusic: number;
  /** null when Lidarr's wanted count is unknown (Lidarr unavailable): never shown or read as 0. */
  lidarrWanted: number | null;
  /** Find Music's Lidarr rows are its last good list (the backend's rows_from_last_good). */
  acquireLidarrCached: boolean;
  merged: number;
  /** Find Music list state; null when the queue request failed or sent none. */
  acquireCache: AcquisitionQueueCache['state'] | null;
  acquireCacheBuilt: boolean;
  /** At least one summary request failed, so "Ready" cannot be claimed. */
  partial: boolean;
  reviewTotal: number;
  pendingAi: number;
  skipped: number;
  /** Missing IDs: albums plus singleton tracks, re-counted on its own slower cadence. */
  missingMb: number;
  missingMbAlbums: number;
  missingMbTracks: number;
  /** The last Missing IDs count failed: the figures above are the last known ones. */
  missingMbStale: boolean;
  runningJobs: number;
  /** Failed/killed import-like jobs anywhere in the job history (not current work). */
  failedJobs: number;
  /** The job types behind failedJobs, so the Jobs link filters to exactly what was counted. */
  failedJobTypes: string[];
  latestJob: string;
  /** The newest entries of the server's recent-imports record: albums that entered the library. */
  arrivals: RecentImport[];
};

const EMPTY_SUMMARY: SummaryState = {
  loading: true,
  error: '',
  acquireTotal: 0,
  missingMusic: 0,
  lidarrWanted: 0,
  acquireLidarrCached: false,
  merged: 0,
  acquireCache: null,
  acquireCacheBuilt: false,
  partial: false,
  reviewTotal: 0,
  pendingAi: 0,
  skipped: 0,
  missingMb: 0,
  missingMbAlbums: 0,
  missingMbTracks: 0,
  missingMbStale: false,
  runningJobs: 0,
  failedJobs: 0,
  failedJobTypes: [],
  latestJob: '',
  arrivals: [],
};

function compact(value: number) {
  return new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 }).format(value);
}

/** "1 album", "3 albums": every header count names its unit. */
function count(value: number, unit: string, plural = `${unit}s`) {
  return `${compact(value)} ${value === 1 ? unit : plural}`;
}

/** How often the Missing IDs total is re-counted; it reads the whole Beets library. */
export const MISSING_IDS_REFRESH_MS = 5 * 60_000;

function reviewFilterFromParam(value: string): QueueFilter {
  return REVIEW_FILTERS.includes(value as QueueFilter) ? (value as QueueFilter) : 'all';
}

function sourceFilterFromParam(value: string | null): SourceFilter {
  return SOURCE_FILTERS.includes(value as SourceFilter) ? (value as SourceFilter) : 'all';
}

function isImportJob(job: Job) {
  const type = String(job.metadata?.type ?? '').toLowerCase();
  const label = String(job.label ?? '').toLowerCase();
  if (type === 'acquisition-queue-build') return false; // builds the Find Music list; imports nothing
  return (
    type.includes('import') ||
    type.includes('acquisition') ||
    type.includes('download') ||
    label.includes('import') ||
    label.includes('acquire') ||
    label.includes('download')
  );
}

function summarizeJobs(jobs: Job[]) {
  const importJobs = jobs.filter(isImportJob);
  const failed = importJobs.filter((job) => job.status === 'failed' || job.status === 'killed');
  return {
    runningJobs: importJobs.filter((job) => job.status === 'running').length,
    failedJobs: failed.length,
    // A failed job with no type can't be filtered for, so then the link shows every failed job.
    failedJobTypes: failed.every((job) => job.metadata?.type) ? [...new Set(failed.map((job) => String(job.metadata?.type)))].sort() : [],
    latestJob: importJobs[0]?.label || '',
  };
}

/** The Find Music figures of the summary, as the queue reports them. An unknown Lidarr count
 * (null while Lidarr is unavailable) stays null, never 0; the cached-rows flag is the backend's. */
export function acquireSummaryFields(acquire: AcquisitionQueueResponse) {
  return {
    acquireTotal: acquire.total ?? 0,
    missingMusic: acquire.counts?.beets ?? 0,
    lidarrWanted: acquire.counts && acquire.counts.lidarr !== undefined ? acquire.counts.lidarr : 0,
    acquireLidarrCached: Boolean(acquire.lidarr?.state === 'unavailable' && acquire.lidarr.rows_from_last_good),
    merged: acquire.counts?.merged ?? 0,
    acquireCache: acquire.cache?.state ?? null,
    acquireCacheBuilt: Boolean(acquire.cache?.built_at),
  };
}

function tabBadge(tabId: string, summary: SummaryState) {
  if (summary.loading) return '';
  // With Lidarr's last good rows counted, the header says "some counts are last known" (a word
  // in the tab badge wraps the tab at phone widths).
  if (tabId === 'acquire') return summary.acquireTotal ? compact(summary.acquireTotal) : '';
  if (tabId === 'review') return summary.reviewTotal ? compact(summary.reviewTotal) : '';
  if (tabId === 'missing-ids') return summary.missingMb ? compact(summary.missingMb) : '';
  return '';
}

/** The summary's next-action label. "Ready" only when every count was read
 * and the Find Music list is built: an empty or building list is not "nothing
 * missing" (QA #390 F3). */
/** "40 albums, 533 singleton tracks need IDs", with "(last known)" when the last count failed. */
function missingIdsLabel(summary: SummaryState) {
  const parts = [
    summary.missingMbAlbums ? count(summary.missingMbAlbums, 'album') : '',
    summary.missingMbTracks ? count(summary.missingMbTracks, 'singleton track') : '',
  ].filter(Boolean);
  const what = parts.length ? parts.join(', ') : `${compact(summary.missingMb)} items`;
  return `${what} need IDs${summary.missingMbStale ? ' (last known)' : ''}`;
}

export function importNextAction(summary: SummaryState): string {
  if (summary.runningJobs) return 'Jobs running';
  if (summary.reviewTotal) return 'Review tags';
  if (summary.missingMb) return 'Review IDs';
  if (summary.acquireCache === 'building') return 'Find Music list building';
  if (summary.acquireCache === 'empty') return 'Find Music list not built';
  if (summary.acquireCache === 'failed' && !summary.acquireCacheBuilt) return 'Find Music list failed';
  if (summary.missingMusic || summary.lidarrWanted) return 'Find music';
  if (summary.partial || summary.lidarrWanted === null) return 'Status incomplete';
  return 'Ready';
}

export default function Import() {
  const [searchParams, setSearchParams] = useSearchParams();
  const tabParam = searchParams.get('tab') ?? '';
  const filterParam = reviewFilterFromParam(searchParams.get('filter') ?? 'all');
  const queryParam = searchParams.get('q') ?? '';
  const sourceParam = sourceFilterFromParam(searchParams.get('source'));
  const fallbackTab: TabId = searchParams.has('source') ? 'acquire' : 'intake';
  const requestedTab = TAB_NAMES.includes(tabParam as TabId) ? (tabParam as TabId) : fallbackTab;
  const defaultIndex = Math.max(0, TAB_NAMES.indexOf(requestedTab));
  const [selectedIndex, setSelectedIndex] = useState(defaultIndex);
  const [summary, setSummary] = useState<SummaryState>(EMPTY_SUMMARY);
  // Each load is numbered; a response older than the newest one in flight is dropped.
  const summarySeq = useRef(0);
  const missingSeq = useRef(0);
  const movedMissingIdsLink = searchParams.get('filter') === 'library_no_mb';
  // The open playlist and its view, kept while another tab is shown so coming back reopens it.
  const playlistParams = useRef<{ playlist: string; view: string }>({ playlist: '', view: '' });

  useEffect(() => {
    setSelectedIndex(defaultIndex);
  }, [defaultIndex]);

  const loadSummary = useCallback(async (silent = false) => {
    const seq = ++summarySeq.current;
    if (!silent) {
      setSummary((current) => ({ ...current, loading: true, error: '' }));
    }
    const [acquireResult, reviewResult, jobsResult, recentResult] = await Promise.allSettled([
      getAcquisitionQueue({ limit: 0 }),
      getReviewQueue({ limit: 0 }),
      apiJson<JobListResponse>('/api/jobs'),
      getRecentImports(),
    ]);
    if (seq !== summarySeq.current) return;

    const acquire = acquireResult.status === 'fulfilled' ? acquireResult.value : null;
    const review = reviewResult.status === 'fulfilled' ? reviewResult.value : null;
    const jobs = jobsResult.status === 'fulfilled' ? jobsResult.value?.jobs ?? null : null;
    const recent = recentResult.status === 'fulfilled' ? recentResult.value?.imports ?? null : null;
    const failures = [acquireResult, reviewResult, jobsResult, recentResult]
      .filter((result): result is PromiseRejectedResult => result.status === 'rejected')
      .map((result) => result.reason);

    // A source that failed keeps its last known figures (flagged by `partial`),
    // never a silent 0 that reads as "nothing to do".
    setSummary((current) => ({
      ...current,
      loading: false,
      error: failures.length ? sentences(failedBecause('Some import counts could not be loaded', failures[0]), 'The figures shown for them are the last known ones; they refresh on their own.') : '',
      partial: failures.length > 0,
      ...(acquire ? acquireSummaryFields(acquire) : {}),
      ...(review ? {
        reviewTotal: review.total ?? 0,
        pendingAi: review.counts?.pending_ai ?? 0,
        skipped: review.counts?.skipped ?? 0,
      } : {}),
      ...(jobs ? summarizeJobs(jobs) : {}),
      ...(recent ? { arrivals: recent.slice(0, 6) } : {}),
    }));
  }, []);

  // The Missing IDs total reads the whole Beets library, so it is counted on its own
  // slower cadence instead of blocking the 45-second summary, and is never kept silently.
  const loadMissingIds = useCallback(async () => {
    const seq = ++missingSeq.current;
    try {
      const missing = await getLibraryMissingMbIds({ limit: 0 });
      if (seq !== missingSeq.current) return;
      const total = missing.total ?? 0;
      setSummary((current) => ({
        ...current,
        missingMb: total,
        missingMbAlbums: missing.counts?.album ?? 0,
        missingMbTracks: missing.counts?.item ?? 0,
        missingMbStale: false,
      }));
    } catch {
      if (seq !== missingSeq.current) return;
      setSummary((current) => ({ ...current, missingMbStale: true }));
    }
  }, []);

  useEffect(() => {
    void loadSummary();
    void loadMissingIds();
  }, [loadMissingIds, loadSummary]);

  useInterval(() => {
    if (!document.hidden) void loadSummary(true);
  }, 45000);

  useInterval(() => {
    if (!document.hidden) void loadMissingIds();
  }, MISSING_IDS_REFRESH_MS);

  const nextAction = useMemo(() => importNextAction(summary), [summary]);

  function handleTabChange(index: number) {
    // Leaving Missing IDs: fixes made there change its total, so count again now.
    if (TABS[selectedIndex]?.id === 'missing-ids' && TABS[index]?.id !== 'missing-ids') void loadMissingIds();
    setSelectedIndex(index);
    const nextTab = TABS[index]?.id || 'intake';
    navigateTo(nextTab);
  }

  function navigateTo(tabId: TabId) {
    setSelectedIndex(Math.max(0, TAB_NAMES.indexOf(tabId)));
    const nextParams = new URLSearchParams(searchParams);
    nextParams.delete('q');
    // A playlist deep link belongs to Playlists only; it comes back with the tab.
    if (TABS[selectedIndex]?.id === 'playlists') {
      playlistParams.current = { playlist: searchParams.get('playlist') ?? '', view: searchParams.get('view') ?? '' };
    }
    if (tabId !== 'playlists') {
      nextParams.delete('playlist');
      nextParams.delete('view');
    } else {
      if (playlistParams.current.playlist && !nextParams.has('playlist')) nextParams.set('playlist', playlistParams.current.playlist);
      if (playlistParams.current.view && !nextParams.has('view')) nextParams.set('view', playlistParams.current.view);
    }
    // A transaction deep link belongs to Library Changes only.
    if (tabId !== 'changes') nextParams.delete('tx');
    if (tabId === 'intake') {
      nextParams.delete('tab');
      nextParams.delete('filter');
      nextParams.delete('source');
    } else if (tabId === 'acquire') {
      nextParams.set('tab', tabId);
      nextParams.delete('filter');
    } else if (tabId === 'review') {
      nextParams.set('tab', tabId);
      nextParams.delete('source');
    } else if (tabId === 'history' || tabId === 'missing-ids' || tabId === 'changes' || tabId === 'playlists') {
      nextParams.set('tab', tabId);
      nextParams.delete('filter');
      nextParams.delete('source');
    } else {
      nextParams.set('tab', tabId);
    }
    // A tab change is a navigation (Back returns to the previous tab); filter changes below replace.
    setSearchParams(nextParams);
  }

  const selectPlaylist = useCallback((name: string, view = '') => {
    setSearchParams((current) => {
      const nextParams = new URLSearchParams(current);
      nextParams.set('tab', 'playlists');
      if (name) nextParams.set('playlist', name);
      else nextParams.delete('playlist');
      if (view) nextParams.set('view', view);
      else nextParams.delete('view');
      return nextParams;
    });
  }, [setSearchParams]);

  function syncAcquireSource(nextSource: SourceFilter) {
    const nextParams = new URLSearchParams(searchParams);
    nextParams.set('tab', 'acquire');
    if (nextSource === 'all') nextParams.delete('source');
    else nextParams.set('source', nextSource);
    nextParams.delete('filter');
    setSearchParams(nextParams, { replace: true });
  }

  function syncReviewFilter(nextFilter: QueueFilter) {
    const nextParams = new URLSearchParams(searchParams);
    nextParams.set('tab', 'review');
    if (nextFilter === 'all') nextParams.delete('filter');
    else nextParams.set('filter', nextFilter);
    nextParams.delete('source');
    setSearchParams(nextParams, { replace: true });
  }

  // Old links to the Review Queue's "Needs MusicBrainz ID" filter: those rows
  // live on the Missing IDs tab.
  if (movedMissingIdsLink) return <Navigate to={MISSING_IDS_PATH} replace />;

  return (
    <section className="ops-page workbench-bolder space-y-8 pb-10">
      <header className="ops-masthead">
        <div className="min-w-0">
          <h1 className="ops-title">Workbench</h1>
          <p className="mt-2 max-w-prose text-sm text-zinc-300">Import music, review matches, fix missing IDs and approve or roll back library changes.</p>
        </div>
        <p className="ops-catalog" aria-label="Workbench status">
          <span className={summary.runningJobs ? 'text-info' : summary.partial ? 'text-warning' : undefined}>
            {summary.loading ? 'Loading…' : nextAction}
          </span>
          {summary.reviewTotal ? (
            <span className="text-amber-200" title="Import decisions waiting in the Review Queue">{count(summary.reviewTotal, 'import')} to review</span>
          ) : null}
          {summary.acquireTotal ? (
            <span title={`The Find Music list: ${summary.missingMusic.toLocaleString()} library albums with tracks to find and ${summary.lidarrWanted === null ? 'an unknown number of albums' : summary.lidarrWanted.toLocaleString()} wanted in Lidarr, ${summary.merged.toLocaleString()} in both`}>
              {count(summary.acquireTotal, 'album')} to find
            </span>
          ) : null}
          {summary.missingMb ? (
            <span>
              <button
                type="button"
                className="min-h-10 text-rose-200 underline underline-offset-4 hover:text-rose-100"
                title="Library albums and singleton tracks missing MusicBrainz IDs"
                onClick={() => navigateTo('missing-ids')}
              >
                {missingIdsLabel(summary)}
              </button>
            </span>
          ) : null}
          {summary.failedJobs ? (
            <span>
              <Link
                className="min-h-10 text-rose-200 underline underline-offset-4 hover:text-rose-100"
                title="Failed import and download jobs anywhere in the job history; open Jobs to see them"
                to={`/jobs?status=failed${summary.failedJobTypes.length ? `&type=${summary.failedJobTypes.map(encodeURIComponent).join(',')}` : ''}`}
              >
                {count(summary.failedJobs, 'failed import job')} in history
              </Link>
            </span>
          ) : null}
          {(summary.partial || summary.acquireLidarrCached) && !summary.loading ? <span className="text-warning">some counts are last known</span> : null}
        </p>
      </header>

      {summary.loading ? <LinearProgress sx={{ borderRadius: 1 }} /> : null}
      {summary.error ? <p className="text-sm text-rose-200">{summary.error}</p> : null}

      <TabGroup selectedIndex={selectedIndex} onChange={handleTabChange}>
        {/* The new-arrivals bin: the latest imports lean at the back as sleeves, the seven sections stand in front as divider cards. */}
        <div className="ops-bin">
          <div className="ops-bin-head">
            <h2 className="ops-section-title">New arrivals</h2>
            {summary.arrivals.length ? (
              <ul className="ops-arrivals" aria-label="Latest imports" tabIndex={0}>
                {summary.arrivals.map((entry, index) => {
                  const name = [entry.artist, entry.album].filter(Boolean).join(' – ') || entry.aldir || 'Imported album';
                  return (
                    <li key={`${index}-${entry.imported_at ?? ''}-${name}`} title={name}>
                      <SleeveArt size={104} sources={albumArtSources({ albumId: entry.album_id || entry.art_album_id, releaseGroupId: entry.mb_releasegroupid, diskArtPath: entry.art_disk_path })} />
                      {/* The album is what arrived, so it leads; the artist is a second, quieter line. */}
                      <span className="ops-arrival-label">
                        <span className="ops-arrival-album">{entry.album || entry.aldir || 'Imported album'}</span>
                        {entry.artist ? <><span className="sr-only"> by </span><span className="ops-arrival-artist">{entry.artist}</span></> : null}
                      </span>
                    </li>
                  );
                })}
              </ul>
            ) : summary.loading ? (
              <p className="flex items-center gap-2 text-sm text-zinc-300"><RecordRing spinning className="size-4" />Checking the bin…</p>
            ) : (
              <p className="text-sm text-zinc-300">Nothing has arrived yet. Start from Import Source or Find Music.</p>
            )}
          </div>
          <TabList className="ops-dividers">
            {TABS.map(({ id, label }) => {
              const badge = tabBadge(id, summary);
              return (
                <Tab key={id} className="ops-divider">
                  <span>{label}</span>
                  {badge ? <span className="ops-divider-count">{badge}</span> : null}
                </Tab>
              );
            })}
          </TabList>
        </div>

        <TabPanels className="mt-8">
          <TabPanel>
            <IntakePanel onJobStarted={() => loadSummary(true)} />
          </TabPanel>

          <TabPanel>
            <AcquisitionPanel initialSourceFilter={sourceParam} onSourceFilterChange={syncAcquireSource} />
          </TabPanel>

          {/* Stays mounted: a half-filled Add or import form survives a tab switch. */}
          <TabPanel unmount={false}>
            <PlaylistsPanel
              selected={searchParams.get('playlist') ?? ''}
              view={searchParams.get('view') ?? ''}
              onSelect={selectPlaylist}
              onJobStarted={() => void loadSummary(true)}
            />
          </TabPanel>

          <TabPanel unmount={false}>
            <ImportReviewPage active={TABS[selectedIndex]?.id === 'review'} initialFilter={filterParam} initialQuery={queryParam} onFilterChange={syncReviewFilter} />
          </TabPanel>

          <TabPanel>
            <HistoryPanel />
          </TabPanel>

          <TabPanel>
            <section aria-labelledby="missing-ids-title" className="space-y-4">
              <div>
                <h2 id="missing-ids-title" className="font-display text-xl font-semibold text-zinc-100">Missing MusicBrainz IDs</h2>
                <p className="mt-1 max-w-3xl text-sm text-zinc-400">
                  These albums and tracks are already in your Beets library but have no MusicBrainz release or recording ID,
                  so duplicate checks, Find Music, and artwork lookups cannot identify them. Pick a match for each one;
                  nothing changes until you apply it.
                </p>
              </div>
              <ImportReviewPage active mode="missing_ids" />
            </section>
          </TabPanel>

          <TabPanel>
            <LibraryChanges />
          </TabPanel>
        </TabPanels>
      </TabGroup>
    </section>
  );
}
