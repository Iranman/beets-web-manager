"""Finish engine-backed transactions a restart left Running (ARCH-004).

An Apply records ``status: Running`` and its engine request BEFORE calling
the engine, with the transaction id as the engine Idempotency-Key. If the
Web Manager stops before recording the outcome, the transaction stays
Running. This sweep resolves it from engine evidence and NEVER replays the
mutation:

* engine says applied/succeeded  -> the family's ``finish_*`` verification
  runs against live Beets and records Completed (or Recovery Required);
* engine says it compensated/failed -> Failed (the engine restored state);
* engine is still running          -> left Running, checked again later;
* no engine record at all          -> for manifest-backed ops the manifest
  is written before any change, so "no manifest" proves nothing changed:
  Failed. For registry-backed ops (replacement, reviewed cleanup, whose
  in-memory registry a Beets restart loses) completion cannot be proven:
  Recovery Required -- unless the family recorded the full before-state
  (album relocation): live state equal to it proves nothing changed (Failed).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from backend.beets_adapter import BeetsAdapter, BeetsError, BeetsNotFoundError, beets_adapter
from backend.transaction_engine import TransactionStore

log = logging.getLogger("app.transaction_recovery")


def _families() -> Dict[str, Dict[str, Any]]:
    import backend.album_row_merge as album_row_merge
    import backend.composite_workflows as composite_workflows
    import backend.duplicate_cleanup as duplicate_cleanup
    import backend.untracked_recovery_service as untracked
    return {
        composite_workflows.ITEM_FILE_REPLACEMENT_FAMILY: {
            "kind": "registry", "finish": composite_workflows.finish_track_replacement},
        composite_workflows.TRACK_QUARANTINE_FAMILY: {
            "kind": "registry", "finish": composite_workflows.finish_track_quarantine},
        composite_workflows.ALBUM_CLEANUP_FAMILY: {
            "kind": "registry", "finish": composite_workflows.finish_album_cleanup},
        composite_workflows.ALBUM_ART_REPLACE_FAMILY: {
            "kind": "registry", "finish": composite_workflows.finish_album_art_replace},
        composite_workflows.ALBUM_RELOCATION_FAMILY: {
            "kind": "registry", "finish": composite_workflows.finish_album_relocation,
            "unchanged": composite_workflows.album_relocation_unchanged,
            "advice": composite_workflows.RELOCATION_UNKNOWN_ADVICE},
        duplicate_cleanup.REVIEWED_CLEANUP_FAMILY: {
            "kind": "registry", "finish": duplicate_cleanup.finish_reviewed_cleanup},
        album_row_merge.ALBUM_ROW_MERGE_FAMILY: {
            "kind": "manifest", "finish": album_row_merge.finish_album_row_merge,
            "record": lambda ad, op, meta: ad.get_album_row_merge(album_row_merge.merge_id_for(op))},
        untracked.ATTACH_FAMILY: {
            "kind": "manifest", "finish": untracked.finish_recovery,
            "record": lambda ad, op, meta: ad.get_untracked_record(untracked.record_id_for("attach", op))},
        untracked.ATTACH_ALBUM_FAMILY: {
            "kind": "manifest", "finish": untracked.finish_recovery,
            "record": lambda ad, op, meta: ad.get_untracked_record(untracked.record_id_for("attach_album", op))},
        untracked.QUARANTINE_FAMILY: {
            "kind": "manifest", "finish": untracked.finish_recovery,
            "record": lambda ad, op, meta: ad.get_untracked_record(untracked.record_id_for("quarantine", op))},
    }


def _registry_status(ad: BeetsAdapter, op: str) -> Optional[Dict[str, Any]]:
    try:
        return ad.get_operation(op)
    except BeetsNotFoundError:
        return None


def resolve_transaction(tx: Dict[str, Any], *, adapter: Optional[BeetsAdapter] = None,
                        store: Optional[TransactionStore] = None,
                        before: Optional[float] = None) -> Dict[str, Any]:
    """Resolve one Running engine-backed transaction from engine evidence.

    ``before`` is the process start when called from the restart sweep: a
    rollback request recorded at or after it may still be live in this
    process and is left alone. Without it (a direct recovery check), an
    outcome-less rollback request is treated as interrupted."""
    from backend.composite_workflows import _get_store
    ad = adapter or beets_adapter
    st = _get_store(store)
    op = tx["id"]
    meta = tx.get("metadata") or {}
    # An in-flight rollback has no engine_request to recover from, and it is
    # checked BEFORE the family dispatch: a registered engine family's apply
    # evidence must never re-finish a rollback as Completed (C4). A request
    # without an outcome means some part of the restore may already have run.
    rollback_req = (meta.get("rollback_request") or {})
    if (tx.get("status") == "Running" and isinstance(rollback_req, dict) and rollback_req
            and not rollback_req.get("outcome")):
        started = rollback_req.get("started_at") or rollback_req.get("requested_at") or 0
        if before is not None and started and started >= before:
            return {"operation_id": op, "action": "still_running"}
        st.update(op, status="Recovery Required",
                  append_logs=["Recovered after restart: a rollback was in progress; "
                               "whether it changed the library cannot be proven; "
                               "check the library before retrying."])
        return {"operation_id": op, "action": "recovery_required_interrupted_rollback"}
    fam = _families().get(meta.get("mutation_family"))
    if fam is None or tx.get("status") != "Running":
        return {"operation_id": op, "action": "skipped"}
    if "engine_request" not in meta:
        # Running was never followed by an engine request: nothing was sent.
        st.update(op, status="Failed", append_logs=["Recovered after restart: the engine was never called."])
        return {"operation_id": op, "action": "failed_never_sent"}

    def mark(status: str, note: str) -> Dict[str, Any]:
        if status == "Recovery Required" and fam.get("advice"):
            note = f"{note}. {fam['advice']}"  # #328 F2
        st.update(op, status=status, append_logs=[f"Recovered after restart: {note}"])
        return {"operation_id": op, "action": status, "note": note}

    def finish(result: Dict[str, Any]) -> Dict[str, Any]:
        # #328 F9: the transaction's own log says the sweep completed it.
        st.update(op, append_logs=["Recovered after restart: the engine finished this operation; recording its result."])
        out = fam["finish"](op, {"result": result}, adapter=ad, store=st)
        return {"operation_id": op, "action": "finished", "status": out.get("status")}

    if fam["kind"] == "manifest":
        try:
            record = fam["record"](ad, op, meta)
        except BeetsNotFoundError:
            record = None
        if record is None:
            reg = _registry_status(ad, op)
            if reg and reg.get("status") == "running":
                return {"operation_id": op, "action": "still_running"}
            return mark("Failed", "the engine has no record of this operation; nothing was changed")
        status = record.get("status")
        if status == "applied":
            return finish(record.get("result") or {})
        if status == "compensated":
            return mark("Failed", "the engine restored the library after a failure")
        if status == "applying":
            reg = _registry_status(ad, op)
            if reg and reg.get("status") == "running":
                return {"operation_id": op, "action": "still_running"}
        return mark("Recovery Required", f"engine record is {status!r}; completion cannot be proven")

    reg = _registry_status(ad, op)
    if fam.get("unchanged") and (reg is None or reg.get("status") not in ("running", "succeeded")):
        # The plan recorded every path: live state equal to it proves nothing moved.
        if fam["unchanged"](ad, meta):
            return mark("Failed", "the library is exactly as planned; nothing was changed")
        return mark("Recovery Required", "the library differs from the plan and the engine reports no success")
    if reg is None:
        return mark("Recovery Required", "the engine has no record (Beets restarted?); completion cannot be proven")
    if reg.get("status") == "running":
        return {"operation_id": op, "action": "still_running"}
    if reg.get("status") == "succeeded":
        return finish(reg.get("result") or {})
    return mark("Failed", f"the engine reports {reg.get('status')!r} ({reg.get('error_code') or 'no code'})")


def _interrupted_apply(st: TransactionStore, op: str) -> Dict[str, Any]:
    """A claimed composite apply (``_claim_apply``) records no engine evidence,
    so a restart that left it Running cannot tell whether Beets wrote it."""
    tx = st.transition(op, "Running", "Recovery Required", append_logs=[
        "Recovered after restart: the apply was interrupted; check the library; this transaction "
        "cannot be rolled back or re-applied — re-plan if needed."])
    return {"operation_id": op, "action": "Recovery Required" if tx else "skipped"}


def _orphaned(st: TransactionStore, tx: Dict[str, Any]) -> Dict[str, Any]:
    """A Running transaction that recorded an engine operation id but has no
    registry family (a library sync) and that a previous process left behind
    (#326 F2, #344 b): never left Running nor called Failed; the log says why."""
    from backend.composite_workflows import MBSYNC_LIBRARY_FAMILY
    meta = tx.get("metadata") or {}
    if meta.get("mutation_family") == MBSYNC_LIBRARY_FAMILY:
        note = (f"Recovered after restart: Beets may still be syncing; see Beets operation "
                f"{meta['engine_operation_id']} (cancel it from this transaction). Albums it synced keep "
                "their changes; the change log above stops where Web Manager last heard from Beets.")
    else:
        note = ("Recovered after restart: the process stopped while this transaction was running, so "
                "whether it changed the library cannot be proven; check the library before retrying.")
    out = st.transition(tx["id"], "Running", "Recovery Required", append_logs=[note])
    return {"operation_id": tx["id"], "action": "Recovery Required" if out else "skipped", "note": note}


def _unknown_family(st: TransactionStore, tx: Dict[str, Any]) -> Dict[str, Any]:
    """#266 item 3 (ARCH-023): a Running transaction of a mutation family this
    version cannot resolve (removed, or never claimed with evidence) that a
    previous process left behind. It is never replayed; Recovery Required
    lets the operator see it and clear it after checking the library.

    #794: also reached by legacy recover-import records (``source ==
    "recover_upload_singleton"``) written Running before #789 tagged them with
    ``mutation_family="recover_import_v1"``; those have no family, so the note
    falls back to the ``source`` label."""
    meta = tx.get("metadata") or {}
    label = meta.get("mutation_family") or tx.get("source") or "unknown"
    note = (f"Recovered after restart: this {label!r} transaction was left Running by "
            "an earlier process, and this version cannot tell from engine evidence whether it changed the "
            "library. Nothing was replayed; check the library and re-plan if needed.")
    out = st.transition(tx["id"], "Running", "Recovery Required", append_logs=[note])
    return {"operation_id": tx["id"], "action": "Recovery Required" if out else "skipped", "note": note}


def _list_all_by_status(st: TransactionStore, status: str) -> List[Dict[str, Any]]:
    """Page through every transaction in ``status`` (#794). ``TransactionStore.list``
    caps a page at 500, so a single call silently misses the 501st+ record of a
    large backlog; loop by offset until the reported total is covered so the sweep
    resolves ALL Running transactions regardless of count. De-duped by id so a
    concurrent write shifting the mtime-ordered page can't drop or double a record.
    """
    seen: Dict[str, Dict[str, Any]] = {}
    offset = 0
    while True:
        page, total = st.list(status=status, limit=500, offset=offset)
        if not page:
            break
        for row in page:
            seen[row.get("id")] = row
        offset += len(page)
        if offset >= total:
            break
    return list(seen.values())


def _release_unstarted_consolidations(st: TransactionStore, before: Optional[float]) -> List[Dict[str, Any]]:
    """An artist consolidation approved but stopped before its first step
    (the process died between Approved and Running) goes back to Preview,
    so a later preview can supersede it instead of finding it in flight.
    Only records last written before ``before`` (the process start)."""
    out = []
    for row in _list_all_by_status(st, "Approved"):
        if before is not None and (row.get("updated_at") or 0) >= before:
            continue
        try:
            meta = st.get(row["id"]).get("metadata") or {}
        except KeyError:
            continue
        if meta.get("mutation_family") != "artist_consolidation_v1" or meta.get("done") or meta.get("mutation_started"):
            continue
        done = st.transition(row["id"], "Approved", "Preview", metadata={"batch_state": {}}, append_logs=[
            "Recovered after restart: the apply stopped before any file moved; back to Preview."])
        out.append({"operation_id": row["id"], "action": "Preview" if done else "skipped"})
    return out


def sweep(*, adapter: Optional[BeetsAdapter] = None, store: Optional[TransactionStore] = None,
          before: Optional[float] = None) -> List[Dict[str, Any]]:
    """``before``: claimed composite applies last written before this time
    (the process start) are interrupted ones; later ones may still be live."""
    from backend.composite_workflows import _get_store
    st = _get_store(store)
    families = _families()
    results = []
    rows = _list_all_by_status(st, "Running")
    for tx in rows:
        meta = tx.get("metadata") or {}
        # Folder cleanup's engine rollback is resumable: it records every
        # applied step and its wrapper accepts Running with an outcome-less
        # rollback_request. Leave that record Running so the operator can
        # retry it; the generic "interrupted apply" rule below would close
        # the only path that can finish the restore (#486 C4).
        folder_rollback = (meta.get("mutation_family") == "folder_cleanup_v1"
                           and isinstance(meta.get("rollback_request"), dict)
                           and meta.get("rollback_request")
                           and not meta["rollback_request"].get("outcome"))
        if folder_rollback and before is not None and (tx.get("updated_at") or 0) < before:
            results.append({"operation_id": tx["id"], "action": "rollback_resumable"})
            continue
        if (meta.get("mutation_family") not in families and before is not None
                and (tx.get("updated_at") or 0) < before):
            # Only with evidence (QA #306 N1): a claimed composite apply, or a
            # library sync whose Beets operation id was recorded. A job's
            # wrapper follows its job (job_engine marks it recovery_required;
            # update_from_job maps that to Recovery Required, #344 a/b).
            if meta.get("mutation_family") == "artist_consolidation_v1":
                # Its steps are journaled one by one with per-step idempotency
                # keys: re-applying resumes, rolling back undoes what landed.
                note = ("Recovered after restart: the rollback was interrupted between steps; roll it back "
                        "again to finish (applying it again is refused)."
                        if meta.get("rollback_started") else
                        "Recovered after restart: the consolidation was interrupted between steps; apply it again "
                        "to resume from the recorded steps, or roll it back.")
                out = st.transition(tx["id"], "Running", "Recovery Required", append_logs=[note])
                results.append({"operation_id": tx["id"], "action": "Recovery Required" if out else "skipped"})
            elif meta.get("engine_operation_id") and meta.get("mutation_family"):
                results.append(_orphaned(st, tx))
            elif ((meta.get("engine_result") or {}).get("mutation_started") or meta.get("mutation_started")
                  or meta.get("filesystem_mutated") or meta.get("mutation_family") == "folder_cleanup_v1"):
                # Folder cleanup (Clean All) and import-review cleanup are claimed
                # Running and record each step as it lands; a crash between steps
                # left them Running for good (failure-injection matrix).
                results.append(_interrupted_apply(st, tx["id"]))
            elif meta.get("mutation_family"):
                results.append(_unknown_family(st, tx))
            elif tx.get("source") == "recover_upload_singleton":
                # #794: a legacy Recover My Uploads singleton import written
                # Running BEFORE #789 tagged it mutation_family="recover_import_v1".
                # It has no family, so the family branches above skip it and it
                # stays Running forever. Recognize it by its stable source and
                # route it through the SAME never-replayed / never-auto-rolled-back
                # path (Recovery Required only). Scoped to recover records; a
                # non-recover untagged Running record is still left untouched.
                results.append(_unknown_family(st, tx))
        elif meta.get("mutation_family") in families:
            try:
                results.append(resolve_transaction(st.get(tx["id"]), adapter=adapter, store=st,
                                                   before=before))
            except BeetsError as exc:
                results.append({"operation_id": tx["id"], "action": "engine_unavailable", "error": exc.error_code})
    if before is not None:
        results.extend(_interrupted_relocation_rollbacks(st, before))
    results += _release_unstarted_consolidations(st, before)
    return results


def _interrupted_relocation_rollbacks(st: TransactionStore, before: float) -> List[Dict[str, Any]]:
    """An album move rollback that recorded its request but no outcome before
    this process started was cut off mid-call: some tracks may be back.
    Never left Completed/Failed; the operator retries (Beets resumes) or checks."""
    from backend.composite_workflows import ALBUM_RELOCATION_FAMILY
    out = []
    for status in ("Completed", "Failed"):
        rows = _list_all_by_status(st, status)
        for tx in rows:
            meta = tx.get("metadata") or {}
            req = meta.get("rollback_request")
            if (meta.get("mutation_family") == ALBUM_RELOCATION_FAMILY and req and not req.get("outcome")
                    and (tx.get("updated_at") or 0) < before
                    and st.transition(tx["id"], status, "Recovery Required", append_logs=[
                        "Recovered after restart: a rollback was interrupted; some tracks may already be back. "
                        "Retry the rollback (Beets resumes from the recorded paths) or check the album's files."])):
                out.append({"operation_id": tx["id"], "action": "Recovery Required", "note": "rollback interrupted"})
    return out


def start_background_sweep(*, attempts: int = 20, interval: float = 30.0,
                           sleep: Callable[[float], None] = time.sleep) -> threading.Thread:
    """Run the sweep at startup, retrying while the engine is unavailable or
    an engine operation is still running."""
    started = time.time()

    def run():
        for _ in range(attempts):
            try:
                results = sweep(before=started)
            except Exception:
                log.exception("transaction recovery sweep failed")
                results = [{"action": "engine_unavailable"}]
            for r in results:
                if r.get("action") not in ("skipped", "still_running", "engine_unavailable"):
                    log.warning("Recovered transaction %s: %s", r.get("operation_id"), r)
            if not any(r.get("action") in ("still_running", "engine_unavailable") for r in results):
                return
            sleep(interval)

    thread = threading.Thread(target=run, daemon=True, name="transaction-recovery")
    thread.start()
    return thread
