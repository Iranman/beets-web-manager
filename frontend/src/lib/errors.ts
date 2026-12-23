import { ENGINE_AUTH_MESSAGE, ENGINE_OFFLINE_MESSAGE, SESSION_EXPIRED_MESSAGE } from './api';

/** The thrown error's own text. Pass `fallback` for a non-Error throw that has
 * a better description than its string form. Use formatTransportErrorMessage
 * only where its fetch/timeout text rewriting is wanted. */
export function errorMessage(err: unknown, fallback?: string): string {
  if (err instanceof Error) return err.message;
  return fallback ?? String(err);
}

/** Joins sentences into one message, ending each with exactly one period.
 * Server text such as "Beets engine is unavailable." already ends in one, so
 * `${errorMessage(err)}. Next step` would print "..". */
export function sentences(...parts: string[]): string {
  return parts
    .map((part) => part.trim())
    .filter(Boolean)
    .map((part) => (/[.!?]$/.test(part) ? part : `${part}.`))
    .join(' ');
}

/** True when the API layer classified a failure as the Beets engine being down
 * (lib/api ApiError category, or api/client's isEngineOffline flag). */
export function isEngineOffline(err: unknown): boolean {
  const e = err as { category?: string; isEngineOffline?: boolean } | null;
  return e?.category === 'engine_offline' || e?.isEngineOffline === true;
}

/** A panel's error text, or '' when it only repeats the page-level engine
 * banner. Panels keep every other error. */
export function panelError(message: string, engineOffline: boolean): string {
  return engineOffline && message === ENGINE_OFFLINE_MESSAGE ? '' : message;
}

/** A failure's text only when the client wrote it (session, engine, network, timeout); '' for server or
 * exception text, which can carry paths or internals and stays in the logs (#890 QA F4). */
export function knownErrorText(err: unknown): string {
  const e = err as { isAuthError?: boolean; isEngineAuthError?: boolean; isTimeout?: boolean; isNetworkError?: boolean; category?: string } | null;
  if (e?.isAuthError || e?.category === 'auth') return SESSION_EXPIRED_MESSAGE;
  if (isEngineOffline(err)) return ENGINE_OFFLINE_MESSAGE;
  if (e?.isEngineAuthError || e?.category === 'engine_auth') return ENGINE_AUTH_MESSAGE;
  if (e?.isTimeout || e?.category === 'timeout') return 'Request timed out.';
  if (e?.isNetworkError || e?.category === 'network') return 'Could not reach Beets Web Manager.';
  return '';
}

/** "<what failed>: <known cause>", or just "<what failed>" when the cause is not one of ours. */
export function failedBecause(what: string, err: unknown): string {
  const cause = knownErrorText(err);
  return cause ? `${what}: ${cause}` : what;
}
