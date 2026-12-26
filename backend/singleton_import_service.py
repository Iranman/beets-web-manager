"""Singleton import: ``beet import -s`` through the embedded Beets importer.

Each audio file is identified, checked and imported on its own, as Beets does
in singleton mode, and each import is its own audited, reversible transaction
(``recover_import_v1``: the one copy Beets placed under MUSIC_ROOT and the one
item row it added; ``transaction_engine.rollback_recover_import`` undoes it).

Per file, in order (nothing is written until step 4):

1. Identity: Web Manager's canonical AcoustID gate
   (``acoustid_service._audio_identity_decision``) against the file's own tags
   (and its embedded or the caller's Recording ID). Anything but ``accept`` goes
   to the Review queue. AI is never consulted.
2. Duplicate: a library item already carrying that Recording ID is reported as
   a duplicate and nothing is imported.
3. Album membership: when the recording is on a Release Group the library
   already holds as an album, the file is never imported as a loose track (no
   duplicate album, no orphan copy): it goes to Review as a missing-track row
   naming that album, which the existing Import-with-ID confirm attaches.
4. Import: Beets' importer in singleton mode, pinned to the Recording
   (``--search-id``), copy (Beets' default; the source is left in place), quiet
   fallback skip. Beets places the file with the user's own ``paths: singleton:``
   template (Beets' default ``Non-Album/$artist/$title``) and writes its
   MusicBrainz track metadata (recording, artist IDs). A file Beets does not
   match strongly is skipped and goes to Review.

The human-confirmed path (``human_confirmed=True`` with an explicit Recording
ID) lets the plugin accept the pinned recording when the AcoustID lookup
confirmed exactly that recording for the file (plugin 1.31.0).
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.app_runtime import AUDIO_EXT, MUSIC_ROOT, _path_is_under, _s, transactions

#: The persisted workflow label on each singleton import transaction.
SINGLETON_WORKFLOW = "singleton_import"
#: Literal mirror of transaction_engine.RECOVER_IMPORT_FAMILY (a persisted wire value).
_FAMILY = "recover_import_v1"
_TOKEN_FIELD = "webmanager_recover_token"


def audio_files(path: str) -> List[str]:
    """The audio files a singleton import of ``path`` covers: the file itself,
    or every audio file below the folder. Symlinks are never followed."""
    p = Path(path)
    if p.is_symlink():
        return []
    if p.is_file():
        return [str(p)] if p.suffix.lower() in AUDIO_EXT else []
    out: List[str] = []
    for root, dirs, names in os.walk(p):
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(root, d)))
        for name in sorted(names):
            fp = os.path.join(root, name)
            if Path(name).suffix.lower() in AUDIO_EXT and not os.path.islink(fp):
                out.append(fp)
    return out


def _file_tags(path: str) -> Dict[str, str]:
    """The tags Beets itself reads for the import (its ``mediafile`` reader,
    which also covers WAV/AIFF ID3 tags mutagen's easy interface skips)."""
    try:
        import mediafile
        mf = mediafile.MediaFile(path)
    except Exception:  # noqa: BLE001 -- unreadable: fall back to mutagen
        return {}
    return {"artist": _s(mf.artist), "title": _s(mf.title), "mb_trackid": _s(mf.mb_trackid)}


def identify(path: str, *, mb_trackid: str = "") -> Dict[str, Any]:
    """Read-only identity of one file: the canonical AcoustID decision, the
    accepted Recording ID (empty unless accepted) and the Release Groups
    AcoustID links that recording to."""
    from backend.acoustid_service import _acoustid_lookup_cached, _audio_identity_decision, _read_file_media_tags

    tags = _file_tags(path) or _read_file_media_tags(path) or {}
    expected = _s(mb_trackid or tags.get("mb_trackid")).strip().lower()
    decision = _audio_identity_decision(path, expected_artist=_s(tags.get("artist")),
                                        expected_title=_s(tags.get("title")), expected_mb_trackid=expected)
    rid = _s(decision.get("mb_recording_id_candidate")).strip().lower() if decision.get("final_action") == "accept" else ""
    rgids: List[str] = []
    if rid:
        try:
            hits = _acoustid_lookup_cached(path) or []
        except Exception:
            hits = []
        for h in hits:
            if _s(h.get("mb_trackid")).strip().lower() == rid:
                for rg in h.get("mb_releasegroupids") or [h.get("mb_releasegroupid")]:
                    rg = _s(rg).strip().lower()
                    if rg and rg not in rgids:
                        rgids.append(rg)
    return {"path": path, "artist": _s(tags.get("artist")), "title": _s(tags.get("title")),
            "mb_trackid": rid, "release_group_ids": rgids,
            "decision": {k: decision.get(k) for k in ("final_action", "identity_status", "decision_reason",
                                                      "acoustid_match_score", "acoustid_status", "conflicts",
                                                      "mb_recording_id_candidate", "candidates", "equivalence")
                         if k in decision}}


def _queue_review(path: str, reason: str, ident: Dict[str, Any], *, album: Optional[Dict[str, Any]] = None) -> bool:
    """One Review row per file (keyed by the file path). A file whose recording
    is on a library album becomes a missing-track row for that album, so an
    approved import attaches it there instead of creating anything new."""
    from backend.pending_review_store import _queue_folder_for_manual_review

    singleton = {"source_file": path, "mb_trackid": ident.get("mb_trackid", ""),
                 "release_group_ids": ident.get("release_group_ids", []),
                 "identity": ident.get("decision", {})}
    suggestion: Dict[str, Any] = {"albumartist": ident.get("artist", ""), "title": ident.get("title", ""),
                                  "singleton_review": True}
    existing = 0
    if album:
        existing = int(album.get("id") or 0)
        suggestion.update({"album": _s(album.get("album")), "mb_albumid": _s(album.get("mb_albumid")),
                           "hint_mb_releasegroupid": _s(album.get("mb_releasegroupid")),
                           "missing_track_review": True})
        # What the existing Import-with-ID confirm needs to attach this file to
        # the album (``POST /api/import/folder-with-id``).
        singleton["attach"] = {"path": str(Path(path).parent), "selected_source_files": [path],
                               "mb_albumid": _s(album.get("mb_albumid")),
                               "mb_releasegroupid": _s(album.get("mb_releasegroupid")),
                               "existing_album_id": existing}
    suggestion["singleton"] = singleton
    return _queue_folder_for_manual_review(path, suggestion, reason, allow_existing=bool(existing),
                                           evidence={"singleton": singleton}, existing_album_id=existing)


def _item_by_token(ad: Any, token: str) -> Optional[Dict[str, Any]]:
    """The one item this import created, by its unique token (never by name)."""
    rows = [r for r in (ad.find_items_by_query(f"{_TOKEN_FIELD}:{token}") or [])
            if isinstance(r, dict) and _s(r.get(_TOKEN_FIELD)).strip() == token]
    return rows[0] if len(rows) == 1 else None


def import_file(path: str, log: List[str], *, mb_trackid: str = "", human_confirmed: bool = False,
                adapter: Any = None, store: Any = None) -> Dict[str, Any]:
    """Identify, check and import one file as a singleton. Returns
    ``{"path", "status", ...}`` with status imported | duplicate | review | failed."""
    from backend import transaction_engine
    from backend.beets_adapter import beets_adapter

    ad = adapter or beets_adapter
    st = store or transactions
    name = Path(path).name
    ident = identify(path, mb_trackid=mb_trackid)
    rid = ident["mb_trackid"]
    out: Dict[str, Any] = {"path": path, "mb_trackid": rid, "identity": ident["decision"]}

    def review(reason: str, code: str, album: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        queued = _queue_review(path, reason, ident, album=album)
        log.append(f"[singleton] {name}: {reason}" + ("" if queued else " (could not queue Review)"))
        return {**out, "status": "review", "reason_code": code, "reason": reason, "queued": queued,
                **({"existing_album_id": int(album.get("id") or 0)} if album else {})}

    if not rid:
        return review(_s(ident["decision"].get("decision_reason"))
                      or "AcoustID could not confirm one MusicBrainz recording for this file.", "identity_unconfirmed")

    dupes = [r for r in (ad.find_all_items_by_mbid(rid) or []) if isinstance(r, dict) and r.get("id") is not None]
    if dupes:
        log.append(f"[singleton] {name}: recording {rid} is already in the library (item {dupes[0]['id']}); skipped.")
        return {**out, "status": "duplicate", "existing_item_id": int(dupes[0]["id"]),
                "existing_path": _s(dupes[0].get("path"))}

    for rg in ident["release_group_ids"]:
        albums = ad.find_all_albums_by_releasegroupid(rg) or []
        if albums:
            album = albums[0]
            return review(f"This recording is on {album.get('albumartist') or ''} - {album.get('album') or ''}, "
                          "which is already in the library; attach it to that album from Review instead "
                          "of importing a loose copy.", "belongs_to_library_album", album=album)

    token = uuid.uuid4().hex
    tx = st.create(operation_type="Import", status="Running", source=SINGLETON_WORKFLOW,
                   summary=f"{ident['artist'] or '?'} - {ident['title'] or name} (singleton)",
                   metadata={"mutation_family": _FAMILY, "workflow": SINGLETON_WORKFLOW,
                             "staged_file": path, "import_file": path, "mb_trackid": rid,
                             "human_confirmed": bool(human_confirmed), "identity": ident["decision"]})
    tx_id = _s(tx.get("id"))

    def failed(error: str, status: str = "failed", **extra: Any) -> Dict[str, Any]:
        st.update(tx_id, status="Failed", metadata={"error": error},
                  rollback={"available": False, "operations": [], "reason": "Nothing was imported."})
        log.append(f"[singleton] {name}: {error}")
        return {**out, "status": status, "error": error, "transaction_id": tx_id, **extra}

    try:
        res = ad.run_import(paths=[path], autotag=True, singletons=True, search_ids=[rid], quiet_fallback="skip",
                            duplicate_action="skip", copy=True, move=False, write=True,
                            set_fields={_TOKEN_FIELD: token}, human_confirmed=bool(human_confirmed),
                            fingerprint_confirmed={path: [rid]} if human_confirmed else None)
    except Exception as ex:  # noqa: BLE001 -- reported per file, never fails the batch
        return failed(f"Beets import failed ({type(ex).__name__}).")
    skipped = [r for r in (res.get("skipped") or []) if isinstance(r, dict)] if isinstance(res, dict) else []
    if skipped:
        reason = _s(skipped[0].get("reason")) or "skipped"
        if reason == "duplicate":
            return failed("Beets found this track already in the library; skipped.", "duplicate",
                          duplicate_evidence=skipped[0].get("duplicate_evidence"))
        failed(f"Beets did not import it ({reason}).")
        return {**review(f"Beets did not match this file to recording {rid} strongly enough ({reason}); "
                         "confirm it in Review.", "beets_" + reason), "transaction_id": tx_id}
    item = _item_by_token(ad, token)
    if item is None:
        return failed("Beets finished without adding exactly one item for this file.")
    item_id = int(item["id"])
    item_path = _s(item.get("path"))
    st.update(tx_id, status="Completed",
              changes=[{"action": "import_add", "album_id": 0, "item_id": item_id, "path": item_path}],
              metadata={"engine_result": {"item_ids": [item_id], "staged_file": path, "singleton": True}})
    transaction_engine.record_recover_import_rollback(st, tx_id, item_id=item_id, file_path=item_path)
    log.append(f"[singleton] {name}: imported as item {item_id} -> {item_path}")
    try:
        from backend.pending_review_store import _remove_pending_review_for_path
        _remove_pending_review_for_path(path, log)
    except Exception:  # noqa: BLE001 -- a stale Review row is pruned later
        pass
    return {**out, "status": "imported", "item_id": item_id, "library_path": item_path, "transaction_id": tx_id,
            "mb_artistid": _s(item.get("mb_artistid")), "confirmed_fingerprint_primary":
                bool(isinstance(res, dict) and res.get("confirmed_fingerprint_primary"))}


def run_singleton_import(path: str, log: List[str], cancel_event: Any = None, *, mb_trackid: str = "",
                         human_confirmed: bool = False, adapter: Any = None, store: Any = None) -> Dict[str, Any]:
    """The job body behind ``POST /api/import`` with ``singletons: true``."""
    if _path_is_under(Path(path), MUSIC_ROOT) or Path(path) == MUSIC_ROOT:
        raise RuntimeError("Singleton import reads from the downloads folder; files already inside the "
                           "music library are tracked from Library > Untracked files instead.")
    files = audio_files(path)
    if mb_trackid and len(files) != 1:
        raise RuntimeError("A Recording ID can only be given for a single file.")
    log.append(f"[singleton] Importing {len(files)} file(s) from {path} as singletons (beet import -s).")
    results: List[Dict[str, Any]] = []
    for fp in files:
        if cancel_event is not None and cancel_event.is_set():
            log.append("[singleton] Cancelled; the remaining files were not imported.")
            break
        results.append(import_file(fp, log, mb_trackid=mb_trackid, human_confirmed=human_confirmed,
                                   adapter=adapter, store=store))
    counts: Dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    if counts.get("imported"):
        try:
            from backend.matching_service import _invalidate_lib_cache
            _invalidate_lib_cache()
        except Exception:  # noqa: BLE001
            pass
    log.append("[singleton] Done: " + (", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "no audio files"))
    return {"ok": True, "singletons": True, "files": len(files), "counts": counts, "results": results}
