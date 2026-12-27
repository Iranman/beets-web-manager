// "Import as singletons" (beet import -s): each file is matched on its own and
// imported as a loose track, sent to Review, or reported as a duplicate.
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import { useState } from 'react';
import { Link } from 'react-router';
import { startSingletonImport } from '../../api/client';
import { JobStatusCard } from '../../components/JobStatusCard';
import { errorMessage, sentences } from '../../lib/errors';
import { useJobPoll } from '../../lib/hooks';

/** One file's outcome in the job result (backend/singleton_import_service.import_file). */
export interface SingletonOutcome {
  path: string;
  status: 'imported' | 'review' | 'duplicate' | 'failed' | string;
  reason?: string;
  reason_code?: string;
  queued?: boolean;
  error?: string;
  library_path?: string;
  transaction_id?: string;
  existing_item_id?: number;
  existing_path?: string;
}

interface SingletonResult {
  files?: number;
  counts?: Record<string, number>;
  results?: SingletonOutcome[];
}

const LINK = 'text-sky-300 underline underline-offset-2';
const fileName = (p: string) => p.split(/[\\/]/).pop() || p;

export function SingletonOutcomeRow({ outcome }: { outcome: SingletonOutcome }) {
  const { status } = outcome;
  let label: string;
  let detail: string;
  let tone: string;
  let link: React.ReactNode = null;
  if (status === 'imported') {
    label = 'Imported';
    tone = 'text-success';
    detail = outcome.library_path ? `Placed at ${outcome.library_path}` : 'Added to the library';
    link = outcome.transaction_id ? (
      <Link className={LINK} to={`/import?tab=changes&tx=${encodeURIComponent(outcome.transaction_id)}`}>View or undo in Library Changes</Link>
    ) : <Link className={LINK} to="/library">Open Library</Link>;
  } else if (status === 'review') {
    label = 'Sent to Review';
    tone = 'text-warning';
    detail = outcome.queued === false
      ? sentences(outcome.reason || '', 'It could not be added to Review; nothing was imported. Run the import again or check the job log.')
      : outcome.reason || 'Needs confirmation in Review.';
    link = outcome.queued === false ? null : <Link className={LINK} to="/import?tab=review">Open Review</Link>;
  } else if (status === 'duplicate') {
    label = 'Duplicate';
    tone = 'text-muted';
    detail = outcome.existing_path
      ? `Already in the library at ${outcome.existing_path}; nothing was imported.`
      : 'Already in the library; nothing was imported.';
    link = <Link className={LINK} to="/library">Open Library</Link>;
  } else {
    label = 'Failed';
    tone = 'text-danger-text';
    detail = sentences(outcome.error || 'The import failed', 'Nothing was imported for this file. See the job log, then try again.');
  }
  return (
    <li className="flex flex-col gap-1 border-b border-graphite-800 px-3 py-2 last:border-b-0 sm:flex-row sm:items-baseline sm:gap-3">
      <span className={`w-28 shrink-0 text-xs font-semibold ${tone}`}>{label}</span>
      <span className="min-w-0 flex-1">
        <span className="block truncate font-mono text-xs text-zinc-200" title={outcome.path}>{fileName(outcome.path)}</span>
        <span className="block text-xs text-muted">{detail}</span>
      </span>
      {link ? <span className="shrink-0 text-xs">{link}</span> : null}
    </li>
  );
}

export function SingletonImport({ path, disabled }: { path: string; disabled?: boolean }) {
  const [jobId, setJobId] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState('');
  const { job, error: pollError } = useJobPoll(jobId);
  const running = Boolean(jobId) && (!job || job.status === 'running');
  const result = (job && job.status !== 'running' ? job.result : null) as SingletonResult | null;

  const start = async () => {
    setStarting(true);
    setError('');
    try {
      const res = await startSingletonImport(path);
      if (!res.job_id) throw new Error('the server did not return a job id.');
      setJobId(res.job_id);
    } catch (err) {
      setError(sentences(`Could not start the singleton import: ${errorMessage(err)}`, 'Nothing was imported.'));
    } finally {
      setStarting(false);
    }
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <Button disabled={disabled || starting || running || !path} variant="contained" onClick={() => void start()}>
          {starting ? 'Starting…' : running ? 'Importing singletons…' : 'Import as singletons'}
        </Button>
      </div>
      {error ? <Alert severity="error">{error}</Alert> : null}
      {pollError && jobId ? (
        <Alert severity="warning">
          {sentences(`Could not read the singleton import job: ${pollError}`, 'It may still be running; check Jobs.')}
        </Alert>
      ) : null}
      <JobStatusCard job={job} />
      {result?.results ? (
        result.results.length ? (
          <section aria-label="Singleton import results" className="rounded border border-graphite-800 bg-graphite-950/30">
            <div className="border-b border-graphite-800 px-3 py-2 text-xs font-semibold text-muted">
              {result.files ?? result.results.length} file(s):{' '}
              {Object.entries(result.counts ?? {}).map(([k, v]) => `${v} ${k}`).join(', ')}
            </div>
            <ul className="m-0 list-none p-0">
              {result.results.map((r) => <SingletonOutcomeRow key={r.path} outcome={r} />)}
            </ul>
          </section>
        ) : (
          <Alert severity="info">No audio files were found at this path. Nothing was imported.</Alert>
        )
      ) : null}
    </div>
  );
}
