"""Structured state of one Find Music "Download All" batch (WB-01 T1.1).

Pure data model, stdlib only: the batch runner in ``acquisition_service``
publishes it as the batch job's ``state["batch"]`` and the active-batch API
presents it. One batch is one job id; every album row names its own child
download job and import job, so no counter is ever derived from another job.

Units are kept apart: ``albums`` (one row each), ``tracks`` (from the library
check of the selected release edition) and ``files`` (as the transfer reports
them). Album outcomes always reconcile: every row is counted exactly once in
``summary.albums`` and the counts add up to ``total``.
"""

from __future__ import annotations

import copy
import time
from typing import Any, Dict, Iterable, List, Optional

SCHEMA_VERSION = 1

#: Where a row is in the pipeline. ``pending`` before its child starts,
#: ``finished`` once it has an outcome that is not a library state.
STAGES = (
    "pending", "searching", "queued_at_peer", "transferring", "stalled", "validating",
    "awaiting_import_slot", "matching", "importing", "awaiting_review",
    "verified_in_library", "finished",
)
#: Terminal result of a row. ``imported`` means the album was read back from
#: the library after the import; a child job that merely succeeded is not
#: enough. ``transferred`` = files downloaded but not (yet) imported;
#: ``interrupted`` = the process stopped while the batch ran.
OUTCOMES = (
    "imported", "partial", "already_present", "transferred", "review",
    "skipped", "cancelled", "failed", "interrupted",
)
#: Outcomes a retry may start again; ``resume`` takes the rows that never ran
#: to the end. Rows already in the library are never downloaded twice.
RETRYABLE_OUTCOMES = ("failed", "partial", "cancelled", "interrupted", "transferred")
RESUMABLE_OUTCOMES = ("cancelled", "interrupted")
# Pre-start skips whose cause passes (#889 review): retry_failed may try them
# again; its fresh library check runs first. Every other skip is final.
TRANSIENT_SKIP_REASONS = ("already_downloading", "library_unavailable", "tracks_unreadable", "pending_review",
                          "staged_unimported", "lidarr_downloading", "lidarr_check_failed",
                          "coordination_check_failed")


def retry_eligible(outcome: Any, reason_code: Any, mode: str) -> bool:
    """Whether a row with this outcome is a candidate for a retry ``mode``."""
    if mode == "resume":
        return outcome in RESUMABLE_OUTCOMES
    return outcome in RETRYABLE_OUTCOMES or (outcome == "skipped" and reason_code in TRANSIENT_SKIP_REASONS)

_TRANSFER_FIELDS = ("files_total", "files_done", "bytes_total", "bytes_done", "speed_bps", "eta_seconds")


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return None if value is None or value == "" else int(value)
    except (TypeError, ValueError):
        return None


def new_item(index: int, entry: Dict[str, Any]) -> Dict[str, Any]:
    """One album row. ``entry`` carries the queue row identity and the exact
    child payload, so a retry repeats the same request."""
    tracks_before = _int_or_none(entry.get("local_track_count"))
    return {
        "index": index,
        "key": str(entry.get("key") or ""),
        "artist": str(entry.get("artist") or ""),
        "album": str(entry.get("album") or ""),
        "year": str(entry.get("year") or ""),
        "mbid": str(entry.get("mbid") or ""),
        "release_group_id": str(entry.get("release_group_id") or ""),
        "payload": copy.deepcopy(entry.get("payload") or {}),
        "child_job_id": "",
        "import_job_id": "",
        "stage": "pending",
        "stage_at": None,
        "outcome": None,
        "reason_code": "",
        "error": "",
        "wait_reason": "",
        "next_retry_at": None,
        "last_progress_at": None,
        "started_at": None,
        "finished_at": None,
        "child_seq": 0,
        "library_effect": "",
        "tracks": {
            "expected": _int_or_none(entry.get("expected_track_count")),
            "local_before": tracks_before,
            "local_after": None,
            "missing": [],
            "verified": False,
        },
        "transfer": {**{f: None for f in _TRANSFER_FIELDS}, "reliable": False},
        "library": {"album_id": 0, "verified": False, "check": "pending", "error": ""},
        "review": None,
    }


