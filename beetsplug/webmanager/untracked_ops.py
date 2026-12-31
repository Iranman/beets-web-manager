"""Untracked-file recovery and cleanup inside Beets (ARCH-021).

POST /webmanager/untracked/attach
    {"path", "sha256", "album_id" | null,
     "expected": {"mb_trackid", "mb_albumid", "disc", "track"}}
    Adds an untracked audio file to the library as an item -- into an album
    row's free (disc, track) slot, or as a singleton when album_id is null.
    Beets reads the file's own tags; they must match ``expected`` exactly
    (the identity the Web Manager proved). Nothing is written to the file
    and nothing is moved. Rollback removes the row again (file untouched).

POST /webmanager/untracked/attach-album
    {"release_id", "release_group_id",
     "files": [{"path", "sha256", "expected": {"mb_trackid", "disc", "track"}}, ...]}
    Adds untracked files of ONE release that has no album row yet as a new
    album row, in place: Beets reads each file's own tags, which must carry
    the release's Release ID and Release Group ID and match ``expected``.
    Refused if the release already has an album row (use attach), a slot
    appears twice, or any file is tracked, changed or outside the allowed
    roots. Nothing is written to a file and nothing is moved. Rollback
    removes the item rows and the album row again (files untouched).

POST /webmanager/untracked/quarantine
    {"files": [{"path", "sha256", "keep_path"?, "keep_sha256"?}, ...]}
    Moves untracked files whose content still hashes to the reviewed SHA-256
    into the engine quarantine (never deleted). Refuses the whole request if
    any file is tracked, missing, outside the allowed roots or changed.
    ``keep_path`` + ``keep_sha256`` (plugin 1.34.0) name the copy that stays:
    the request is refused unless it still exists with those bytes. These
    checks run under the mutation lock, right before the move.
    Rollback moves every file back; it refuses (never half-succeeds) when a
    quarantined file is missing or an original path is occupied.

POST /webmanager/untracked/repoint
    {"item_id", "path", "sha256", "target", "target_sha256"}
    Re-points a tracked item at an untracked copy of the same audio and
    quarantines the item's own file (plugin 1.34.0, capability
    ``untracked_repoint``; artist-folder consolidation collisions). Rollback
    moves the file back and restores the row.

POST /webmanager/untracked/rollback  {"record_id": "<32 hex>"}
GET  /webmanager/untracked/<record_id>

Each operation's record id is derived from its Idempotency-Key, so a retry
-- even after a Beets restart -- replays the recorded result.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from typing import Any, Dict, List, Optional

from beets.dbcore.query import PathQuery
from beets.library import Item
from flask import g, jsonify, request

from . import operations as ops
from .engine_common import _SHA256, _error, _fspath, _jsonable, _quarantine_root, _sha256_file

_RECORD_ID = re.compile(r"[0-9a-f]{32}")


def record_id_for(kind: str, key: str) -> str:
    return hashlib.sha256(f"untracked-{kind}|{key}".encode("utf-8")).hexdigest()[:32]


def _records_root() -> str:
    return os.path.join(_quarantine_root(), "untracked")


def _record_dir(record_id: Any) -> Optional[str]:
    if not isinstance(record_id, str) or not _RECORD_ID.fullmatch(record_id):
        return None
    root = os.path.abspath(_records_root())
    folder = os.path.normpath(os.path.join(root, record_id))
    return folder if folder.startswith(root + os.sep) else None


def _load(record_id: str) -> Optional[Dict[str, Any]]:
    folder = _record_dir(record_id)
    try:
        with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as fh:  # type: ignore[arg-type]
            return json.load(fh)
    except (OSError, ValueError, TypeError):
        return None


def _save(manifest: Dict[str, Any]) -> None:
    folder = _record_dir(manifest["record_id"])
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, "manifest.json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)
    os.replace(tmp, os.path.join(folder, "manifest.json"))


def _safe_audio_path(raw: Any) -> Optional[str]:
    """The real path of a caller-named file, only if it lies strictly inside
    an allowed root (resolved; symlinks followed before the check)."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    real = os.path.realpath(os.path.abspath(raw))
    for root in ops.get_allowed_roots():
        base = os.path.realpath(os.path.abspath(root))
        if real.startswith(base + os.sep):
            return real
    return None


def _is_tracked(lib, path: str) -> bool:
    return any(True for _ in lib.items(PathQuery("path", os.fsencode(path))))


