// Acquisition reason codes and download outcomes, shared by Find Music and the job feed.

/** Plain words for every reason code, copied from backend/acquisition_batch.py REASON_SENTENCES (#889 round 11).
 * The backend's own sentence (row.error, state.error_summary) is preferred; this map is the fallback.
 * tests/test_frontend_reason_codes.py fails when the two drift: one entry per line, same code, same words. */
export const REASON: Record<string, string> = {
  already_downloading: "This album is already being downloaded.",
  lidarr_unavailable: "Lidarr could not return this album, so it was not searched.",
  review_unavailable: "The requested tracks need a decision in Review, but the Review entry could not be created, so nothing was downloaded.",
  review_unavailable_kept: "The download needs a decision in Review, but the Review entry could not be created. The downloaded file was left in staging; try again later.",
  recovery_unreadable: "The download's recovery record could not be read, so nothing was downloaded. Try again shortly.",
  already_complete: "This album is already complete in the library, so nothing was downloaded.",
  pending_review: "This album is waiting for a decision in Review, so nothing was downloaded. Decide it in Review first.",
  staged_unimported: "Files for this album are already downloaded and waiting in staging to be imported, so nothing was downloaded again.",
  lidarr_downloading: "Lidarr is already downloading this album, so Web Manager did not download it too.",
  lidarr_has_files: "Lidarr already has the wanted recordings on disk, but the library does not track them, so nothing was downloaded. Add them with Tag+Import from disk.",
  lidarr_check_failed: "Lidarr did not answer whether it already has or is getting this album, so nothing was downloaded. It is safe to try again: Download All retries it on its own, or start it again once Lidarr answers.",
  coordination_check_failed: "The Review queue or staging could not be read to check for this album, so nothing was downloaded. Try again shortly.",
  partly_present: "Part of this album is now in the library, so nothing was downloaded. Start the download again to fetch only the missing tracks.",
  library_unavailable: "The library could not be read, so nothing was downloaded. Try again shortly.",
  album_gone: "The album is no longer in the library, so nothing was downloaded.",
  album_regrouped: "The album now belongs to a different MusicBrainz release group, so nothing was downloaded.",
  group_conflict: "More than one album in the library belongs to this release group, so nothing was downloaded. Check the library before downloading again.",
  tracks_unreadable: "The album's tracks could not be read, so nothing was downloaded. Try again shortly.",
  items_gone: "The tracks chosen for replacement are no longer on this album, so nothing was downloaded.",
  identity_unproven: "The album's MusicBrainz release group could not be confirmed, so nothing was downloaded.",
  no_results: "No download source had a usable copy of this album.",
  no_peer_has_track: "No Soulseek result for this album had the requested track(s).",
  no_track_results: "No download source had a usable copy of the missing track(s).",
  tracks_partly_imported: "Some requested tracks were imported, but the others are still missing.",
  provider_failed: "The download source failed. Try again later.",
  verification_failed: "The downloaded files did not match this album, so they were not imported.",
  import_failed: "The download finished, but importing it into the library did not.",
  download_failed: "The download did not finish. The job log has the details.",
  cancelled: "The download was cancelled.",
  interrupted: "The download stopped when Web Manager restarted.",
  not_imported: "The download finished, but the album did not reach the library.",
  not_verified_in_library: "The album could not be read back from the library after the import.",
  tracks_unverified: "The album's tracks could not be checked after the import.",
  no_tracks_added: "The import added no tracks; the missing tracks are still missing.",
  already_present: "This album is already complete in the library.",
  nothing_to_add: "The album was already complete; the download added nothing.",
  tracks_missing: "Some tracks were added, but the album is still missing tracks.",
  staged_for_slot_gate: "Downloaded; the files wait for track verification before they are imported.",
  queued_for_review: "The download is waiting in Review for a decision.",
  batch_cancelled_before_start: "The batch was cancelled before this album started.",
  child_outcome_unknown: "The download's job record was lost, so whether it changed the library is unknown. Check the library before retrying.",
  identity_missing: "This album has no MusicBrainz release group to check the library with, so it was not downloaded again.",
  library_ambiguous: "More than one album in the library belongs to this release group, so it was not downloaded again. Check the library.",
  outcome_not_retried: "This album's result is not one this retry downloads again.",
};

