import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import LinearProgress from '@mui/material/LinearProgress';
import { Link } from 'react-router';
import type { DownloadBatch, DownloadBatchItem, DownloadBatchOutcome, DownloadBatchStage } from '../../api/types';
import { formatAge, formatShortDateTime, normaliseEpochSeconds } from '../../lib/dates';
import { IN_REVIEW_LABEL, REVIEW_QUEUE_PATH, isPlainReason } from '../../lib/jobFeed';
import { knownReason, knownSentence, reasonSentence } from '../../lib/acquisitionReasons';

export { GENERIC_FAILURE, knownReason, knownSentence, reasonSentence } from '../../lib/acquisitionReasons';

// One Download All batch, drawn only from that batch's own structured state
// (backend/acquisition_batch.py, schema 1). Nothing here reads a log line or another batch.

const STAGE_LABEL: Record<DownloadBatchStage, string> = {
  pending: 'Waiting to start',
  searching: 'Searching',
  queued_at_peer: 'Queued with peer',
  transferring: 'Downloading',
  stalled: 'Stalled',
  validating: 'Checking files',
  awaiting_import_slot: 'Waiting for the import slot',
  matching: 'Matching',
  importing: 'Importing',
  awaiting_review: 'Waiting for review',
  verified_in_library: 'In the library',
  finished: 'Finished',
};

const OUTCOME_LABEL: Record<DownloadBatchOutcome, string> = {
  imported: 'Imported',
  partial: 'Partly imported',
  already_present: 'Already in the library',
  transferred: 'Downloaded, not imported',
  review: IN_REVIEW_LABEL,
  skipped: 'Skipped',
  cancelled: 'Cancelled',
  failed: 'Failed',
  interrupted: 'Interrupted',
};

/** Rows the retry endpoint takes, per mode (mirrors acquisition_batch's rule, #889 round 4):
 * retry_failed takes these outcomes plus skips for a transient reason; resume never takes skips.
 * The server still re-checks each row, so an eligible row can come back skipped. */
const RETRYABLE: DownloadBatchOutcome[] = ['failed', 'partial', 'cancelled', 'interrupted', 'transferred'];
// Transient skips; already_present, identity_missing, library_ambiguous and legacy library_album_only stay final.
const RETRYABLE_SKIP_REASONS = ['already_downloading', 'library_unavailable', 'tracks_unreadable', 'pending_review',
  'staged_unimported', 'lidarr_downloading', 'lidarr_check_failed', 'coordination_check_failed'];
const RESUMABLE: DownloadBatchOutcome[] = ['cancelled', 'interrupted'];

function retryEligible(row: DownloadBatchItem, mode: 'retry_failed' | 'resume') {
  if (!row.outcome) return false;
  if (mode === 'resume') return RESUMABLE.includes(row.outcome);
  return RETRYABLE.includes(row.outcome) || (row.outcome === 'skipped' && RETRYABLE_SKIP_REASONS.includes(row.reason_code));
}

const OUTCOME_ORDER: DownloadBatchOutcome[] = ['imported', 'partial', 'already_present', 'review', 'transferred', 'failed', 'cancelled', 'interrupted', 'skipped'];

export const jobLink = (jobId: string) => `/jobs?job=${encodeURIComponent(jobId)}`;
export { REVIEW_QUEUE_PATH };

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