def new_batch(entries: Iterable[Dict[str, Any]], *, method: str, skipped: int = 0,
              retry_of: str = "", mode: str = "start") -> Dict[str, Any]:
    now = time.time()
    batch = {
        "schema": SCHEMA_VERSION,
        "method": method,
        "mode": mode,
        "retry_of": retry_of,
        "status": "running",
        "seq": 0,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "current_index": None,
        "skipped_before_start": int(skipped or 0),
        "items": [new_item(i, e) for i, e in enumerate(entries, 1)],
    }
    batch["summary"] = summarize(batch)
    return batch


def bump(batch: Dict[str, Any]) -> Dict[str, Any]:
    batch["seq"] = int(batch.get("seq") or 0) + 1
    batch["updated_at"] = time.time()
    batch["summary"] = summarize(batch)
    return batch


def set_stage(item: Dict[str, Any], stage: str, *, at: Optional[float] = None) -> None:
    if stage not in STAGES or item.get("stage") == stage:
        return
    now = at or time.time()
    item["stage"], item["stage_at"], item["last_progress_at"] = stage, now, now


def apply_child_state(item: Dict[str, Any], child_state: Dict[str, Any]) -> bool:
    """Fold the child job's ``state["acquisition"]`` into the row. Ignores
    an update older than the last one applied (out of order), and anything
    that would move a finished row back. True when the row changed."""
    report = (child_state or {}).get("acquisition")
    if not isinstance(report, dict) or item.get("outcome"):
        return False
    seq = _int_or_none(report.get("seq")) or 0
    if seq <= int(item.get("child_seq") or 0):
        return False
    item["child_seq"] = seq
    at = report.get("at") if isinstance(report.get("at"), (int, float)) else time.time()
    set_stage(item, str(report.get("stage") or ""), at=at)
    for key in ("wait_reason", "import_job_id"):
        if key in report:
            item[key] = str(report.get(key) or "")
    if "next_retry_at" in report:
        item["next_retry_at"] = report.get("next_retry_at")
    transfer = report.get("transfer")
    if isinstance(transfer, dict):
        before = {k: item["transfer"].get(k) for k in ("files_done", "bytes_done")}
        reliable = transfer.get("reliable") is True
        for key in _TRANSFER_FIELDS:
            value = _int_or_none(transfer.get(key))
            # Bytes, speed and ETA only when the provider vouches for them.
            if key in ("bytes_total", "bytes_done", "speed_bps", "eta_seconds") and not reliable:
                value = None
            item["transfer"][key] = value
        item["transfer"]["reliable"] = reliable
        for key in ("provider", "provider_state", "peer"):
            if key in transfer:
                item["transfer"][key] = str(transfer.get(key) or "")
        if isinstance(transfer.get("files"), list):
            item["transfer"]["files"] = transfer["files"][:100]
        if "files_failed" in transfer:
            item["transfer"]["files_failed"] = _int_or_none(transfer.get("files_failed"))
        if {k: item["transfer"].get(k) for k in ("files_done", "bytes_done")} != before:
            item["last_progress_at"] = at
    return True