/** Codes older builds wrote into persisted batches (previous_batch / last_job); no longer emitted. */
const LEGACY_REASON: Record<string, string> = {
  child_failed: REASON.download_failed,
  no_result: REASON.download_failed,
  not_in_library: REASON.not_imported,
  batch_stopped: REASON.interrupted,
  library_album_only: REASON.tracks_unreadable,
};

/** A failure with no code, or a code this build does not know: never the raw error text. */
export const GENERIC_FAILURE = REASON.download_failed;

/** The plain sentence for a code this build knows, else ''. */
export function knownReason(code?: string) {
  return (code && (REASON[code] ?? LEGACY_REASON[code])) || '';
}

/** The plain sentence for a code, else the generic failure sentence. */
export function reasonSentence(code?: string) {
  return knownReason(code) || GENERIC_FAILURE;
}

/** Every sentence the backend sends as a failure text: the reason sentences and job_engine's restart summary. */
const KNOWN_SENTENCES = new Set([...Object.values(REASON), 'This job stopped when Web Manager restarted.']);

const escapeRe = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** The missing-track sentences backend download_failure_summary builds from fixed text, counts, requested
 * titles and source labels: one pattern per template, never free text. */
const TRACK_DETAIL_SENTENCE = new RegExp('^(?:'
  + String.raw`(?:None of the \d+ Soulseek results|No Soulseek result) for this album had '.+'(?: and \d+ more)?\.`
  + String.raw`|The downloaded files did not match '.+'(?: and \d+ more)?, so they were not imported\.`
  + String.raw`|No download source had a usable copy of '.+'(?: and \d+ more)?\.(?: \d+ Soulseek cop(?:y|ies) failed\.)?`
  + String.raw`|\d+ of \d+ requested tracks (?:was|were) imported; (?:'.+'(?: and \d+ more)? (?:is|are)|the rest are) still missing\.`
  + String.raw`(?: The downloaded copy did not match, so it was not imported\.)?`
  + `|${escapeRe(REASON.no_peer_has_track)}|${escapeRe(REASON.no_track_results)})`
  + String.raw`(?: Fallback sources \([A-Za-z, ]+\) are off for this download, so they were not tried\.`
  + String.raw`| Fallback sources are off for this download\.| No fallback source is available\.`
  + String.raw`| [A-Za-z]+(?:, [A-Za-z]+)* (?:was|were) also tried\.)?$`);

/** `text` when it is one of the backend's known sentences, else '' (#890 QA F9: codes and known sentences, not free text). */
export function knownSentence(text: string) {
  const trimmed = text.trim();
  return KNOWN_SENTENCES.has(trimmed) || TRACK_DETAIL_SENTENCE.test(trimmed) ? trimmed : '';
}

/** The download outcomes the backend stamps on a single download's result (#889 round 13). */
const DOWNLOAD_OUTCOMES = ['imported', 'already_complete', 'review', 'staged', 'not_imported', 'failed'];

/** A result's explicit `outcome`, or '' when it has none this build knows. Works on the full result and on
 * the job list's result_summary scalars (strings are kept there). */
export function explicitOutcome(result?: Record<string, unknown> | null) {
  return typeof result?.outcome === 'string' && DOWNLOAD_OUTCOMES.includes(result.outcome) ? result.outcome : '';
}

/** A single download result's outcome; a legacy result without one is read from its flags. */
export function downloadOutcome(result?: Record<string, unknown> | null) {
  const explicit = explicitOutcome(result);
  if (explicit) return explicit;
  if (result?.ok === false) return 'failed';
  if (result?.queued_for_review === true) return 'review';
  if (result?.already_complete === true) return 'already_complete';
  if (result?.staged_for_slot_gate === true) return 'staged';
  return result?.imported === false ? 'not_imported' : 'imported';
}
