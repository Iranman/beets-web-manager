import { formatAge, formatShortDateTime, normaliseEpochSeconds } from '../../lib/dates';
import { failedBecause, knownErrorText, sentences } from '../../lib/errors';
import { CleanEmptyState } from '../../components/CleanPanel';
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import LinearProgress from '@mui/material/LinearProgress';
import TextField from '@mui/material/TextField';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router';
import {
  getAcquisitionDownloadAllActive,
  getAcquisitionQueue,
  getYtdlpStatus,
  killJob,
  refreshAcquisitionQueue,
  retryAcquisitionDownloadBatch,
  retryLidarrWanted,
  runLidarrAlbumSearch,
  startAcquisitionDownloadAll,
  startAlbumDownload,
} from '../../api/client';
import type {
  AcquisitionDownloadAllActiveResponse,
  AcquisitionQueueCache,
  AcquisitionQueueItem,
  AcquisitionQueueResponse,
  AcquisitionQueueSort,
  AcquisitionQueueSourceFilter,
  DownloadMethod,
  DownloadAlbumPayload,
  JobResponse,
  LidarrCommandResponse,
  YtdlpStatusResponse,
} from '../../api/types';
import {
  anyDirectDownloadMethodEnabled,
  DIRECT_DOWNLOAD_METHODS,
  directDownloadMethodEnabled,
  directDownloadMethodTitle,
  downloadMethodLabel,
} from '../../lib/downloadMethods';
import { useJobPoll } from '../../lib/hooks';
import { downloadOutcome } from '../../lib/acquisitionReasons';
import { IN_REVIEW_LABEL, formatJobStatus, interruptedJobText } from '../../lib/jobFeed';
import { DownloadBatchCard, REVIEW_QUEUE_PATH, RetrySkips, jobLink, knownReason, knownSentence, reasonSentence, retryCounts, type RetrySkip } from './DownloadBatchCard';

export type SourceFilter = AcquisitionQueueSourceFilter;
type QueueAction = DownloadMethod | 'lidarr';
type BatchMethod = DownloadMethod;

export const PAGE_SIZE = 100;
/** How often a running (or unreadable) Download All batch is re-read. */
export const BATCH_POLL_MS = 3000;
/** A finished or idle batch is still re-read now and then: another client may start one. */
export const BATCH_IDLE_POLL_MS = 30_000;

function missingFirstOrder(a: AcquisitionQueueItem, b: AcquisitionQueueItem) {
  const aMissing = a.sources.includes('beets') ? 0 : 1;
  const bMissing = b.sources.includes('beets') ? 0 : 1;
  if (aMissing !== bMissing) return aMissing - bMissing;
  return (a.sort_key || '').localeCompare(b.sort_key || '');
}
export const REFRESH_POLL_MS = 3000;
const SEARCH_DEBOUNCE_MS = 300;

const SOURCE_OPTIONS: Array<{ value: SourceFilter; label: string }> = [
  { value: 'all', label: 'All' },
  { value: 'beets', label: 'Missing' },
  { value: 'lidarr', label: 'Wanted' },
  { value: 'merged', label: 'In both' },
  { value: 'unmonitored', label: 'Unmonitored' },
];

const SORT_OPTIONS: Array<{ value: AcquisitionQueueSort; label: string }> = [
  { value: 'sort_key', label: 'Artist A-Z' },
  { value: 'year_desc', label: 'Newest first' },
];


/** Start/retry refused because another batch holds the server's slot (#889): `batch_running`,
 * or a 409 without a code (the start route's). Other 409s (e.g. queue_not_ready) are their own case. */
function batchSlotHeld(err: unknown) {
  const code = errorCode(err);
  return code === 'batch_running' || (!code && (err as { httpStatus?: number } | null)?.httpStatus === 409);
}

function errorCode(err: unknown) {
  return (err as { body?: { code?: string; error_code?: string } } | null)?.body?.code
    || (err as { body?: { error_code?: string } } | null)?.body?.error_code
    || '';
}

/** What the list status line says; `severity` picks the Alert colour. */
function cacheStatus(cache: AcquisitionQueueCache | undefined) {
  if (!cache) return null;
  const age = formatAge(cache.age_seconds);
  const updating = cache.refreshing ? ' Updating in the background…' : '';
  if (cache.state === 'building' || (!cache.built_at && cache.refreshing)) {
    return { severity: 'info' as const, text: 'Building the Find Music list in the background. For a large library this can take a few minutes; the list appears here when it is ready.' };
  }
  if (cache.state === 'empty' || (!cache.built_at && cache.state !== 'failed')) {
    return { severity: 'info' as const, text: 'The Find Music list has not been built yet. Click Refresh list to build it.' };
  }
  if (cache.state === 'failed') {
    const errorAge = cache.last_error_at ? formatAge(Date.now() / 1000 - cache.last_error_at) : '';
    if (!cache.built_at) {
      return { severity: 'error' as const, text: sentences(`The Find Music list could not be built${errorAge ? ` (${errorAge})` : ''}`, `No earlier list exists, so nothing is shown. Check the Beets and Lidarr status on the System page, then click Refresh list.${updating}`) };
    }
    return { severity: 'warning' as const, text: sentences(`The last list update failed${errorAge ? ` (${errorAge})` : ''}`, `The list below is the previous one, built ${age}, and may be out of date. Click Refresh list to try again.${updating}`) };
  }
  if (cache.state === 'stale') {
    return { severity: 'warning' as const, text: `This list was built ${age} and may be out of date.${updating || ' Click Refresh list to update it.'}` };
  }
  return { severity: null, text: `List updated ${age}.${updating}` };
}

function formatBatchTimestamp(ts?: number | string | null) {
  const seconds = normaliseEpochSeconds(ts);
  if (seconds === null) return '';
  const date = new Date(seconds * 1000);
  if (Number.isNaN(date.getTime())) return '';
  return formatShortDateTime(date.getTime());
}

function jobStatusColor(status?: string) {
  return status === 'success'
    ? 'success'
    : status === 'failed' || status === 'killed'
      ? 'error'
      : 'info';
}

function humanJobStatus(status?: string) {
  if (status === 'success') return 'Completed';
  if (status === 'failed' || status === 'killed') return 'Failed';
  if (status === 'cancelled') return 'Cancelled';
  if (status === 'running') return 'Running';
  return status || 'Working';
}

/** Why the batch retry endpoint refused, and what to do instead. */
function retryErrorText(err: unknown, batchId: string) {
  switch (errorCode(err)) {
    case 'nothing_to_retry':
      return 'Nothing was retried: no album in this batch can be retried now. Albums already in the library or downloading now are skipped.';
    case 'batch_running':
      return 'Nothing was retried: another Download All batch is running. Cancel it or wait for it to finish, then retry.';
    case 'batch_has_no_state':
      return 'Nothing was retried: this batch was recorded before per-album state existed. Start a new download from the list instead.';
    case 'batch_not_found':
      return `Nothing was retried: batch ${batchId} is no longer known to the server. Start a new download from the list instead.`;
    default:
      return sentences(failedBecause('The retry could not be started', err), 'Nothing was downloaded. Try again, or check the Jobs page.');
  }
}