def _s(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _replay(kind: str):
    key = request.headers.get("Idempotency-Key") or ""
    if not key:
        return None, None, _error("Idempotency-Key header is required", "IDEMPOTENCY_KEY_REQUIRED")
    record_id = record_id_for(kind, key)
    recorded = _load(record_id)
    if recorded and recorded.get("status") in ("applied", "rolled_back"):
        return record_id, recorded, jsonify({"operation_id": key, "replayed": True,
                                             "record_status": recorded.get("status"),
                                             **(recorded.get("result") or {})})
    return record_id, recorded, None


@ops.webmanager_bp.route("/untracked/<string:record_id>", methods=["GET"])
def get_untracked_record(record_id):
    manifest = _load(record_id) if _record_dir(record_id) else None
    if manifest is None:
        return _error("no record", "RECORD_NOT_FOUND", 404)
    return jsonify({"record_id": record_id, "kind": manifest.get("kind"), "status": manifest.get("status"),
                    "result": manifest.get("result")})


@ops.webmanager_bp.route("/untracked/attach", methods=["POST"])
def run_untracked_attach():
    data = request.get_json(force=True, silent=True) or {}
    lib = g.lib
    record_id, _recorded, early = _replay("attach")
    if early is not None:
        return early
    op_id, _fp, early = ops._idempotency_precheck("untracked_attach", data)
    if early is not None:
        return early

    def fail(message: str, code: str, status: int = 400):
        ops.update_operation(op_id, "failed", error=message, error_code=code)
        return _error(message, code, status)

    path = _safe_audio_path(data.get("path"))
    if path is None:
        return fail("path is outside the allowed roots", "PATH_INVALID")
    if not os.path.isfile(path):
        return fail("file not found", "FILE_NOT_FOUND", 404)
    sha = data.get("sha256")
    if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        return fail("sha256 required", "INVALID_SHA256")
    if _is_tracked(lib, path):
        return fail("file is already tracked", "FILE_IS_TRACKED", 409)
    if _sha256_file(path) != sha:
        return fail("file changed since review", "CONTENT_DRIFT", 409)
    expected = data.get("expected") or {}
    album = None
    if data.get("album_id") is not None:
        try:
            album = lib.get_album(int(data["album_id"]))
        except (TypeError, ValueError):
            album = None
        if album is None:
            return fail("album not found", "ALBUM_NOT_FOUND", 404)
    item = Item.from_path(path)
    found = {"mb_trackid": _s(item.mb_trackid).lower(), "mb_albumid": _s(item.mb_albumid).lower(),
             "disc": int(item.disc or 1), "track": int(item.track or 0)}
    wanted = {"mb_trackid": _s(expected.get("mb_trackid")).lower(), "mb_albumid": _s(expected.get("mb_albumid")).lower(),
              "disc": int(expected.get("disc") or 1), "track": int(expected.get("track") or 0)}
    if not wanted["mb_trackid"] or found != wanted:
        return fail("the file's tags do not match the approved identity", "IDENTITY_MISMATCH", 409)
    if album is not None:
        if _s(album.mb_albumid).lower() != wanted["mb_albumid"]:
            return fail("the album row is a different release", "EDITION_DIFFERS", 409)
        taken = {(int(i.disc or 1), int(i.track or 0)) for i in album.items()}
        if (wanted["disc"], wanted["track"]) in taken:
            return fail("that album slot is already filled", "SLOT_OCCUPIED", 409)

    manifest = {"record_id": record_id, "kind": "attach", "operation_id": op_id, "status": "applying",
                "path": path, "sha256": sha, "album_id": album.id if album else None}
    try:
        with ops.mutation_lock:
            _save(manifest)
            if album is not None:
                item.album_id = album.id
            lib.add(item)          # a library row only: no tag write, no move
            fresh = lib.get_item(item.id)
            if fresh is None or _fspath(fresh.path) != path or _s(fresh.mb_trackid).lower() != wanted["mb_trackid"]:
                raise RuntimeError("attach postcondition failed")
            result = {"success": True, "record_id": record_id, "item_id": item.id,
                      "album_id": item.album_id, "path": path}
            manifest.update(status="applied", item_id=item.id, result=result)
            _save(manifest)
        ops.update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception:
        ops.log.exception("untracked attach failed; removing the row again")
        try:
            with ops.mutation_lock:
                if item.id:  # remove through the object in hand, not a fresh lookup
                    item.remove(delete=False, with_album=False)
                manifest.update(status="compensated")
                _save(manifest)
        except Exception:
            ops.log.exception("untracked attach compensation failed")
            manifest.update(status="recovery_required")
            try:
                _save(manifest)
            except Exception:
                pass
        ops.update_operation(op_id, "failed", error="Attach failed", error_code="ATTACH_FAILED")
        return _error("Attach failed; nothing was kept", "ATTACH_FAILED", 500)


MAX_ALBUM_FILES = 200


@ops.webmanager_bp.route("/untracked/attach-album", methods=["POST"])
def run_untracked_attach_album():
    data = request.get_json(force=True, silent=True) or {}
    lib = g.lib
    record_id, _recorded, early = _replay("attach_album")
    if early is not None:
        return early
    op_id, _fp, early = ops._idempotency_precheck("untracked_attach_album", data)
    if early is not None:
        return early

    def fail(message: str, code: str, status: int = 400):
        ops.update_operation(op_id, "failed", error=message, error_code=code)
        return _error(message, code, status)

    release_id = _s(data.get("release_id")).lower()
    release_group_id = _s(data.get("release_group_id")).lower()
    if not release_id or not release_group_id:
        return fail("release_id and release_group_id are required", "IDENTITY_REQUIRED")
    files = data.get("files")
    if not isinstance(files, list) or not files or len(files) > MAX_ALBUM_FILES:
        return fail(f"files must be a non-empty list of at most {MAX_ALBUM_FILES}", "INVALID_FILES")
    if any(_s(a.mb_albumid).lower() == release_id for a in lib.albums(f"mb_albumid:{release_id}")):
        return fail("this release already has an album row; attach files to it instead", "ALBUM_ROW_EXISTS", 409)

    items: List[Item] = []
    plan: List[Dict[str, Any]] = []
    seen_paths, seen_slots = set(), set()
    for entry in files:
        if not isinstance(entry, dict):
            return fail("each file must be an object", "INVALID_FILES")
        path = _safe_audio_path(entry.get("path"))
        if path is None:
            return fail("a path is outside the allowed roots", "PATH_INVALID")
        if path in seen_paths:
            return fail("a path is listed twice", "DUPLICATE_PATH")
        seen_paths.add(path)
        sha = entry.get("sha256")
        if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
            return fail("sha256 required for every file", "INVALID_SHA256")
        if not os.path.isfile(path):
            return fail(f"{path} not found", "FILE_NOT_FOUND", 404)
        if _is_tracked(lib, path):
            return fail(f"{path} is already tracked", "FILE_IS_TRACKED", 409)
        if _sha256_file(path) != sha:
            return fail(f"{path} changed since review", "CONTENT_DRIFT", 409)
        item = Item.from_path(path)
        expected = entry.get("expected") or {}
        found = (_s(item.mb_trackid).lower(), int(item.disc or 1), int(item.track or 0))
        wanted = (_s(expected.get("mb_trackid")).lower(), int(expected.get("disc") or 1), int(expected.get("track") or 0))
        if not wanted[0] or not wanted[2] or found != wanted:
            return fail(f"{path}: tags do not match the approved identity", "IDENTITY_MISMATCH", 409)
        if _s(item.mb_albumid).lower() != release_id or _s(item.mb_releasegroupid).lower() != release_group_id:
            return fail(f"{path}: tags name a different release", "EDITION_DIFFERS", 409)
        if wanted[1:] in seen_slots:
            return fail(f"slot {wanted[1]}/{wanted[2]} appears twice", "SLOT_OVERLAP", 409)
        seen_slots.add(wanted[1:])
        items.append(item)
        plan.append({"path": path, "sha256": sha, "mb_trackid": wanted[0], "disc": wanted[1], "track": wanted[2]})

    manifest = {"record_id": record_id, "kind": "attach_album", "operation_id": op_id, "status": "applying",
                "release_id": release_id, "release_group_id": release_group_id, "files": plan}
    album = None
    try:
        with ops.mutation_lock:
            _save(manifest)
            album = lib.add_album(items)   # library rows only: no tag write, no move
            for item, step in zip(items, plan):
                fresh = lib.get_item(item.id)
                if fresh is None or fresh.album_id != album.id or _fspath(fresh.path) != step["path"]:
                    raise RuntimeError("attach-album postcondition failed")
                step["item_id"] = item.id
            stored = lib.get_album(album.id)
            if (_s(stored.mb_albumid).lower() != release_id
                    or _s(stored.mb_releasegroupid).lower() != release_group_id):
                raise RuntimeError("attach-album produced a row for another release")
            result = {"success": True, "record_id": record_id, "album_id": album.id,
                      "item_ids": [step["item_id"] for step in plan], "paths": [step["path"] for step in plan]}
            manifest.update(status="applied", album_id=album.id, result=result)
            _save(manifest)
        ops.update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception:
        ops.log.exception("untracked attach-album failed; removing the rows again")
        try:
            with ops.mutation_lock:
                for item in items:
                    if item.id and lib.get_item(item.id) is not None:
                        item.remove(delete=False, with_album=False)
                if album is not None and lib.get_album(album.id) is not None:
                    lib.get_album(album.id).remove(delete=False, with_items=False)
                manifest.update(status="compensated")
                _save(manifest)
        except Exception:
            ops.log.exception("untracked attach-album compensation failed")
            manifest.update(status="recovery_required")
            try:
                _save(manifest)
            except Exception:
                pass
        ops.update_operation(op_id, "failed", error="Attach failed", error_code="ATTACH_FAILED")
        return _error("Attach failed; nothing was kept", "ATTACH_FAILED", 500)


@ops.webmanager_bp.route("/untracked/quarantine", methods=["POST"])
def run_untracked_quarantine():
    data = request.get_json(force=True, silent=True) or {}
    lib = g.lib
    record_id, _recorded, early = _replay("quarantine")
    if early is not None:
        return early
    op_id, _fp, early = ops._idempotency_precheck("untracked_quarantine", data)
    if early is not None:
        return early

    def fail(message: str, code: str, status: int = 400):
        ops.update_operation(op_id, "failed", error=message, error_code=code)
        return _error(message, code, status)

    files = data.get("files")
    if not isinstance(files, list) or not files or len(files) > 200:
        return fail("files must be a non-empty list of at most 200", "INVALID_FILES")
    plan: List[Dict[str, Any]] = []
    seen = set()
    for entry in files:
        path = _safe_audio_path((entry or {}).get("path") if isinstance(entry, dict) else None)
        sha = (entry or {}).get("sha256") if isinstance(entry, dict) else None
        if path is None:
            return fail("a path is outside the allowed roots", "PATH_INVALID")
        if path in seen:
            return fail("a path is listed twice", "DUPLICATE_PATH")
        seen.add(path)
        if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
            return fail("sha256 required for every file", "INVALID_SHA256")
        if not os.path.isfile(path):
            return fail(f"{path} not found", "FILE_NOT_FOUND", 404)
        keep, keep_sha = None, None
        if isinstance(entry, dict) and ("keep_path" in entry or "keep_sha256" in entry):
            keep, keep_sha = _safe_audio_path(entry.get("keep_path")), entry.get("keep_sha256")
            if keep is None or keep == path:
                return fail("keep_path must be another file inside the allowed roots", "PATH_INVALID")
            if not isinstance(keep_sha, str) or not _SHA256.fullmatch(keep_sha):
                return fail("keep_sha256 required with keep_path", "INVALID_SHA256")
        plan.append({"path": path, "sha256": sha, "keep_path": keep, "keep_sha256": keep_sha})
    if {s["keep_path"] for s in plan if s["keep_path"]} & seen:
        return fail("a kept copy is also listed to be quarantined", "KEEP_IS_DROPPED", 409)

    folder = _record_dir(record_id)
    manifest = {"record_id": record_id, "kind": "quarantine", "operation_id": op_id, "status": "applying", "files": []}
    try:
        with ops.mutation_lock:
            for step in plan:  # under the lock, right before anything moves
                if _is_tracked(lib, step["path"]):
                    return fail(f"{step['path']} is tracked", "FILE_IS_TRACKED", 409)
                if _sha256_file(step["path"]) != step["sha256"]:
                    return fail(f"{step['path']} changed since review", "CONTENT_DRIFT", 409)
                if step["keep_path"] and (not os.path.isfile(step["keep_path"])
                                          or _sha256_file(step["keep_path"]) != step["keep_sha256"]):
                    return fail(f"the kept copy {step['keep_path']} is gone or changed", "KEEP_DRIFT", 409)
            _save(manifest)
            os.makedirs(os.path.join(folder, "files"), exist_ok=True)
            for index, step in enumerate(plan):
                qpath = os.path.join(folder, "files", f"{index:03d}_{os.path.basename(step['path'])}")
                shutil.move(step["path"], qpath)
                manifest["files"].append({"original_path": step["path"], "quarantine_path": qpath,
                                          "sha256": step["sha256"]})
                _save(manifest)
            result = {"success": True, "record_id": record_id, "quarantined": list(manifest["files"])}
            manifest.update(status="applied", result=result)
            _save(manifest)
        ops.update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception:
        ops.log.exception("untracked quarantine failed; restoring")
        try:
            with ops.mutation_lock:
                for rec in reversed(manifest["files"]):
                    if os.path.exists(rec["quarantine_path"]) and not os.path.exists(rec["original_path"]):
                        shutil.move(rec["quarantine_path"], rec["original_path"])
                manifest.update(status="compensated")
                _save(manifest)
        except Exception:
            ops.log.exception("untracked quarantine compensation failed")
        ops.update_operation(op_id, "failed", error="Quarantine failed", error_code="QUARANTINE_FAILED")
        return _error("Quarantine failed; files were restored", "QUARANTINE_FAILED", 500)


# Audio properties of the file itself; a repoint takes them from the kept
# file so the row describes the bytes it now points at. Identity tags stay.
REPOINT_AUDIO_FIELDS = ("length", "bitrate", "bitrate_mode", "encoder_info", "encoder_settings",
                        "format", "samplerate", "bitdepth", "channels", "mtime")


def _finish_repoint(lib, item, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Point the row at the kept file (the duplicate is already quarantined)."""
    target = manifest["target"]
    kept = Item.from_path(target)  # reads the kept file; nothing is written to it
    for field in REPOINT_AUDIO_FIELDS:
        if field == "mtime":
            item.mtime = os.path.getmtime(target)
        else:
            item[field] = kept.get(field)
    item.path = os.fsencode(target)
    item.store()
    fresh = lib.get_item(item.id)
    if fresh is None or _fspath(fresh.path) != target:
        raise RuntimeError("repoint postcondition failed")
    result = {"success": True, "record_id": manifest["record_id"], "item_id": item.id,
              "path": manifest["path"], "target": target, "quarantine_path": manifest["quarantine_path"]}
    manifest.update(status="applied", result=result)
    _save(manifest)
    return result


@ops.webmanager_bp.route("/untracked/repoint", methods=["POST"])
def run_untracked_repoint():
    """Re-point one tracked item at an untracked copy of the same audio and
    quarantine the item's own file (never deleted).

    ``{"item_id", "path", "sha256", "target", "target_sha256"}``: ``path`` is
    the item's current file, ``target`` the untracked file it should use
    instead (for example the copy another manager already keeps in the
    canonical folder). Web Manager decides that both are the same audio
    (byte or fingerprint proof); this op only checks that nothing changed
    since: the row still points at ``path``, both hashes still match and
    ``target`` is still untracked. The row keeps every identity tag; only
    its path and the audio properties read from ``target`` change. Nothing
    is written to either file. Rollback (``/untracked/rollback``) moves the
    file back and restores the row. A retry of an apply a crash cut short
    (file already quarantined, row not yet stored) finishes it."""
    data = request.get_json(force=True, silent=True) or {}
    lib = g.lib
    record_id, recorded, early = _replay("repoint")
    if early is not None:
        return early
    op_id, _fp, early = ops._idempotency_precheck("untracked_repoint", data)
    if early is not None:
        return early

    def fail(message: str, code: str, status: int = 400):
        ops.update_operation(op_id, "failed", error=message, error_code=code)
        return _error(message, code, status)

    try:
        item = lib.get_item(int(data.get("item_id")))
    except (TypeError, ValueError):
        return fail("item_id must be an integer", "INVALID_ITEM_ID")
    if item is None:
        return fail("item not found", "ITEM_NOT_FOUND", 404)
    path = _safe_audio_path(data.get("path"))
    target = _safe_audio_path(data.get("target"))
    if path is None or target is None:
        return fail("a path is outside the allowed roots", "PATH_INVALID")
    if path == target:
        return fail("path and target are the same file", "SAME_FILE")
    sha, target_sha = data.get("sha256"), data.get("target_sha256")
    if not all(isinstance(v, str) and _SHA256.fullmatch(v) for v in (sha, target_sha)):
        return fail("sha256 and target_sha256 are required", "INVALID_SHA256")

    resume = (isinstance(recorded, dict) and recorded.get("status") == "applying"
              and recorded.get("path") == path and recorded.get("target") == target
              and recorded.get("item_id") == item.id and recorded.get("quarantine_path"))
    if resume and not os.path.exists(path) and os.path.isfile(recorded["quarantine_path"]):
        # A crash after the quarantine move and before the row store.
        try:
            with ops.mutation_lock:
                item = lib.get_item(item.id)
                if item is None or os.path.realpath(_fspath(item.path)) != path:
                    return fail("the item changed since the interrupted repoint", "ITEM_DRIFT", 409)
                if _sha256_file(recorded["quarantine_path"]) != sha or _sha256_file(target) != target_sha:
                    return fail("a file changed since review", "CONTENT_DRIFT", 409)
                if _is_tracked(lib, target):
                    return fail("target is tracked", "FILE_IS_TRACKED", 409)
                result = _finish_repoint(lib, item, recorded)
        except Exception:
            ops.log.exception("untracked repoint resume failed")
            return fail("Repoint could not be finished", "REPOINT_FAILED", 500)
        ops.update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, "resumed": True, **result})

    folder = _record_dir(record_id)
    qpath = os.path.join(folder, "files", f"000_{os.path.basename(path)}")
    moved, manifest = False, None
    try:
        with ops.mutation_lock:
            # Re-checked under the lock, so no other writer can track the
            # target or change either file between the check and the move.
            item = lib.get_item(item.id)
            if item is None or os.path.realpath(_fspath(item.path)) != path:
                return fail("the item no longer points at path", "ITEM_DRIFT", 409)
            for p in (path, target):
                if not os.path.isfile(p):
                    return fail(f"{p} not found", "FILE_NOT_FOUND", 404)
            if _is_tracked(lib, target):
                return fail("target is tracked", "FILE_IS_TRACKED", 409)
            if _sha256_file(path) != sha or _sha256_file(target) != target_sha:
                return fail("a file changed since review", "CONTENT_DRIFT", 409)
            manifest = {"record_id": record_id, "kind": "repoint", "operation_id": op_id, "status": "applying",
                        "item_id": item.id, "path": path, "sha256": sha, "target": target,
                        "target_sha256": target_sha, "quarantine_path": qpath,
                        "before": {f: _jsonable(item.get(f)) for f in REPOINT_AUDIO_FIELDS}}
            _save(manifest)  # before the move: a crash leaves a record a retry can finish
            os.makedirs(os.path.dirname(qpath), exist_ok=True)
            shutil.move(path, qpath)
            moved = True
            result = _finish_repoint(lib, item, manifest)
        ops.update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception:
        ops.log.exception("untracked repoint failed; restoring")
        try:
            with ops.mutation_lock:
                if manifest is not None:  # None: failed before anything was recorded or moved
                    if moved and os.path.exists(qpath) and not os.path.exists(path):
                        shutil.move(qpath, path)
                    fresh = lib.get_item(manifest["item_id"])
                    if fresh is not None and _fspath(fresh.path) != path:
                        fresh.update(manifest["before"])
                        fresh.path = os.fsencode(path)
                        fresh.store()
                    manifest.update(status="compensated")
                    _save(manifest)
        except Exception:
            ops.log.exception("untracked repoint compensation failed")
        ops.update_operation(op_id, "failed", error="Repoint failed", error_code="REPOINT_FAILED")
        return _error("Repoint failed; the item and its file were restored", "REPOINT_FAILED", 500)


@ops.webmanager_bp.route("/untracked/rollback", methods=["POST"])
def run_untracked_rollback():
    data = request.get_json(force=True, silent=True) or {}
    lib = g.lib
    record_id = data.get("record_id")
    if _record_dir(record_id) is None:
        return _error("record_id is not a valid engine record id", "INVALID_RECORD_ID")
    manifest = _load(record_id)
    if manifest is None:
        return _error("no record for this id", "RECORD_NOT_FOUND", 404)
    if manifest.get("status") == "rolled_back":
        return jsonify({"replayed": True, **(manifest.get("rollback_result") or {})})
    if manifest.get("status") != "applied":
        return _error(f"record is {manifest.get('status')}, not applied", "NOT_APPLIED", 409)

    if manifest["kind"] == "attach":
        item = lib.get_item(int(manifest["item_id"]))
        if item is None or _fspath(item.path) != manifest["path"]:
            return _error("the attached item changed or is gone", "ITEM_DRIFT", 409)
    elif manifest["kind"] == "attach_album":
        album = lib.get_album(int(manifest["album_id"]))
        if album is None:
            return _error("the attached album row is gone", "ALBUM_DRIFT", 409)
        expected = {int(f["item_id"]): f["path"] for f in manifest["files"]}
        if {i.id: _fspath(i.path) for i in album.items()} != expected:
            return _error("the album row no longer holds exactly the attached items", "ALBUM_DRIFT", 409)
    elif manifest["kind"] == "repoint":
        item = lib.get_item(int(manifest["item_id"]))
        if item is None or _fspath(item.path) != manifest["target"]:
            return _error("the re-pointed item changed or is gone", "ITEM_DRIFT", 409)
        if not os.path.isfile(manifest["quarantine_path"]):
            return _error("quarantined file missing", "QUARANTINE_FILE_MISSING", 409)
        if os.path.exists(manifest["path"]):
            return _error(f"{manifest['path']} is occupied", "ORIGINAL_PATH_OCCUPIED", 409)
    else:
        for rec in manifest["files"]:
            if not os.path.isfile(rec["quarantine_path"]):
                return _error(f"quarantined file missing: {rec['quarantine_path']}", "QUARANTINE_FILE_MISSING", 409)
            if os.path.exists(rec["original_path"]):
                return _error(f"{rec['original_path']} is occupied", "ORIGINAL_PATH_OCCUPIED", 409)

    op_id, _fp, early = ops._idempotency_precheck("untracked_rollback", data)
    if early is not None:
        return early
    restored: List[str] = []
    try:
        with ops.mutation_lock:
            if manifest["kind"] == "attach":
                lib.get_item(int(manifest["item_id"])).remove(delete=False, with_album=False)
                result = {"success": True, "record_id": record_id, "removed_item_id": manifest["item_id"],
                          "path": manifest["path"], "file_untouched": os.path.isfile(manifest["path"])}
            elif manifest["kind"] == "attach_album":
                album = lib.get_album(int(manifest["album_id"]))
                for item in list(album.items()):
                    item.remove(delete=False, with_album=False)
                album.remove(delete=False, with_items=False)
                result = {"success": True, "record_id": record_id, "removed_album_id": manifest["album_id"],
                          "removed_item_ids": [f["item_id"] for f in manifest["files"]],
                          "files_untouched": all(os.path.isfile(f["path"]) for f in manifest["files"])}
            elif manifest["kind"] == "repoint":
                os.makedirs(os.path.dirname(manifest["path"]), exist_ok=True)
                shutil.move(manifest["quarantine_path"], manifest["path"])
                restored.append(manifest["path"])
                item = lib.get_item(int(manifest["item_id"]))
                item.update(manifest.get("before") or {})
                item.path = os.fsencode(manifest["path"])
                item.store()
                result = {"success": True, "record_id": record_id, "item_id": manifest["item_id"],
                          "restored": restored, "target_untouched": os.path.isfile(manifest["target"])}
            else:
                for rec in manifest["files"]:
                    os.makedirs(os.path.dirname(rec["original_path"]), exist_ok=True)
                    shutil.move(rec["quarantine_path"], rec["original_path"])
                    restored.append(rec["original_path"])
                result = {"success": True, "record_id": record_id, "restored": restored}
            manifest.update(status="rolled_back", rollback_result=result)
            _save(manifest)
        ops.update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception:
        ops.log.exception("untracked rollback failed")
        try:
            with ops.mutation_lock:
                if manifest["kind"] == "attach_album":
                    # Rows cannot be half-removed silently: a human decides.
                    raise RuntimeError("attach-album rollback stopped part-way")
                if manifest["kind"] == "repoint":
                    raise RuntimeError("repoint rollback stopped part-way")
                by_orig = {r["original_path"]: r for r in manifest.get("files") or []}
                for orig in restored:
                    shutil.move(orig, by_orig[orig]["quarantine_path"])
        except Exception:
            ops.log.exception("untracked rollback compensation failed")
            manifest.update(status="recovery_required")
            _save(manifest)
        ops.update_operation(op_id, "failed", error="Rollback failed", error_code="ROLLBACK_FAILED")
        return _error("Rollback failed; the applied state was kept", "ROLLBACK_FAILED", 500)