function megabytes(bytes: number) {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** Free text shown as is only when it is plain (isPlainReason); otherwise the fallback sentence. */
const plainOr = (text: string, fallback: string) => (!text ? '' : isPlainReason(text) ? text : fallback);

function reasonText(row: DownloadBatchItem) {
  // A known sentence first, then the code's sentence. Only a legacy row with no code (from before codes
  // existed) may show its own plain error; anything else is generic.
  const known = knownSentence(row.error ?? '');
  if (known) return known;
  if (row.reason_code) return reasonSentence(row.reason_code);
  if (row.error && isPlainReason(row.error)) return row.error;
  return row.outcome === 'failed' || row.error ? reasonSentence() : '';
}

/** "8 of 16 files", plus bytes, speed and ETA only when the provider's numbers are reliable. */
function transferText(row: DownloadBatchItem) {
  const t = row.transfer;
  const parts: string[] = [];
  if (t.files_total) parts.push(`${t.files_done ?? 0} of ${t.files_total} files`);
  if (t.reliable) {
    if (t.bytes_total) parts.push(`${megabytes(t.bytes_done ?? 0)} of ${megabytes(t.bytes_total)}`);
    if (t.speed_bps) parts.push(`${megabytes(t.speed_bps)}/s`);
    if (t.eta_seconds !== null && t.eta_seconds !== undefined) {
      parts.push(t.eta_seconds < 60 ? 'less than a minute left' : `about ${Math.round(t.eta_seconds / 60)} min left`);
    }
  }
  return parts.join(', ');
}

/** "next try in 90 s", "last progress 2 min ago". */
function timingText(row: DownloadBatchItem) {
  const now = Date.now() / 1000;
  const parts: string[] = [];
  if (row.next_retry_at) {
    const wait = Math.max(0, Math.round(row.next_retry_at - now));
    parts.push(wait < 120 ? `next try in ${wait} s` : `next try in ${Math.round(wait / 60)} min`);
  }
  if (row.last_progress_at) parts.push(`last progress ${formatAge(now - row.last_progress_at)}`);
  return parts.join(', ');
}

function albumName(row: DownloadBatchItem) {
  return [row.artist, row.album].filter(Boolean).join(' – ') || row.key;
}

/** The album the batch is on now: the current index, else the first one still in progress. */
function currentItem(batch: DownloadBatch) {
  const open = batch.items.filter((row) => !row.outcome && row.stage !== 'pending');
  return open.find((row) => row.index === batch.current_index) ?? open[0] ?? null;
}

export function retryCounts(batch: DownloadBatch) {
  return {
    retry: batch.items.filter((row) => retryEligible(row, 'retry_failed')).length,
    resume: batch.items.filter((row) => retryEligible(row, 'resume')).length,
  };
}

export function DownloadBatchCard({
  batch,
  running,
  busy,
  error,
  onCancel,
  onRetry,
}: {
  batch: DownloadBatch;
  running: boolean;
  busy: boolean;
  error: string;
  onCancel: () => void;
  onRetry: (mode: 'retry_failed' | 'resume') => void;
}) {
  const { albums, tracks, files } = batch.summary;
  const finished = Math.max(0, albums.total - albums.pending - albums.running);
  const outcomes = OUTCOME_ORDER.filter((key) => albums[key]).map((key) => `${albums[key]} ${OUTCOME_LABEL[key].toLowerCase()}`);
  const now = running ? currentItem(batch) : null;
  const { retry, resume } = running ? { retry: 0, resume: 0 } : retryCounts(batch);
  const finishedAt = normaliseEpochSeconds(batch.finished_at);
  const shownError = plainOr(error, 'The batch action failed. Open the batch in Jobs for the technical details.');
  const waitText = plainOr(now?.wait_reason ?? '', 'Waiting; open its download job for details');
  // Rows waiting in Review are not done: no green "Finished" for them (#890 QA F8).
  const onlyReview = albums.review > 0 && albums.review === finished;

  return (
    <div className={running ? 'rounded border border-sky-500/30 bg-sky-950/15 p-3' : 'rounded border border-graphite-800 bg-graphite-950/45 p-3'}>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="font-medium text-zinc-200">{running ? 'Downloading albums' : 'Last batch'}</span>
        <Chip
          color={running ? 'info' : albums.failed || albums.interrupted || albums.cancelled ? 'warning' : albums.review ? 'info' : 'success'}
          label={running ? 'Running' : batch.status === 'interrupted' ? 'Interrupted' : batch.status === 'cancelled' ? 'Cancelled' : onlyReview ? IN_REVIEW_LABEL : 'Finished'}
          size="small"
          variant="outlined"
        />
        <span className="text-xs tabular-nums text-zinc-300">
          {`${finished} of ${plural(albums.total, 'album')} finished`}{outcomes.length ? `: ${outcomes.join(', ')}` : ''}
        </span>
        {finishedAt && !running ? <span className="text-xs text-muted">{`Finished ${formatShortDateTime(finishedAt * 1000)}`}</span> : null}
        <span className="ml-auto flex flex-wrap gap-2">
          {running ? (
            <Button color="warning" disabled={busy} size="small" variant="outlined" onClick={onCancel}>Cancel batch</Button>
          ) : null}
          {retry ? (
            <Button disabled={busy} size="small" variant="contained" onClick={() => onRetry('retry_failed')}>{`Retry ${retry} failed`}</Button>
          ) : null}
          {resume ? (
            <Button disabled={busy} size="small" variant="outlined" onClick={() => onRetry('resume')}>{`Resume ${resume} unfinished`}</Button>
          ) : null}
          <Button component={Link} size="small" to={jobLink(batch.batch_id)} variant="outlined">View in Jobs</Button>
        </span>
      </div>
      {running && albums.total ? (
        <LinearProgress
          aria-label="Batch progress, albums finished"
          sx={{ mt: 1.5, borderRadius: 1 }}
          value={Math.round((finished / albums.total) * 100)}
          variant="determinate"
        />
      ) : null}
      {tracks.expected || files.total ? (
        <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs tabular-nums text-zinc-400">
          {tracks.expected ? <span>{`${tracks.added} tracks added, ${tracks.missing} missing`}</span> : null}
          {files.total ? <span>{`${files.done} of ${files.total} files transferred`}</span> : null}
        </div>
      ) : null}
      {now ? (
        <div aria-label="Album in progress" className="mt-2 space-y-0.5 text-sm" role="group">
          <div className="text-zinc-200">
            <span className="font-medium">{albumName(now)}</span>
            <span className="ml-2 text-xs text-sky-200">{STAGE_LABEL[now.stage] ?? now.stage}</span>
          </div>
          {waitText ? <div className="text-xs text-zinc-300">{waitText}</div> : null}
          {transferText(now) ? <div className="text-xs tabular-nums text-zinc-400">{transferText(now)}</div> : null}
          {timingText(now) ? <div className="text-xs text-muted">{timingText(now)}</div> : null}
        </div>
      ) : running ? (
        <div className="mt-2 text-xs text-zinc-400">No album has started yet. The album being worked on shows here once it starts.</div>
      ) : null}
      {shownError ? <div className="mt-2 text-xs text-red-300">{shownError}</div> : null}
      {batch.items.length ? (
        <details className="mt-2">
          <summary className="cursor-pointer py-1 text-xs text-muted hover:text-zinc-200">Details</summary>
          <ul aria-label="Albums in this batch" className="mt-2 space-y-1.5 text-xs">
            {batch.items.map((row) => {
              const reason = reasonText(row);
              const missing = row.tracks.missing?.length ?? 0;
              return (
                <li key={`${row.index}-${row.key}`} className="flex flex-wrap items-baseline gap-x-2">
                  <span className="text-zinc-200">{albumName(row)}</span>
                  <span className={row.outcome === 'failed' ? 'text-rose-300' : 'text-zinc-300'}>
                    {row.outcome ? OUTCOME_LABEL[row.outcome] : STAGE_LABEL[row.stage] ?? row.stage}
                  </span>
                  {reason ? <span className="text-muted">{reason}</span> : null}
                  {missing ? <span className="text-muted">{`${plural(missing, 'track')} missing`}</span> : null}
                  {row.outcome === 'review' ? (
                    <Link className="text-brass-300 underline underline-offset-4 hover:text-brass-200" to={REVIEW_QUEUE_PATH}>
                      Open Review queue
                    </Link>
                  ) : null}
                  {row.child_job_id ? (
                    <Link className="text-brass-300 underline underline-offset-4 hover:text-brass-200" to={jobLink(row.child_job_id)}>
                      Download job
                    </Link>
                  ) : null}
                </li>
              );
            })}
          </ul>
        </details>
      ) : null}
    </div>
  );
}

/** Why the retry endpoint left an album out (its `items[].reason`, or a skipped row's `reason_code`), in plain words. */
export function skipReasonText(reason?: string) {
  return knownReason(reason) || 'The server did not retry it; open the batch in Jobs for details.';
}

export type RetrySkip = { key: string; name: string; reason?: string };

/** The albums a retry or resume left out, one line each with its reason. */
export function RetrySkips({ skips, nothingStarted = false, onDismiss }: { skips: RetrySkip[]; nothingStarted?: boolean; onDismiss: () => void }) {
  if (!skips.length) return null;
  return (
    <section aria-label={nothingStarted ? 'Refused retry' : 'Retry notice'} className="rounded border border-amber-700/50 bg-amber-950/20 p-3 text-sm text-zinc-200">
      <div className="flex items-start justify-between gap-2">
        <p>{nothingStarted
          ? `Nothing was retried: ${plural(skips.length, 'album')} ${skips.length === 1 ? 'was' : 'were'} skipped:`
          : `${plural(skips.length, 'album')} ${skips.length === 1 ? 'was' : 'were'} not retried:`}</p>
        <Button size="small" variant="text" onClick={onDismiss}>Dismiss</Button>
      </div>
      <ul aria-label={nothingStarted ? 'Albums the refused retry skipped' : 'Albums not retried'} className="mt-1 space-y-1 text-xs">
        {skips.map((skip) => (
          <li key={skip.key}>
            <span className="text-zinc-100">{skip.name}</span>
            <span className="text-zinc-300">{`: ${skipReasonText(skip.reason)}`}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