#: Every reason code the acquisition backend emits (#889 review round 11):
#: a download job's ``state.error_code``, a Download All row's
#: ``reason_code``, a Search Lidarr refusal's ``reason_code`` and a retry
#: report line's ``reason``. Each has one plain sentence for the user: no
#: path, lock name, exception text or provider body (those stay in the job
#: log). A row that needs no reason has ``reason_code: ""``.
REASON_SENTENCES: Dict[str, str] = {
    "already_downloading": "This album is already being downloaded.",
    "lidarr_unavailable": "Lidarr could not return this album, so it was not searched.",
    "review_unavailable": ("The requested tracks need a decision in Review, but the Review entry could not be "
                           "created, so nothing was downloaded."),
    "review_unavailable_kept": ("The download needs a decision in Review, but the Review entry could not be "
                                "created. The downloaded file was left in staging; try again later."),
    "recovery_unreadable": ("The download's recovery record could not be read, so nothing was downloaded. "
                            "Try again shortly."),
    "already_complete": "This album is already complete in the library, so nothing was downloaded.",
    # Pre-acquisition coordination (ACQ-COORD PR2): someone already has or is getting it.
    "pending_review": ("This album is waiting for a decision in Review, so nothing was downloaded. "
                       "Decide it in Review first."),
    "staged_unimported": ("Files for this album are already downloaded and waiting in staging to be imported, "
                          "so nothing was downloaded again."),
    "lidarr_downloading": "Lidarr is already downloading this album, so Web Manager did not download it too.",
    "lidarr_has_files": ("Lidarr already has the wanted recordings on disk, but the library does not track them, "
                         "so nothing was downloaded. Add them with Tag+Import from disk."),
    "lidarr_check_failed": ("Lidarr did not answer whether it already has or is getting this album, so nothing "
                            "was downloaded. It is safe to try again: Download All retries it on its own, or "
                            "start it again once Lidarr answers."),
    "coordination_check_failed": ("The Review queue or staging could not be read to check for this album, so "
                                  "nothing was downloaded. Try again shortly."),
    "partly_present": ("Part of this album is now in the library, so nothing was downloaded. "
                       "Start the download again to fetch only the missing tracks."),
    "library_unavailable": "The library could not be read, so nothing was downloaded. Try again shortly.",
    "album_gone": "The album is no longer in the library, so nothing was downloaded.",
    "album_regrouped": "The album now belongs to a different MusicBrainz release group, so nothing was downloaded.",
    "group_conflict": ("More than one album in the library belongs to this release group, so nothing was "
                       "downloaded. Check the library before downloading again."),
    "tracks_unreadable": "The album's tracks could not be read, so nothing was downloaded. Try again shortly.",
    "items_gone": "The tracks chosen for replacement are no longer on this album, so nothing was downloaded.",
    "identity_unproven": ("The album's MusicBrainz release group could not be confirmed, so nothing was "
                          "downloaded."),
    "no_results": "No download source had a usable copy of this album.",
    # The search worked, but no Soulseek response holds the requested track(s).
    "no_peer_has_track": "No Soulseek result for this album had the requested track(s).",
    "no_track_results": "No download source had a usable copy of the missing track(s).",
    "tracks_partly_imported": "Some requested tracks were imported, but the others are still missing.",
    "provider_failed": "The download source failed. Try again later.",
    "verification_failed": "The downloaded files did not match this album, so they were not imported.",
    "import_failed": "The download finished, but importing it into the library did not.",
    "download_failed": "The download did not finish. The job log has the details.",
    "cancelled": "The download was cancelled.",
    "interrupted": "The download stopped when Web Manager restarted.",
    "not_imported": "The download finished, but the album did not reach the library.",
    "not_verified_in_library": "The album could not be read back from the library after the import.",
    "tracks_unverified": "The album's tracks could not be checked after the import.",
    "no_tracks_added": "The import added no tracks; the missing tracks are still missing.",
    # Not failures: why a row ended the way it did.
    "already_present": "This album is already complete in the library.",
    "nothing_to_add": "The album was already complete; the download added nothing.",
    "tracks_missing": "Some tracks were added, but the album is still missing tracks.",
    "staged_for_slot_gate": "Downloaded; the files wait for track verification before they are imported.",
    "queued_for_review": "The download is waiting in Review for a decision.",
    "batch_cancelled_before_start": "The batch was cancelled before this album started.",
    "child_outcome_unknown": ("The download's job record was lost, so whether it changed the library is "
                              "unknown. Check the library before retrying."),
    # Pre-start library checks (acq_retry_library_state reasons).
    "identity_missing": ("This album has no MusicBrainz release group to check the library with, so it was "
                         "not downloaded again."),
    "library_ambiguous": ("More than one album in the library belongs to this release group, so it was not "
                          "downloaded again. Check the library."),
    # Retry report only.
    "outcome_not_retried": "This album's result is not one this retry downloads again.",
}