function lidarrStatusText(lidarr: NonNullable<AcquisitionQueueResponse['lidarr']>) {
  if (lidarr.state === 'not_configured') {
    return 'Lidarr is not configured, so wanted albums are not listed. Set LIDARR_URL and LIDARR_API_KEY in the container environment and recreate the container to add them.';
  }
  if (lidarr.state === 'stale') {
    return sentences(
      `The Lidarr wanted list is from ${formatAge(lidarr.age_seconds)}${lidarr.error ? '; the latest fetch failed' : ''}`,
      'Wanted albums shown may be out of date. Retry Lidarr fetches the list again without rescanning the library.',
    );
  }
  if (lidarr.partial) {
    const { rows, total } = lidarr.partial;
    const read = total ? `${rows.toLocaleString()} of ${total.toLocaleString()}` : rows.toLocaleString();
    return sentences(
      `Lidarr's wanted list is only partly read: ${read} wanted albums so far`,
      `The list shows those${lidarr.last_good ? ', plus albums kept from the last good list' : ''}; reading resumes in the background where it stopped. Lidarr totals stay unknown until it finishes.`,
    );
  }
  if (lidarr.rows_from_last_good) {
    const source = lidarr.last_good ? `its last good list, ${formatAge(lidarr.last_good.age_seconds)},` : 'an earlier, incomplete read';
    return sentences(
      `Lidarr is unavailable. The Lidarr albums shown come from ${source} and may be out of date`,
      'Retry Lidarr fetches the wanted list again without rescanning the library.',
    );
  }
  const lastGood = lidarr.last_good ? ` The last good fetch, ${formatAge(lidarr.last_good.age_seconds)}, listed ${lidarr.last_good.wanted_count}.` : '';
  return sentences(
    'Lidarr could not be reached',
    `Wanted albums are unknown, not zero; albums missing from the library are still listed.${lastGood} Retry Lidarr fetches the wanted list again without rescanning the library.`,
  );
}

/** Shown instead of the Lidarr error while a build (which reads Lidarr again) is running. */
function lidarrRetryingText(lidarr: NonNullable<AcquisitionQueueResponse['lidarr']>, hasList: boolean) {
  if (!hasList) return 'Reading the Lidarr wanted list… Wanted albums appear when it is ready.';
  if (lidarr.partial) {
    const { rows, total } = lidarr.partial;
    const read = total ? `${rows.toLocaleString()} of ${total.toLocaleString()}` : rows.toLocaleString();
    const kept = lidarr.last_good ? ', plus albums kept from the last good list' : '';
    return `Retrying Lidarr… ${read} wanted albums read so far. The list shows those${kept}.`;
  }
  const lastGood = lidarr.last_good ? ` (last good list from ${formatAge(lidarr.last_good.age_seconds)})` : '';
  return `Retrying Lidarr…${lastGood} ${lidarr.rows_from_last_good
    ? `The Lidarr albums shown come from ${lidarr.last_good ? 'that list' : 'an earlier, incomplete read'} until the retry finishes.`
    : 'Wanted albums are unknown, not zero, until the retry finishes.'}`;
}

/** A batch with no per-album record (from before schema 1): its status and job, no counts. */
function LegacyBatchNote({ jobId, status, finishedAt }: { jobId: string; status?: string; finishedAt?: number | string | null }) {
  const time = formatBatchTimestamp(finishedAt);
  return (
    <div className="flex flex-wrap items-center gap-2 rounded border border-graphite-800 bg-graphite-950/45 px-3 py-2 text-sm">
      <span className="font-medium text-zinc-300">{status === 'running' ? 'Batch running' : 'Last batch'}</span>
      {status ? <Chip color={jobStatusColor(status)} label={humanJobStatus(status)} size="small" variant="outlined" /> : null}
      {time && status !== 'running' ? <span className="text-xs text-muted">{`Finished ${time}`}</span> : null}
      <span className="text-xs text-muted">This batch has no per-album record; its log is in Jobs.</span>
      <Link className="ml-auto text-xs text-brass-300 underline underline-offset-4 hover:text-brass-200" to={jobLink(jobId)}>Open in Jobs</Link>
    </div>
  );
}

/** Why a single download failed: the backend's error_summary when it is a known sentence (every failure
 * carries error_code + error_summary, #889), else the code's sentence, else the generic one. The log and
 * any other text stay behind View job (#890 QA F9). */
function rowFailureText(job: Pick<JobResponse, 'state'>) {
  const state = job.state ?? {};
  const summary = typeof state.error_summary === 'string' ? knownSentence(state.error_summary) : '';
  return summary || reasonSentence(typeof state.error_code === 'string' ? state.error_code : '');
}

/** Why a request was refused: the sentence for its reason_code / code, or a known `reason`; '' otherwise. */
function refusalText(err: unknown) {
  const body = (err as { body?: { reason_code?: string; code?: string; reason?: string } } | null)?.body;
  return knownReason(body?.reason_code || body?.code) || knownSentence(body?.reason ?? '');
}

/** A Search Lidarr answer in plain words (#889 round 11): albums searched, and why any were not. */
export function lidarrSearchText(result: LidarrCommandResponse) {
  const searched = result.searched?.length ?? (result.command_id ? 1 : 0);
  const reasons = [...new Set((result.skipped ?? []).map((skip) => knownReason(skip.reason_code) || knownSentence(skip.reason ?? '')
    || 'Lidarr was not asked to search for one album.'))];
  if (!searched) return `Lidarr was not asked to search. ${reasons.join(' ') || 'No album was sent to Lidarr.'}`;
  const queued = result.command_id ? `Lidarr search queued: command ${result.command_id}.` : 'Lidarr search queued.';
  return reasons.length ? `${queued} Not searched: ${reasons.join(' ')}` : queued;
}

function slskdActionLabel(ytdlpEnabled: boolean) {
  return ytdlpEnabled ? 'SLSKD + sources' : 'SLSKD';
}

