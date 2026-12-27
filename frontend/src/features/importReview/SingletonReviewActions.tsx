// Review actions for a row that a singleton import (beet import -s) queued:
// confirm the file's Recording ID and import it as a loose track, or, when the
// recording is on an album already in the library, add it to that album.
import Alert from '@mui/material/Alert';
import Button from '@mui/material/Button';
import TextField from '@mui/material/TextField';
import { useState } from 'react';
import { importWithId, startSingletonImport } from '../../api/client';
import type { ReviewEvidence } from '../../api/types';
import { JobStatusCard } from '../../components/JobStatusCard';
import { errorMessage, sentences } from '../../lib/errors';
import { useJobPoll } from '../../lib/hooks';
import { SingletonOutcomeRow, type SingletonOutcome } from '../intake/SingletonImport';

type Singleton = NonNullable<ReviewEvidence['singleton']>;

export function SingletonReviewActions({ singleton, onFinished }: { singleton: Singleton; onFinished?: () => void }) {
  const [recordingId, setRecordingId] = useState(
    singleton.mb_trackid || String(singleton.identity?.mb_recording_id_candidate || ''),
  );
  const [jobId, setJobId] = useState<string | null>(null);
  const [kind, setKind] = useState<'singleton' | 'attach' | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState('');
  const { job } = useJobPoll(jobId);
  const running = Boolean(jobId) && (!job || job.status === 'running');
  const finished = Boolean(job && job.status !== 'running');
  const outcome = kind === 'singleton' && finished
    ? ((job?.result as { results?: SingletonOutcome[] } | undefined)?.results ?? [])[0]
    : undefined;

  const run = async (next: 'singleton' | 'attach') => {
    setStarting(true);
    setError('');
    try {
      const res = next === 'attach' && singleton.attach
        ? await importWithId({ ...singleton.attach, queue_review: true })
        : await startSingletonImport(singleton.source_file, recordingId.trim());
      if (!res.job_id) throw new Error('the server did not return a job id');
      setKind(next);
      setJobId(res.job_id);
    } catch (err) {
      const what = next === 'attach' ? 'add this track to the album' : 'import this track';
      setError(sentences(`Could not ${what}: ${errorMessage(err)}`, 'Nothing was imported; the row stays in Review.'));
    } finally {
      setStarting(false);
    }
  };

  const busy = starting || running;
  return (
    <section aria-label="Singleton track" className="space-y-3 rounded border border-graphite-700 bg-graphite-950/30 p-3">
      <div className="text-sm text-graphite-100">
        Loose track from a singleton import: <span className="font-mono text-xs">{singleton.source_file}</span>
      </div>
      {singleton.attach ? (
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs text-muted">This recording is on an album already in your library.</span>
          <Button disabled={busy} size="small" variant="contained" onClick={() => void run('attach')}>
            Add to existing album
          </Button>
        </div>
      ) : (
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <TextField
            label="MusicBrainz Recording ID"
            size="small"
            value={recordingId}
            onChange={(event) => setRecordingId(event.target.value)}
            helperText="Confirm the recording this file is. It is imported as a loose track by your Beets singleton path."
            slotProps={{ input: { style: { fontFamily: 'monospace', fontSize: '0.82rem' } } }}
          />
          <Button disabled={busy || !recordingId.trim()} size="small" variant="contained" onClick={() => void run('singleton')}>
            Confirm and import as singleton
          </Button>
        </div>
      )}
      {error ? <Alert severity="error">{error}</Alert> : null}
      <JobStatusCard job={job} />
      {outcome ? <ul className="m-0 list-none p-0"><SingletonOutcomeRow outcome={outcome} /></ul> : null}
      {finished && onFinished ? (
        <Button size="small" variant="text" onClick={onFinished}>Refresh Review</Button>
      ) : null}
    </section>
  );
}