#: The canonical list of those codes, for clients (the frontend's REASON map
#: has a drift test against it) and for the emitters' checks below.
ACQUISITION_REASON_CODES = tuple(REASON_SENTENCES)


def failure_reason(code: str) -> str:
    """The plain sentence for a failure code (the generic one for an unknown code)."""
    return REASON_SENTENCES.get(code) or REASON_SENTENCES["download_failed"]


def finish(item: Dict[str, Any], outcome: str, *, reason_code: str = "", error: str = "",
           stage: str = "finished") -> None:
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}")
    if reason_code and reason_code not in ACQUISITION_REASON_CODES:
        raise ValueError(f"unknown reason code {reason_code!r}")
    now = time.time()
    item["outcome"] = outcome
    item["reason_code"] = reason_code
    item["error"] = error[:500]
    item["wait_reason"] = "" if outcome != "transferred" else item.get("wait_reason", "")
    item["finished_at"] = now
    set_stage(item, stage, at=now)


def summarize(batch: Dict[str, Any]) -> Dict[str, Any]:
    items: List[Dict[str, Any]] = batch.get("items") or []
    albums: Dict[str, int] = {o: 0 for o in OUTCOMES}
    albums.update(pending=0, running=0)
    tracks = {"expected": 0, "local_before": 0, "local_after": 0, "added": 0, "missing": 0, "albums_verified": 0}
    files = {"total": 0, "done": 0, "albums_reporting": 0}
    for item in items:
        outcome = item.get("outcome")
        if outcome:
            albums[outcome] += 1
        elif item.get("stage") == "pending":
            albums["pending"] += 1
        else:
            albums["running"] += 1
        t = item.get("tracks") or {}
        if t.get("verified") and t.get("expected") is not None and t.get("local_after") is not None:
            tracks["albums_verified"] += 1
            tracks["expected"] += t["expected"]
            tracks["local_after"] += t["local_after"]
            tracks["local_before"] += t.get("local_before") or 0
            tracks["added"] += max(0, t["local_after"] - (t.get("local_before") or 0))
            tracks["missing"] += len(t.get("missing") or [])
        tr = item.get("transfer") or {}
        if tr.get("files_total") is not None:
            files["albums_reporting"] += 1
            files["total"] += tr["files_total"]
            files["done"] += tr.get("files_done") or 0
    albums["total"] = len(items)
    return {"albums": albums, "tracks": tracks, "files": files}


def reconciles(batch: Dict[str, Any]) -> bool:
    """Every row counted once, and each verified album's tracks add up."""
    albums = summarize(batch)["albums"]
    if sum(v for k, v in albums.items() if k != "total") != albums["total"]:
        return False
    for item in batch.get("items") or []:
        t = item.get("tracks") or {}
        if t.get("verified") and t.get("expected") is not None:
            if (t.get("local_after") or 0) + len(t.get("missing") or []) != t["expected"]:
                return False
    return True


def present(batch: Dict[str, Any], *, job_id: str, job_status: str) -> Dict[str, Any]:
    """The batch as the API returns it, bound to ``job_id``. A batch whose job
    is no longer running but whose rows never finished was interrupted: those
    rows are reported as ``interrupted``, never as still running."""
    out = copy.deepcopy(batch)
    out["batch_id"] = job_id
    out["job_status"] = job_status
    if job_status != "running":
        for item in out.get("items") or []:
            if not item.get("outcome"):
                item["outcome"] = "interrupted"
                item["reason_code"] = item.get("reason_code") or "interrupted"
                item["error"] = item.get("error") or failure_reason("interrupted")
        if out.get("status") == "running":
            out["status"] = "interrupted"
        out["current_index"] = None
    for item in out.get("items") or []:
        item.pop("payload", None)  # the request is internal; retry reads it server-side
    out["summary"] = summarize(out)
    return out