function AcquisitionRow({
  item,
  lidarrCached = false,
  lidarrSource,
  onChanged,
  ytdlpEnabled,
  ytdlpMessage,
  ytdlpStatus,
}: {
  item: AcquisitionQueueItem;
  /** This list's Lidarr rows are cached, not freshly fetched (lidarr.rows_from_last_good). */
  lidarrCached?: boolean;
  /** Where cached rows came from, in words. */
  lidarrSource: string;
  onChanged: () => void;
  ytdlpEnabled: boolean;
  ytdlpMessage: string;
  ytdlpStatus: YtdlpStatusResponse | null;
}) {
  const [jobId, setJobId] = useState<string | null>(null);
  const [action, setAction] = useState<QueueAction | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  // The job whose end already refreshed the list; an id, so a second job on this row refreshes again (#890 QA F2).
  const handledJobRef = useRef<string | null>(null);
  const { job, error: jobError } = useJobPoll(jobId);

  // Only a successful read saying "running" is running. A failed read (first or later, 404
  // included) is unknown and frees the row; before the first read the row is starting.
  const running = Boolean(jobId && !jobError && job?.status === 'running');
  const starting = Boolean(jobId && !job && !jobError);
  const busy = running || starting;
  // A download whose match needs a decision ends successfully, waiting in Review (#889 round 12).
  const success = job?.status === 'success' ? job : null;
  // A job can end "success" without a download (ok:false) or without an import; never "Job complete" then (#890 QA F6).
  const outcome = success ? downloadOutcome(success.result) : '';
  const resultCode = typeof success?.result?.reason_code === 'string' ? success.result.reason_code : '';
  const inReview = outcome === 'review';
  const alreadyComplete = outcome === 'already_complete';
  const notDownloaded = outcome === 'failed';
  const notImported = outcome === 'staged' || outcome === 'not_imported';
  const jobLabel = jobError
    ? 'Job status unknown'
    : !job
      ? 'Starting job'
      : success
        ? inReview ? 'Download finished'
          : alreadyComplete ? 'Already in your library — nothing downloaded'
            : notDownloaded ? 'Download failed'
              : notImported ? 'Downloaded, not imported' : 'Job complete'
        : `Job ${formatJobStatus(job.status).toLowerCase()}`;
  const chipLabel = inReview ? IN_REVIEW_LABEL : notDownloaded ? 'Failed' : notImported ? 'Not imported' : formatJobStatus(job?.status ?? '');
  const jobChipColor = inReview || job?.status === 'running' ? 'info'
    : notDownloaded ? 'error'
      : notImported || job?.status === 'cancelled' || job?.status === 'killed' || job?.status === 'recovery_required' ? 'warning'
        : job?.status === 'success' ? 'success' : 'error';
  const local = item.local;
  const absentDiscs = local?.health?.absent_discs ?? [];
  const wanted = item.wanted;
  const mbid = item.mbid || local?.mb_albumid || wanted?.mb_albumid || '';
  const canDownload = Boolean(mbid && item.actions?.can_download);
  const canSearchLidarr = Boolean(wanted?.lidarr_id);
  const year = item.year ? String(item.year) : '';
  const primaryActionLabel = slskdActionLabel(ytdlpEnabled);

  // A finished job (success or failure) re-reads Find Music, so a retry starts from what the library
  // holds now (e.g. after "now partly in the library") rather than the row's stale payload.
  useEffect(() => {
    if (!job || (job.status !== 'success' && job.status !== 'failed') || handledJobRef.current === job.job_id) return;
    handledJobRef.current = job.job_id;
    onChanged();
  }, [job, onChanged]);
  const failureText = jobError ? ''
    : job?.status === 'failed' ? rowFailureText(job)
      : notDownloaded ? knownReason(resultCode) || rowFailureText(job ?? {})
        : notImported ? knownReason(resultCode) || reasonSentence(outcome === 'staged' ? 'staged_for_slot_gate' : 'not_imported')
          : '';

  async function runDownload(method: DownloadMethod) {
    // 0.5.1: auto_import is on, so a download ends in a Beets import -- ask first.
    if (!window.confirm(`Download and import ${item.artist} - ${item.album}? When the download finishes it is imported into the library, which can write tags and move files.`)) return;
    setAction(method);
    setError('');
    setNotice('');
    try {
      const sourceFallback = method === 'slskd' && ytdlpEnabled;
      const payload: DownloadAlbumPayload = {
        artist: item.artist,
        albumartist: item.artist,
        album: item.album,
        year: item.year,
        track_count: local ? local.expected_track_count || local.track_count || undefined : undefined,
        mb_albumid: mbid,
        existing_album_id: local?.album_id,
        method,
        auto_import: true,
        try_ytdlp_fallback: sourceFallback,
        try_source_fallback: sourceFallback,
      };
      const started = await startAlbumDownload(payload);
      setJobId(started.job_id);
    } catch (err) {
      setError(refusalText(err) || sentences(failedBecause('The download could not be started', err), 'Nothing was downloaded. Try again, or check the Jobs page.'));
    } finally {
      setAction(null);
    }
  }

  async function runLidarrSearch() {
    if (!wanted?.lidarr_id) return;
    setAction('lidarr');
    setError('');
    setNotice('');
    try {
      setNotice(lidarrSearchText(await runLidarrAlbumSearch(wanted.lidarr_id)));
    } catch (err) {
      // 409: the reason nothing was sent (its code or known sentence). 400: an id Lidarr does not accept.
      // Anything else (a fixed 502 included) is a fixed sentence plus a client-side cause, never server text.
      const reason = refusalText(err);
      setError(reason ? `Lidarr was not asked to search. ${reason}`
        : (err as { httpStatus?: number } | null)?.httpStatus === 400
          ? 'Lidarr was not asked to search. The request was not accepted. Refresh the list and try again.'
          : sentences(failedBecause('The Lidarr search could not be sent', err), 'Nothing was searched. Try again, or check Lidarr on the System page.'));
    } finally {
      setAction(null);
    }
  }

  return (
    <div className="border-t border-graphite-800 px-4 py-4 first:border-t-0">
      <div className="flex flex-col gap-3 xl:flex-row xl:items-start xl:justify-between">
        <div className="min-w-0 space-y-2">
          <div>
            <div className="whitespace-normal break-words text-base font-semibold leading-6 text-zinc-100">
              {item.artist} - {item.album}{year ? <span className="text-muted"> ({year})</span> : null}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-2">
              {!mbid ? <Chip color="error" label="No MB release ID" size="small" variant="filled" /> : null}
              {item.sources.includes('beets') ? <Chip color="info" label="Missing" size="small" variant="outlined" /> : null}
              {item.sources.includes('lidarr') ? (
                lidarrCached
                  ? <Chip color="warning" label="Wanted (last known)" size="small" title={`From ${lidarrSource}: Lidarr is unavailable now`} variant="outlined" />
                  : <Chip color="secondary" label="Wanted" size="small" variant="outlined" />
              ) : null}
              {wanted && !wanted.monitored ? <Chip color="warning" label="unmonitored" size="small" variant="outlined" /> : null}
              {local?.health ? <Chip color={local.health.color} label={local.health.label} size="small" variant="outlined" /> : null}
            </div>
            <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-sm text-zinc-400">
              <span className={!mbid ? 'font-medium text-rose-300' : undefined}>
                {!mbid ? 'Download disabled until a MusicBrainz release ID is linked.' : item.issue || 'Needs acquisition'}
              </span>
              {local ? (
                // An absent disc's tracks are not in `expected`, so its total is unknown (#947).
                absentDiscs.length
                  ? <span title={`${absentDiscs.length === 1 ? 'Disc' : 'Discs'} ${absentDiscs.join(', ')} ${absentDiscs.length === 1 ? 'is' : 'are'} missing, so ${absentDiscs.length === 1 ? 'its' : 'their'} track count is unknown`}>{local.health?.imported ?? 0}/? local</span>
                  : <span>{local.health?.imported ?? 0}/{local.health?.expected || local.expected_track_count || local.track_count || 0} local</span>
              ) : null}
            </div>
          </div>
          <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted">
            {mbid ? <span className="font-mono">{mbid}</span> : null}
            {wanted?.mb_url ? (
              <a className="text-brass-300 hover:text-brass-200" href={wanted.mb_url} rel="noreferrer" target="_blank">
                MusicBrainz
              </a>
            ) : null}
          </div>
        </div>

        {/* Row hierarchy without a second lamp: SLSKD is the row's one bordered (secondary) action;
            direct sources and Lidarr are tertiary text buttons. Brass stays on "Download next N". */}
        <div className="flex shrink-0 flex-wrap gap-2">
          <Button
            disabled={busy || action !== null || !canDownload}
            size="small"
            title={!mbid ? 'No MusicBrainz release ID is linked for this row' : undefined}
            variant="outlined"
            onClick={() => void runDownload('slskd')}
          >
            {action === 'slskd' ? 'Starting…' : primaryActionLabel}
          </Button>
          {DIRECT_DOWNLOAD_METHODS.map((source) => (
            <Button
              key={source.method}
              disabled={busy || action !== null || !canDownload || !directDownloadMethodEnabled(source.method, ytdlpStatus)}
              size="small"
              title={directDownloadMethodTitle(source.method, ytdlpStatus, ytdlpMessage)}
              variant="text"
              onClick={() => void runDownload(source.method)}
            >
              {action === source.method ? 'Starting…' : source.label}
            </Button>
          ))}
          {canSearchLidarr ? (
            <Button disabled={busy || action !== null} size="small" variant="text" onClick={() => void runLidarrSearch()}>
              {action === 'lidarr' ? 'Queuing…' : 'Search Lidarr'}
            </Button>
          ) : null}
        </div>
      </div>

      {!anyDirectDownloadMethodEnabled(ytdlpStatus) ? <div className="mt-2 text-xs text-muted">Fallback unavailable: {ytdlpMessage}</div> : null}
      {error ? <Alert severity="error" sx={{ mt: 2 }}>{error}</Alert> : null}
      {notice ? <Alert severity="info" sx={{ mt: 2 }} onClose={() => setNotice('')}>{notice}</Alert> : null}
      {jobId || jobError ? (
        <div className="mt-3 rounded border border-graphite-800 bg-graphite-950/70 p-3">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            {running ? <span className="inline-block size-2 motion-safe:animate-pulse rounded-full bg-sky-500" /> : null}
            <span className="font-medium text-zinc-200">{jobLabel}</span>
            {job?.status && !jobError ? (
              <Chip
                color={jobChipColor}
                label={chipLabel}
                size="small"
                variant="outlined"
              />
            ) : null}
            {jobId ? <span className="font-mono text-xs text-muted">{jobId}</span> : null}
            {jobId ? (
              <Link className="text-xs text-brass-300 underline underline-offset-4 hover:text-brass-200" to={jobLink(jobId)}>View job</Link>
            ) : null}
          </div>
          {running ? <LinearProgress sx={{ mt: 1.5, borderRadius: 1 }} /> : null}
          {jobError ? <div className="mt-2 text-xs text-red-300">The job status could not be read. The download may still be running; check it in Jobs before starting it again.</div> : null}
          {job && !jobError && interruptedJobText(job) ? <div className="mt-2 text-xs text-amber-200">{interruptedJobText(job)}</div> : null}
          {inReview ? (
            <div className="mt-2 text-xs text-zinc-300">
              {reasonSentence('queued_for_review')}{' '}
              <Link className="text-brass-300 underline underline-offset-4 hover:text-brass-200" to={REVIEW_QUEUE_PATH}>Open Review queue</Link>
            </div>
          ) : failureText
            ? <div className={`mt-2 text-xs ${notImported ? 'text-amber-200' : 'text-red-300'}`}>{failureText}</div>
            : null}
        </div>
      ) : null}
    </div>
  );
}

export function AcquisitionPanel({
  initialSourceFilter = 'all',
  onSourceFilterChange,
}: {
  initialSourceFilter?: SourceFilter;
  onSourceFilterChange?: (filter: SourceFilter) => void;
}) {
  const navigate = useNavigate();
  const [queue, setQueue] = useState<AcquisitionQueueResponse | null>(null);
  const [ytdlpStatus, setYtdlpStatus] = useState<YtdlpStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [wantedError, setWantedError] = useState('');
  const [query, setQuery] = useState('');
  const [search, setSearch] = useState('');
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>(initialSourceFilter);
  const [albumType, setAlbumType] = useState('');
  const [sort, setSort] = useState<AcquisitionQueueSort>('sort_key');
  const [offset, setOffset] = useState(0);
  const [showUnmonitored, setShowUnmonitored] = useState(false);
  const [refreshStarting, setRefreshStarting] = useState(false);
  const [refreshError, setRefreshError] = useState('');
  const requestRef = useRef(0);
  const searchRef = useRef('');
  const listTopRef = useRef<HTMLHeadingElement>(null);
  // The batch shown is the server's: GET /api/acquisition/download-all/active, re-read while it runs.
  const [batchView, setBatchView] = useState<AcquisitionDownloadAllActiveResponse | null>(null);
  /** A batch this page just started; until the server reports it, nothing else labels it. */
  const [followJobId, setFollowJobId] = useState<string | null>(null);
  const [batchReadError, setBatchReadError] = useState('');
  const [batchBusy, setBatchBusy] = useState(false);
  const batchRequestRef = useRef(0);
  /** Batch jobs seen running here; each refreshes the list once when it succeeds. */
  const watchedBatchesRef = useRef(new Set<string>());
  const [lidarrRetrying, setLidarrRetrying] = useState(false);
  const [batchStarting, setBatchStarting] = useState(false);
  const [batchError, setBatchError] = useState('');
  const [batchNotice, setBatchNotice] = useState('');
  /** Albums the last retry/resume left out, with the server's reason. */
  const [retrySkips, setRetrySkips] = useState<RetrySkip[]>([]);
  /** Albums a refused retry (nothing started) skipped; shown apart, so the last notice stays. */
  const [refusedSkips, setRefusedSkips] = useState<RetrySkip[]>([]);
  const [batchLimit, setBatchLimit] = useState('25');
  const [batchMethod, setBatchMethod] = useState<BatchMethod>('slskd');
  const [batchMissingFirst, setBatchMissingFirst] = useState(true);
  const [batchYtdlpFallback, setBatchYtdlpFallback] = useState(true);

  useEffect(() => {
    setSourceFilter(initialSourceFilter);
    setOffset(0);
  }, [initialSourceFilter]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      const next = query.trim();
      if (next === searchRef.current) return;
      searchRef.current = next;
      setSearch(next);
      setOffset(0);
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [query]);

  // Reads one page of the server's cached list; never asks for a rebuild.
  const load = useCallback(async () => {
    const requestId = ++requestRef.current;
    setLoading(true);
    try {
      const next = await getAcquisitionQueue({
        offset,
        limit: PAGE_SIZE,
        search,
        source: sourceFilter,
        album_type: albumType ? [albumType] : undefined,
        sort,
        include_unmonitored: showUnmonitored,
      });
      if (requestId !== requestRef.current) return;
      setQueue(next);
      setError(next.library_error ? 'The Beets library could not be read, so albums missing from it are not listed. Check Beets on the System page, then click Refresh list.' : '');
      setWantedError(next.wanted_error || '');
    } catch (err) {
      if (requestId !== requestRef.current) return;
      setQueue(null);
      setWantedError('');
      setError(sentences(failedBecause('The Find Music list could not be loaded', err), 'Nothing is shown. Reload the page to try again.'));
    } finally {
      if (requestId === requestRef.current) setLoading(false);
    }
  }, [albumType, offset, search, showUnmonitored, sort, sourceFilter]);

  useEffect(() => { void load(); }, [load]);

  const cacheRefreshing = Boolean(queue?.cache?.refreshing);
  // While the server rebuilds the list, poll its status cheaply (limit=0) and reload the page once it is done.
  useEffect(() => {
    if (!cacheRefreshing) return;
    let cancelled = false;
    const timer = window.setInterval(() => {
      void getAcquisitionQueue({ limit: 0, include_unmonitored: showUnmonitored })
        .then((status) => {
          if (cancelled) return;
          if (status.cache?.refreshing) {
            setQueue((current) => (current ? { ...current, cache: status.cache } : current));
          } else {
            void load();
          }
        })
        .catch(() => undefined); // ponytail: a failed poll just waits for the next tick
    }, REFRESH_POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [cacheRefreshing, load, showUnmonitored]);

  // A refresh or filter change can shrink the list under the current page.
  const total = queue?.total ?? 0;
  useEffect(() => {
    if (queue && offset > 0 && offset >= total) setOffset(Math.max(0, Math.floor((total - 1) / PAGE_SIZE) * PAGE_SIZE));
  }, [offset, queue, total]);

  const refreshList = useCallback(async (afterDownload = false) => {
    setRefreshStarting(true);
    setRefreshError('');
    try {
      // reused: true means the list was still current and no job started; the reload below
      // shows it as is. Otherwise the reload sees cache.refreshing and the status poll follows the build.
      await refreshAcquisitionQueue(showUnmonitored, afterDownload);
      await load();
    } catch (err) {
      setRefreshError(sentences(failedBecause('The list refresh could not be started', err), 'The list shown is unchanged. Try again, or check the Jobs page.'));
    } finally {
      setRefreshStarting(false);
    }
  }, [load, showUnmonitored]);

  // Stable, so a row's job-end effect does not replay on every panel render (#890 QA F2).
  const onRowChanged = useCallback(() => { void refreshList(true); }, [refreshList]);

  /** Re-reads /active; returns the answer, or null when it failed or a newer read overtook it
   * (that newer read may have failed, so an older success is not the current status). */
  const loadBatch = useCallback(async (): Promise<AcquisitionDownloadAllActiveResponse | null> => {
    const requestId = ++batchRequestRef.current;
    try {
      const next = await getAcquisitionDownloadAllActive();
      if (requestId !== batchRequestRef.current) return null;
      setBatchReadError('');
      setBatchView((current) => {
        const shown = current?.batch;
        // A lower seq for the same batch is an older snapshot: keep the newer one.
        if (shown && next.batch && shown.batch_id === next.batch.batch_id && next.batch.seq < shown.seq) {
          return { ...next, batch: shown };
        }
        return next;
      });
      return next;
    } catch (err) {
      // Never '' while unreadable: the message reads 'could not be read' plus a known cause, if any.
      if (requestId === batchRequestRef.current) setBatchReadError(knownErrorText(err) || 'unreadable');
      return null;
    }
  }, []);

  useEffect(() => { void loadBatch(); }, [loadBatch]);

  useEffect(() => {
    void getYtdlpStatus()
      .then(setYtdlpStatus)
      .catch((err) => {
        setYtdlpStatus({
          ok: false,
          ready: false,
          enabled: false,
          cookie_file: '',
          cookie_candidates: [],
          message: failedBecause('its status could not be read', err),
        });
      });
  }, []);

  // The server filters and pages; this page is what is visible.
  const visibleItems = useMemo(() => queue?.items ?? [], [queue]);
  const cache = queue?.cache;
  const cacheState = cache?.state ?? 'ready';
  const hasList = Boolean(queue && (!cache || cache.built_at));
  const status = cacheStatus(cache);
  const filtersActive = Boolean(search || sourceFilter !== 'all' || albumType);
  const albumTypeOptions = Object.entries(queue?.album_types ?? {}).sort(([a], [b]) => a.localeCompare(b));
  if (albumType && !albumTypeOptions.some(([kind]) => kind === albumType)) albumTypeOptions.push([albumType, 0]);
  const sources = queue?.download_sources;
  const fallbackChain = (sources?.fallback_chain ?? []).map((method) => {
    const label = downloadMethodLabel(method as DownloadMethod);
    return sources?.fallbacks?.[method]?.available === false ? `${label} (unavailable)` : label;
  });
  const fallbackReasons = (sources?.fallback_chain ?? [])
    .map((method) => sources?.fallbacks?.[method]?.reason || '')
    .filter((reason, index) => reason && sources?.fallbacks?.[sources.fallback_chain[index]]?.available === false)
    .join('; ');
  const fallbackLabel = fallbackChain.length ? `Fallback: ${fallbackChain.join(' -> ')}` : 'Fallback: configured sources';

  const beetsCount = queue?.counts?.beets ?? 0;
  const lidarr = queue?.lidarr;
  /** null while Lidarr is unavailable: unknown, never shown as 0. */
  const lidarrCount = queue?.counts ? queue.counts.lidarr : 0;
  const lidarrCached = Boolean(lidarr?.state === 'unavailable' && lidarr.rows_from_last_good);
  // A first, incomplete read leaves cached rows with no last good list behind them.
  const lidarrSource = lidarr?.last_good ? 'its last good list' : 'an earlier, incomplete read';
  const mergedCount = queue?.counts?.merged ?? 0;
  const hidden = lidarr?.state === 'available' || lidarr?.state === 'stale' ? queue?.wanted_hidden : null;
  const hiddenParts = hidden ? ([
    [hidden.in_library, 'already in the library'],
    [hidden.awaiting_import, 'on disk, waiting in Review to be imported'],
    [hidden.combined, 'the same library album as another wanted album'],
    [hidden.no_release_group, 'no MusicBrainz release group in Lidarr'],
  ] as const).filter(([n]) => n > 0) : [];
  const hiddenCount = hiddenParts.reduce((sum, [n]) => sum + n, 0);
  const ytdlpEnabled = anyDirectDownloadMethodEnabled(ytdlpStatus);
  const ytdlpMessage = ytdlpStatus?.message || 'Checking yt-dlp status…';
  const batchYtdlpFallbackActive = batchMethod === 'slskd' && batchYtdlpFallback && ytdlpEnabled;
  const batchYtdlpFallbackBlocked = batchMethod === 'slskd' && batchYtdlpFallback && ytdlpStatus && !ytdlpEnabled;
  const shownJob = batchView?.job ?? null;
  // With no batch job at all (e.g. after a restart) the last batch arrives as previous_batch;
  // while any batch job exists, only that job's own state is shown.
  const shownBatch = batchView?.batch ?? (batchView && !batchView.job ? batchView.previous_batch ?? null : null);
  // Started here but not yet reported by the server: shown as starting, with no numbers.
  const following = Boolean(followJobId && shownJob?.job_id !== followJobId);
  // A failed read is unknown, never "running" forever.
  const batchRunning = !batchReadError && (following || shownJob?.status === 'running');
  // Any failed read is unknown until a later read succeeds: a batch may have started that this page cannot see.
  const batchStatusUnknown = Boolean(batchReadError);
  const batchReadCause = batchReadError && batchReadError !== 'unreadable' ? `: ${batchReadError}` : '';
  // The first read has not answered yet: a batch may already be running, so nothing can start.
  const batchChecking = !batchView && !batchReadError;
  const unknownBatchId = (following ? followJobId : shownJob?.job_id) || '';
  const processableItems = useMemo(
    () => visibleItems.filter((item) => Boolean(item.mbid && item.actions?.can_download)),
    [visibleItems],
  );
  const orderedProcessableItems = useMemo(
    () => (batchMissingFirst ? [...processableItems].sort(missingFirstOrder) : processableItems),
    [batchMissingFirst, processableItems],
  );
  const parsedBatchLimit = Math.max(1, Math.min(500, Number.parseInt(batchLimit, 10) || 25));
  // The server never takes a row from Lidarr's last good list in a batch, so neither the
  // count nor the confirm may include one (#921 F6).
  const batchCachedSkipped = orderedProcessableItems.filter((item) => item.lidarr_cached).length;
  const batchItems = useMemo(
    () => orderedProcessableItems.filter((item) => !item.lidarr_cached).slice(0, parsedBatchLimit),
    [orderedProcessableItems, parsedBatchLimit],
  );
  const batchCachedNote = batchCachedSkipped
    ? `${batchCachedSkipped} Lidarr album${batchCachedSkipped === 1 ? '' : 's'} from ${lidarrSource} won't be included.`
    : '';
  const batchHasDownloads = batchItems.some((item) => Boolean(item.actions?.can_download));
  const batchCanStart = Boolean(
    batchItems.length &&
    !batchStarting &&
    !batchRunning &&
    !batchStatusUnknown &&
    !batchChecking &&
    (
      batchMethod === 'slskd' ||
      directDownloadMethodEnabled(batchMethod, ytdlpStatus) ||
      !batchHasDownloads
    )
  );
  // Re-read the batch often while it runs or its status cannot be read, and slowly otherwise.
  const pollBatch = batchRunning || batchStatusUnknown;
  useEffect(() => {
    const timer = window.setInterval(() => void loadBatch(), pollBatch ? BATCH_POLL_MS : BATCH_IDLE_POLL_MS);
    return () => window.clearInterval(timer);
  }, [loadBatch, pollBatch]);

  // Following only bridges the gap until the server shows the batch. Once it has (as the job,
  // the batch or the last batch), the server's answer alone decides, so a batch that later
  // leaves /active (restart, cleared jobs) or is replaced never leaves the page stuck.
  useEffect(() => {
    if (!followJobId || !batchView) return;
    const seen = [batchView.job?.job_id, batchView.batch?.batch_id, batchView.previous_batch?.batch_id, batchView.last_job?.job_id];
    if (!seen.includes(followJobId)) return;
    setFollowJobId(null);
  }, [batchView, followJobId]);

  // A batch seen running that then succeeds refreshes the list once (after_download).
  useEffect(() => {
    const jobId = shownJob?.job_id;
    if (!jobId) return;
    if (shownJob.status === 'running') watchedBatchesRef.current.add(jobId);
    else if (shownJob.status === 'success' && watchedBatchesRef.current.delete(jobId)) void refreshList(true);
  }, [refreshList, shownJob]);

  /** Right before a start or retry: the shown state may be stale (another client may have started a batch). */
  async function batchIsFree() {
    const fresh = await loadBatch();
    if (!fresh) {
      setBatchError('Nothing was started: the Download All status could not be read. Try again in a moment.');
      return false;
    }
    if (fresh.job?.status === 'running') {
      setBatchError(`Nothing was started: batch ${fresh.job.job_id} is running now.`);
      return false;
    }
    return true;
  }

  function followBatch(jobId: string) {
    watchedBatchesRef.current.add(jobId);
    setFollowJobId(jobId);
    void loadBatch();
  }

  async function retryBatch(mode: 'retry_failed' | 'resume') {
    if (!shownBatch) return;
    const counts = retryCounts(shownBatch);
    const count = mode === 'resume' ? counts.resume : counts.retry;
    const confirmed = window.confirm(
      `${mode === 'resume' ? 'Resume' : 'Retry'} ${count} ${count === 1 ? 'album' : 'albums'} from batch ${shownBatch.batch_id}? Each finished download is imported into the library, which can write tags and move files. Albums already in the library or downloading now are not started again.`,
    );
    if (!confirmed) return;
    setBatchBusy(true);
    setBatchError('');
    const batchItems = shownBatch.items;
    // Only real skips: rows the mode never takes come back as not_applicable.
    const skipsOf = (rows?: Array<{ key: string; outcome?: string; action?: string; reason?: string }>) => (rows ?? [])
      .filter((row) => row.action === 'skipped')
      .map((row) => {
        const found = batchItems.find((entry) => entry.key === row.key);
        return { key: row.key, name: found ? [found.artist, found.album].filter(Boolean).join(' – ') || row.key : row.key, reason: row.reason };
      });
    try {
      if (!(await batchIsFree())) return;
      const started = await retryAcquisitionDownloadBatch(shownBatch.batch_id, mode);
      setRetrySkips(skipsOf(started.items));
      setRefusedSkips([]);
      followBatch(started.job_id);
    } catch (err) {
      // A refusal that itemises its skips replaces the notice; any other failure keeps the last one.
      const skips = skipsOf((err as { body?: { items?: Array<{ key: string; outcome?: string; action?: string; reason?: string }> } } | null)?.body?.items);
      const nothingToRetry = errorCode(err) === 'nothing_to_retry';
      // Nothing started, so the last retry's notice stays; this refusal gets its own block.
      if (skips.length) setRefusedSkips(skips);
      // When nothing started, the per-album notice says why; a bare error would only repeat it.
      if (!(nothingToRetry && skips.length)) setBatchError(retryErrorText(err, shownBatch.batch_id));
      if (batchSlotHeld(err)) void loadBatch(); // show the batch that holds the slot
    } finally {
      setBatchBusy(false);
    }
  }

  async function cancelBatch() {
    const jobId = shownJob?.job_id;
    if (!jobId) return;
    const confirmed = window.confirm(
      `Cancel batch ${jobId}? Albums already imported stay in the library. The album in progress stops and may be left partly downloaded; Resume starts the unfinished albums again later.`,
    );
    if (!confirmed) return;
    setBatchBusy(true);
    setBatchError('');
    try {
      await killJob(jobId);
      void loadBatch();
    } catch (err) {
      setBatchError(sentences(failedBecause(`Batch ${jobId} could not be cancelled`, err), 'It is still running. Try again, or cancel it from the Jobs page.'));
    } finally {
      setBatchBusy(false);
    }
  }

  async function retryLidarr() {
    setLidarrRetrying(true);
    setRefreshError('');
    try {
      await retryLidarrWanted();
      await load();
    } catch (err) {
      setRefreshError(sentences(failedBecause('Lidarr could not be retried', err), 'The list shown is unchanged. Try again in a minute.'));
    } finally {
      setLidarrRetrying(false);
    }
  }

  async function runDownloadAll() {
    // Exactly the rows shown and confirmed: the server orders its snapshot by sort_key
    // before applying `limit`, so sending more keys could download different albums.
    const selectedKeys = batchItems.map((item) => item.key);
    if (!batchCanStart || !selectedKeys.length) return;
    const confirmed = window.confirm(
      `Start sequential ${downloadMethodLabel(batchMethod)} download for ${selectedKeys.length} Acquire item(s)? Each finished download is imported into the library, which can write tags and move files.${batchCachedNote ? ` ${batchCachedNote}` : ''}`,
    );
    if (!confirmed) return;
    setBatchStarting(true);
    setBatchError('');
    setBatchNotice('');
    try {
      if (!(await batchIsFree())) return;
      const useFallback = batchMethod === 'slskd' && batchYtdlpFallback && ytdlpEnabled;
      const started = await startAcquisitionDownloadAll({
        keys: selectedKeys,
        method: batchMethod,
        include_unmonitored: showUnmonitored,
        try_ytdlp_fallback: useFallback,
        try_source_fallback: useFallback,
        prioritize: batchMissingFirst ? 'beets_first' : 'queue',
        limit: parsedBatchLimit,
      });
      // The notices belonged to earlier retries; a new batch has started.
      setRetrySkips([]);
      setRefusedSkips([]);
      setBatchNotice(started.notice || '');
      followBatch(started.job_id);
    } catch (err) {
      if (batchSlotHeld(err)) {
        setBatchError('Nothing was started: another Download All batch is running. Cancel it or wait for it to finish, then start again.');
        void loadBatch(); // show the batch that holds the slot
      } else if (errorCode(err) === 'queue_not_ready') {
        setBatchError('Nothing was started: the Find Music list is still building. Wait until the list status above says it is ready, then start the download again.');
        void load();
      } else {
        setBatchError(sentences(failedBecause('The batch download could not be started', err), 'Nothing was downloaded. Try again, or check the Jobs page.'));
      }
    } finally {
      setBatchStarting(false);
    }
  }

  function selectSourceFilter(nextFilter: SourceFilter) {
    setSourceFilter(nextFilter);
    setOffset(0);
    onSourceFilterChange?.(nextFilter);
  }

  function goToPage(nextOffset: number) {
    setOffset(nextOffset);
    listTopRef.current?.focus();
  }

  const pageStart = visibleItems.length ? offset + 1 : 0;
  const pageEnd = offset + visibleItems.length;

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
        <div>
          <h2 className="text-base font-medium text-zinc-200">Music downloads</h2>
          {hasList ? (
            <div className="mt-1 flex flex-wrap gap-2">
              <Chip label={`${beetsCount} library ${beetsCount === 1 ? 'album' : 'albums'} to find`} size="small" variant="outlined" />
              {lidarr?.state === 'not_configured' ? null : lidarrCount === null ? (
                <Chip color="warning" label="Lidarr wanted: unknown" size="small" variant="outlined" />
              ) : (
                <Chip label={`${lidarrCount} wanted ${lidarrCount === 1 ? 'album' : 'albums'} (Lidarr)`} size="small" variant="outlined" />
              )}
              {mergedCount ? <Chip color="info" label={`${mergedCount} in both lists`} size="small" variant="outlined" /> : null}
              {hiddenCount ? (
                <Chip
                  label={`${hiddenCount.toLocaleString()} Lidarr wanted albums not listed: ${hiddenParts.map(([n, why]) => `${n.toLocaleString()} ${why}`).join('; ')}`}
                  size="small"
                  variant="outlined"
                />
              ) : null}
            </div>
          ) : null}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="flex items-center gap-2 rounded border border-graphite-700 px-2 py-1.5 text-sm text-zinc-400">
            <span>Method</span>
            <select
              className="rounded border border-field-border bg-graphite-950 px-2 py-1 text-sm text-zinc-200 outline-none focus:border-brass-400"
              value={batchMethod}
              onChange={(event) => setBatchMethod(event.target.value as BatchMethod)}
            >
              <option value="slskd">SLSKD</option>
              {DIRECT_DOWNLOAD_METHODS.map((source) => (
                <option key={source.method} value={source.method}>{source.label}</option>
              ))}
            </select>
          </label>
          <TextField
            label="Limit"
            size="small"
            type="number"
            value={batchLimit}
            sx={{ width: '6rem' }}
            slotProps={{ htmlInput: { min: 1, max: 500 } }}
            onChange={(event) => setBatchLimit(event.target.value)}
          />
          <label className="flex cursor-pointer items-center gap-2 rounded border border-graphite-700 px-3 py-1.5 text-sm text-zinc-400">
            <input
              checked={batchMissingFirst}
              className="accent-brass-500"
              type="checkbox"
              onChange={(event) => setBatchMissingFirst(event.target.checked)}
            />
            Missing first
          </label>
          <label className="flex cursor-pointer items-center gap-2 rounded border border-graphite-700 px-3 py-1.5 text-sm text-zinc-400">
            <input
              checked={batchYtdlpFallbackActive}
              className="accent-brass-500"
              disabled={batchMethod !== 'slskd' || !ytdlpEnabled}
              type="checkbox"
              title={batchYtdlpFallbackBlocked ? ytdlpMessage : fallbackReasons || undefined}
              onChange={(event) => setBatchYtdlpFallback(event.target.checked)}
            />
            {batchYtdlpFallbackBlocked ? `Fallback unavailable: ${ytdlpMessage}` : fallbackLabel}
          </label>
          {batchRunning ? (
            <span className="rounded border border-sky-700/70 px-3 py-1.5 text-sm font-medium text-sky-200">
              Batch running
            </span>
          ) : batchStatusUnknown ? (
            <span className="rounded border border-amber-700/70 px-3 py-1.5 text-sm font-medium text-amber-200">
              Batch status unknown
            </span>
          ) : batchChecking ? (
            <span className="rounded border border-graphite-700 px-3 py-1.5 text-sm font-medium text-muted">
              Checking batch status…
            </span>
          ) : batchItems.length ? (
            <Button
              disabled={loading || !batchCanStart}
              size="small"
              title={`${processableItems.length} downloadable row(s) on this page`}
              variant="contained"
              onClick={() => void runDownloadAll()}
            >
              {batchStarting ? 'Starting…' : `Download next ${batchItems.length}`}
            </Button>
          ) : (
            <span className="rounded border border-graphite-700 px-3 py-1.5 text-sm font-medium text-muted">
              No downloadable rows
            </span>
          )}
          <Button
            disabled={refreshStarting || cacheRefreshing}
            size="small"
            title="Rebuild the list from Beets and Lidarr in the background"
            variant="outlined"
            onClick={() => void refreshList()}
          >
            {refreshStarting ? 'Starting…' : cacheRefreshing ? 'Updating list…' : 'Refresh list'}
          </Button>
        </div>
      </div>

      {loading ? <LinearProgress aria-label="Loading the Find Music list" sx={{ borderRadius: 1 }} /> : null}
      {/* Polite live region: building / refreshing / age changes are announced. */}
      <div aria-live="polite" role="status">
        {status && status.severity ? (
          <Alert role="presentation" severity={status.severity}>{status.text}</Alert>
        ) : status ? (
          <p className="text-xs text-muted">{status.text}</p>
        ) : null}
      </div>
      {error ? <Alert severity="error">{error}</Alert> : null}
      {refreshError ? <Alert severity="error" onClose={() => setRefreshError('')}>{refreshError}</Alert> : null}
      {batchError && !batchRunning ? <Alert severity="error" onClose={() => setBatchError('')}>{batchError}</Alert> : null}
      {batchNotice ? <Alert severity="info" onClose={() => setBatchNotice('')}>{batchNotice}</Alert> : null}
      {batchCachedNote && !batchRunning ? <p className="text-xs text-muted">{batchCachedNote}</p> : null}
      <RetrySkips skips={retrySkips} onDismiss={() => setRetrySkips([])} />
      <RetrySkips nothingStarted skips={refusedSkips} onDismiss={() => setRefusedSkips([])} />
      {sources && !sources.slskd_configured && batchMethod === 'slskd' ? (
        <Alert severity="warning">
          SLSKD downloads cannot start: {sources.slskd_error || 'slskd is not configured'}. Set it in the container environment and recreate the container, or use a direct source button on a row.
        </Alert>
      ) : null}
      {batchYtdlpFallbackBlocked ? (
        <Alert severity="warning">
          Download All will run SLSKD only. Fallback unavailable: {ytdlpMessage}
        </Alert>
      ) : null}
      {/* Polite live region: the Lidarr error, retry and recovery changes are announced. */}
      <div aria-live="polite" className="empty:sr-only">
        {lidarr?.state === 'unavailable' && cacheRefreshing ? (
          <Alert role="presentation" severity="info">{lidarrRetryingText(lidarr, hasList)}</Alert>
        ) : lidarr && lidarr.state !== 'available' ? (
          <Alert
            role="presentation"
            severity={lidarr.state === 'not_configured' ? 'info' : 'warning'}
            action={lidarr.retryable ? (
              <Button color="inherit" disabled={lidarrRetrying} size="small" onClick={() => void retryLidarr()}>
                {lidarrRetrying ? 'Retrying…' : 'Retry Lidarr'}
              </Button>
            ) : undefined}
          >
            {lidarrStatusText(lidarr)}
          </Alert>
        ) : !lidarr && wantedError ? (
          <Alert role="presentation" severity={wantedError.includes('not configured') ? 'warning' : 'error'}>
            {wantedError.includes('not configured')
              ? 'Lidarr API key is not configured. Set LIDARR_API_KEY and LIDARR_URL in the container environment.'
              : 'The Lidarr wanted list could not be loaded, so wanted albums are not listed. Check Lidarr on the System page, then click Retry Lidarr.'}
          </Alert>
        ) : null}
      </div>
      {batchStatusUnknown ? (
        <Alert
          severity="warning"
          action={<Button color="inherit" size="small" onClick={() => navigate(unknownBatchId ? jobLink(unknownBatchId) : '/jobs')}>View in Jobs</Button>}
        >
          {sentences(
            unknownBatchId
              ? `The status of batch ${unknownBatchId} could not be read${batchReadCause}`
              : `The Download All status could not be read${batchReadCause}`,
            'It may still be running on the server, so nothing here is shown as running or finished. This page keeps checking; open the job in Jobs to see its log.',
          )}
        </Alert>
      ) : following && followJobId ? (
        <div className="rounded border border-sky-500/30 bg-sky-950/15 p-3">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span className="font-medium text-zinc-200">{`Starting batch ${followJobId}`}</span>
            <Button size="small" variant="outlined" onClick={() => navigate(jobLink(followJobId))}>View in Jobs</Button>
          </div>
          <LinearProgress aria-label="Batch starting" sx={{ mt: 1.5, borderRadius: 1 }} />
          <div className="mt-2 text-xs text-zinc-400">Waiting for the server to report this batch. Album counts appear here once it does.</div>
        </div>
      ) : shownBatch ? (
        <DownloadBatchCard
          batch={shownBatch}
          busy={batchBusy}
          error={batchRunning ? batchError : ''}
          running={batchRunning}
          onCancel={() => void cancelBatch()}
          onRetry={(mode) => void retryBatch(mode)}
        />
      ) : shownJob || batchView?.last_job?.job_id ? (
        <LegacyBatchNote
          finishedAt={shownJob ? shownJob.finished_at : batchView?.last_job?.finished_at ?? batchView?.last_job?.created_at}
          jobId={(shownJob?.job_id || batchView?.last_job?.job_id) ?? ''}
          status={shownJob ? shownJob.status : batchView?.last_job?.status}
        />
      ) : null}

      {hasList ? (
        <>
          <div className="flex flex-wrap gap-3">
            <TextField
              label="Search"
              placeholder="artist, album, year, or MBID"
              size="small"
              value={query}
              sx={{ minWidth: '18rem' }}
              onChange={(event) => setQuery(event.target.value)}
            />
            <div aria-label="Show rows from" className="flex max-w-full flex-wrap overflow-hidden rounded border border-graphite-700" role="group">
              {SOURCE_OPTIONS.map((option) => (
                <button
                  key={option.value}
                  aria-pressed={sourceFilter === option.value}
                  className={[
                    'flex-auto px-3 py-2 text-sm whitespace-nowrap transition-colors',
                    sourceFilter === option.value
                      ? 'bg-brass-500 text-graphite-950'
                      : 'bg-graphite-950 text-zinc-300 hover:bg-graphite-900',
                  ].join(' ')}
                  type="button"
                  onClick={() => selectSourceFilter(option.value)}
                >
                  {option.label}
                </button>
              ))}
            </div>
            <label className="flex items-center gap-2 rounded border border-graphite-700 px-2 text-sm text-zinc-400">
              <span>Album type</span>
              <select
                className="rounded border border-field-border bg-graphite-950 px-2 py-1 text-sm text-zinc-200 outline-none focus:border-brass-400"
                value={albumType}
                onChange={(event) => { setAlbumType(event.target.value); setOffset(0); }}
              >
                <option value="">All types</option>
                {albumTypeOptions.map(([kind, count]) => (
                  <option key={kind} value={kind}>{`${kind} (${count})`}</option>
                ))}
              </select>
            </label>
            <label className="flex items-center gap-2 rounded border border-graphite-700 px-2 text-sm text-zinc-400">
              <span>Sort</span>
              <select
                className="rounded border border-field-border bg-graphite-950 px-2 py-1 text-sm text-zinc-200 outline-none focus:border-brass-400"
                value={sort}
                onChange={(event) => { setSort(event.target.value as AcquisitionQueueSort); setOffset(0); }}
              >
                {SORT_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>{option.label}</option>
                ))}
              </select>
            </label>
            <label className="flex cursor-pointer items-center gap-2 rounded border border-graphite-700 px-3 text-sm text-zinc-400">
              <input
                checked={showUnmonitored}
                className="accent-brass-500"
                type="checkbox"
                onChange={(event) => { setShowUnmonitored(event.target.checked); setOffset(0); }}
              />
              Show unmonitored
            </label>
          </div>

          <h3 ref={listTopRef} className="text-sm text-zinc-400 outline-none [text-wrap:balance]" tabIndex={-1}>
            {total ? `Showing ${pageStart}-${pageEnd} of ${total}${lidarrCached ? `, with Lidarr albums from ${lidarrSource}` : ''}` : 'No rows'}
          </h3>

          {!visibleItems.length ? (
            filtersActive ? (
              <CleanEmptyState title="No rows match these filters" />
            ) : cacheState === 'ready' || cacheState === 'stale' ? (
              <CleanEmptyState title="Nothing to download" message="No missing library music or monitored Lidarr wanted albums need download." tone="success" />
            ) : (
              <CleanEmptyState title="List may be out of date" message="The previous list had no rows. It may be out of date; see the status above." tone="warning" />
            )
          ) : (
            <div className="overflow-hidden rounded border border-graphite-800 bg-graphite-950">
              {visibleItems.map((item) => (
                <AcquisitionRow
                  key={item.key}
                  item={item}
                  lidarrCached={lidarrCached}
                  lidarrSource={lidarr?.last_good ? "Lidarr's last good list" : lidarrSource}
                  onChanged={onRowChanged}
                  ytdlpEnabled={ytdlpEnabled}
                  ytdlpMessage={ytdlpMessage}
                  ytdlpStatus={ytdlpStatus}
                />
              ))}
            </div>
          )}

          {total > PAGE_SIZE ? (
            <nav aria-label="Find Music pages" className="flex flex-wrap items-center gap-2">
              <Button disabled={loading || offset === 0} size="small" variant="outlined" onClick={() => goToPage(Math.max(0, offset - PAGE_SIZE))}>
                Previous page
              </Button>
              <span className="text-sm text-zinc-400">
                Page {Math.floor(offset / PAGE_SIZE) + 1} of {Math.ceil(total / PAGE_SIZE)}
              </span>
              <Button disabled={loading || offset + PAGE_SIZE >= total} size="small" variant="outlined" onClick={() => goToPage(offset + PAGE_SIZE)}>
                Next page
              </Button>
            </nav>
          ) : null}
        </>
      ) : null}
    </div>
  );
}
