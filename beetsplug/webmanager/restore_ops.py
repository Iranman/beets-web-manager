"""Remove an album row or an imported release, reversibly.

POST /webmanager/album-row/remove
    {"album_id": N}
    Removes an EMPTY album row from the library. The row is snapshotted
    into an engine-owned manifest folder first, and the folder's id is
    returned, so the removal can be undone. An album row that still holds
    items is refused (ALBUM_NOT_EMPTY): emptying a row is the duplicate
    cleanup's job, not this one's.

POST /webmanager/album-row/rollback
    {"album_row_id": "<32 hex>"}
    Reads the engine's own manifest -- never a snapshot supplied by the
    caller -- and re-creates the album row at its ORIGINAL id with its
    original metadata.

POST /webmanager/import/rollback
    {"album_id": N, "item_ids": [..], "move_files": true}
    Undoes a confirmed import: every imported item's file is moved into an
    engine-owned quarantine folder (never deleted) and its library row is
    removed; the imported album row is removed as well. With
    ``move_files: false`` the files stay where they are and only the rows
    go -- what an in-place import needs, because there the files are the
    operator's own. The engine records snapshots in a manifest and returns
    the folder's id. The manifest is written BEFORE the first change and
    updated after every file move and row removal, so a hard crash leaves a
    record of exactly what happened (ARCH-023). With ``move_files`` the
    album's cover file is quarantined as well, the directories the moves
    left empty are removed (never one that still holds anything), and the
    result names the quarantine folder (``quarantine_dir``) (Q1b-D12). The
    cover goes only when it is a regular file no other album's cover is, and
    pruning never removes an allowed root, an import root or the library
    directory. ``dry_run: true`` validates and returns ``files``, ``art`` and
    ``pruned_dirs`` from the same code, changing nothing (the rollback preview).

POST /webmanager/import/rollback/undo
    {"quarantine_id": "<32 hex>"}
    Reads the engine's own manifest, moves each file back to where it was
    and re-adds its library row (at its original id when that id is free).
    Every quarantine source is checked before anything is restored: a
    missing file is never papered over by re-adding a row with no media.

The Web Manager decides *whether* a removal may happen and *whether* an
import may be undone (a reviewed and approved transaction); this module
only performs the change inside Beets.
"""

import hashlib
import json
import os
import uuid
from typing import Any, Dict, List, Optional, Tuple

from flask import g, jsonify, request

from . import operations as ops
from . import pinned_fs
from .engine_common import (
    MANIFEST_NAME,
    _album_snapshot,
    _error,
    _fspath,
    _inside_allowed,
    _manifest_dir,
    _quarantine_root,
    _restore_album_row,
    _snapshot,
)

MAX_ITEMS = 500
ALBUM_ROW_KIND = "album_row_remove"
IMPORT_ROLLBACK_KIND = "import_rollback"


def _write_manifest(folder: str, manifest: Dict[str, Any]) -> None:
    """Write the manifest atomically: a crash never leaves truncated JSON.

    ``os.replace`` is atomic on one filesystem, so the reader either sees the
    previous complete manifest or this one (H2)."""
    # Containment barrier (SEC-007): callers already pass a server-minted
    # uuid4 folder or a _manifest_dir()-validated id, but re-resolve the
    # folder and re-check containment here, inline before the sink, so the
    # write fail-closes if it ever resolves outside the engine's own
    # quarantine root. Only the folder is resolved; the final ".tmp"
    # component is left unresolved so O_NOFOLLOW below still rejects a symlink
    # planted at that name (resolving it here would defeat O_NOFOLLOW).
    root = os.path.realpath(_quarantine_root())
    real_folder = os.path.realpath(folder)
    if not real_folder.startswith(root + os.sep):
        raise ValueError("manifest path escapes the quarantine root")
    path = os.path.join(real_folder, MANIFEST_NAME)
    tmp = path + ".tmp"
    # O_NOFOLLOW: a symlink planted at the .tmp name (by something with write
    # access to the engine's own quarantine dir) must not redirect this write
    # outside the folder. O_TRUNC overwrites a stale tmp left by a prior crash.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    # Security R3-5: the rename itself reaches the disk before the step it
    # records (a move's private names) runs.
    try:
        dfd = os.open(real_folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return  # a platform that cannot open a folder (Windows)
    try:
        os.fsync(dfd)
    except OSError:
        pass  # a filesystem that cannot fsync a folder
    finally:
        os.close(dfd)


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _under(path: str, folder: str) -> bool:
    """Lexical containment: ``path`` names an entry below ``folder`` without
    ``..`` (the pinned move then refuses any link on the way)."""
    try:
        pinned_fs.split_under(folder, path)
        return True
    except OSError:
        return False


def _contained(path: str, folder: str) -> bool:
    """Whether ``path`` really is inside ``folder`` (resolved, not lexical).

    A ``..`` component or a symlink must not let a manifest name a file
    outside the engine's own quarantine folder."""
    try:
        root = os.path.realpath(folder)
        resolved = os.path.realpath(path)
        return resolved != root and os.path.commonpath([resolved, root]) == root
    except (OSError, ValueError):
        return False


def _pin_roots() -> List[str]:
    """The roots a pinned move may happen below: the engine quarantine and
    every allowed root."""
    return [_quarantine_root(), *ops.get_allowed_roots()]


def _plain_file(path: str) -> bool:
    """A regular file reached below its root through plain directories
    only, no link anywhere below the root (#893 review F4)."""
    root = pinned_fs.root_for(path, _pin_roots())
    return bool(root) and pinned_fs.is_plain_file(root, path)


def _plain_parents(path: str) -> bool:
    """Every existing directory on ``path``'s way below its root is plain,
    and ``path`` itself is not a link."""
    root = pinned_fs.root_for(path, _pin_roots())
    return bool(root) and pinned_fs.parents_are_plain(root, path)


def _move_no_clobber(src: str, dst: str, sha256: str = "", names: Optional[Dict[str, str]] = None) -> None:
    """Move ``src`` to ``dst`` without ever replacing an existing file and
    without following a link below the configured roots (#893 review F4,
    SEC-008): see ``pinned_fs.move_no_clobber``. The destination is reserved
    with ``O_CREAT|O_EXCL``, bytes are copied (quarantine and library may be
    on different filesystems), verified against the source, and only then is
    the source removed. ``sha256``, when given, is the content the engine
    recorded: a source that no longer has it is refused and kept."""
    s_root, d_root = pinned_fs.roots_pair(src, dst, _pin_roots())
    pinned_fs.move_no_clobber(s_root, src, d_root, dst, expected_sha256=sha256, names=names)


def _recorded_move(folder: str, manifest: Dict[str, Any], entry: Dict[str, Any],
                   src: str, dst: str, sha256: str = "") -> None:
    """A move whose private names (the copy's incoming name, the source's
    aside name) are in the engine record before it starts, so a crash at any
    step leaves something the next undo can finish or reverse (#893 F1)."""
    entry["move_names"] = {"from": src, "to": dst, **pinned_fs.new_move_names()}
    _write_manifest(folder, manifest)
    _move_no_clobber(src, dst, sha256, entry["move_names"])


def _settle_recorded_move(entry: Dict[str, Any]) -> str:
    """Finish or reverse the entry's last recorded move if a crash cut it
    short (pinned_fs.settle). Only the entry's own two paths and names of
    the engine's own form are touched."""
    names = entry.get("move_names")
    if not isinstance(names, dict):
        return ""
    pair = {_fspath(names.get("from")), _fspath(names.get("to"))}
    own = {_fspath(entry.get("original_path")), _fspath(entry.get("quarantine_path"))}
    if pair != own or not pinned_fs.valid_move_names(names):
        raise pinned_fs.PinnedPathError(22, "the recorded move does not belong to this record")
    s_root, d_root = pinned_fs.roots_pair(names["from"], names["to"], _pin_roots())
    return pinned_fs.settle(s_root, names["from"], d_root, names["to"], names, str(entry.get("sha256") or ""))


def _prune_stops(lib) -> set:
    """Directories a rollback never removes, resolved: every allowed root,
    every import root and the library directory itself, so a nested root or an
    import root left empty survives (#893 security review F1)."""
    roots = [*ops.get_allowed_roots(), *ops.get_import_roots(), _fspath(lib.directory)]
    return {os.path.realpath(r) for r in roots if r}


def _prune_empty_dirs(paths: List[str], stops: set, gone: Optional[List[str]] = None) -> List[str]:
    """Remove the directories that moving ``paths`` away left EMPTY, walking
    up while a directory is inside an allowed root and is not in ``stops``
    (Q1b-D12, F1). ``os.rmdir`` refuses a directory that holds anything, so no
    file, and no folder that still holds one, is ever touched. Same idea as
    Beets' own prune_dirs, without its clutter deletion.

    Dry run (``gone`` given, the paths the rollback would move away): nothing
    is removed; a directory counts as empty when everything in it is in
    ``gone`` or was itself predicted. The walk is the same one, so the preview
    lists exactly what the rollback would remove (F5)."""
    pruned: List[str] = []
    predicted = None if gone is None else {os.path.normpath(p) for p in gone}
    for start in sorted({os.path.dirname(p) for p in paths if p}, key=len, reverse=True):
        current = start
        while current and _inside_allowed(current) and os.path.isdir(current) \
                and not os.path.islink(current) and os.path.realpath(current) not in stops:
            if predicted is None:
                try:
                    os.rmdir(current)
                except OSError:
                    break  # not empty (or not ours to remove): stop here
            elif current not in pruned:
                try:
                    entries = os.listdir(current)
                except OSError:
                    break
                if any(os.path.normpath(os.path.join(current, e)) not in predicted for e in entries):
                    break
                predicted.add(os.path.normpath(current))
            if current not in pruned:
                pruned.append(current)
            current = os.path.dirname(current)
    return pruned


def _art_to_quarantine(lib, album, item_paths) -> str:
    """The album's cover file when an import rollback quarantines it, else "".
    Only a regular file (never a symlink, as art_ops refuses one) inside the
    allowed roots, that is not one of the items and that no other album's
    cover is -- compared by file identity, so an alias path counts (F3)."""
    art_path = _fspath(album.artpath)
    if not art_path or os.path.islink(art_path) or not os.path.isfile(art_path) \
            or not _inside_allowed(art_path) or art_path in item_paths or not _plain_file(art_path):
        return ""
    for other in lib.albums():
        other_path = _fspath(other.artpath)
        if other.id == album.id or not other_path:
            continue
        try:
            if os.path.samefile(other_path, art_path):
                return ""
        except OSError:
            continue  # that album's cover is missing: it shares nothing
    return art_path


def _row_matches(row, snapshot: Dict[str, Any]) -> bool:
    """Whether a live row already equals a recorded snapshot (resumed undo)."""
    for key, want in (snapshot or {}).items():
        if key == "id":
            continue
        if key in ("path", "artpath"):  # bytes in the row, text in the record
            if _fspath(row.get(key)) != _fspath(want):
                return False
        elif row.get(key) != want:
            return False
    return True


def _readd(lib, snapshot: Dict[str, Any], path: str, *, album_id: Optional[int] = None):
    """Re-add a removed row -- at its original id when that id is free.

    The album row must exist first: a missing parent used to be quietly
    turned into ``album_id=None``, which orphaned every re-added track as a
    singleton next to an empty album (H1). Refusing here makes the caller
    restore the album first instead.
    """
    from beets.library import Item

    fields = {k: v for k, v in snapshot.items() if k not in ("id", "path")}
    target_album = album_id if album_id is not None else snapshot.get("album_id")
    if target_album is not None:
        album_id_int = int(target_album)
        if lib.get_album(album_id_int) is None:
            raise ValueError(f"album row {album_id_int} must be restored before its items")
        fields["album_id"] = album_id_int
    else:
        fields["album_id"] = None
    old_id = snapshot.get("id")
    if isinstance(old_id, int) and old_id > 0 and lib.get_item(old_id) is None:
        with lib.transaction() as tx:
            tx.mutate("INSERT INTO items (id) VALUES (?)", (old_id,))
        item = lib.get_item(old_id)
        item.update(fields)
        item.path = os.fsencode(path)
        item.store()
        return item
    item = Item(**fields)
    item.path = os.fsencode(path)
    lib.add(item)
    return item


@ops.webmanager_bp.route("/album-row/remove", methods=["POST"])
def run_album_row_remove():
    """Remove one empty album row, reversibly."""
    data = request.get_json(force=True, silent=True) or {}
    lib = g.lib
    try:
        album_id = int(data.get("album_id"))
    except (TypeError, ValueError):
        return _error("album_id must be an integer", "INVALID_ALBUM_ID")

    # Idempotency first: a retry must replay the original outcome, not fail
    # against the library state this operation already changed (H5).
    op_id, _fingerprint, early = ops._idempotency_precheck("album_row_remove", data)
    if early is not None:
        return early

    def fail(message: str, code: str, status: int = 400):
        ops.update_operation(op_id, "failed", error=message, error_code=code)
        return _error(message, code, status)

    album = lib.get_album(album_id)
    if album is None:
        return fail("album not found", "ALBUM_NOT_FOUND", 404)
    members = [i.id for i in lib.items(f"album_id:{album_id}")]
    if members:
        return fail(f"album {album_id} still holds {len(members)} item(s)",
                    "ALBUM_NOT_EMPTY", 409)

    row_id = uuid.uuid4().hex
    folder = os.path.join(_quarantine_root(), row_id)
    snapshot = _album_snapshot(album)
    manifest: Optional[Dict[str, Any]] = None
    removed = False
    try:
        with ops.mutation_lock:
            # Re-assert emptiness under the lock the removal takes: an item
            # may have been added between the check above and here.
            album = lib.get_album(album_id)
            if album is None:
                return fail("album not found", "ALBUM_NOT_FOUND", 404)
            live_members = [i.id for i in lib.items(f"album_id:{album_id}")]
            if live_members:
                return fail(f"album {album_id} still holds {len(live_members)} item(s)",
                            "ALBUM_NOT_EMPTY", 409)
            snapshot = _album_snapshot(album)
            os.makedirs(folder)
            # The record exists before the row does not: a crash between the
            # two still leaves the undo (H2).
            manifest = {"kind": ALBUM_ROW_KIND, "album_id": album_id,
                        "snapshot": snapshot, "status": "applying"}
            _write_manifest(folder, manifest)
            album.remove(delete=False, with_items=False)
            removed = True
            manifest["status"] = "applied"
            _write_manifest(folder, manifest)
        result = {"success": True, "album_id": album_id, "album_row_id": row_id,
                  "removed": 1}
        ops.update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception:
        ops.log.exception("album-row remove failed")
        if not removed:
            return fail("Remove failed", "REMOVE_FAILED", 500)
        # The row was removed but a later write failed. Put it back before
        # reporting failure: a 500 that left the library changed would be a
        # false negative, and the operator has no row id to undo it with.
        try:
            with ops.mutation_lock:
                existing = lib.get_album(album_id)
                if existing is None:
                    _restore_album_row(lib, album_id, snapshot)
                elif not _row_matches(existing, snapshot):
                    raise OSError("the album id was reused before compensation")
                if manifest is not None:
                    manifest["status"] = "compensated"
                    _write_manifest(folder, manifest)
            return fail("Remove failed after the album row was removed; it was restored.",
                        "REMOVE_FAILED", 500)
        except Exception:
            ops.log.exception("album-row remove compensation failed")
            return fail("Remove failed after the album row was removed; check the library "
                        f"and the engine record {row_id} before retrying.",
                        "REMOVE_PARTIAL", 500)


@ops.webmanager_bp.route("/album-row/rollback", methods=["POST"])
def run_album_row_rollback():
    """Re-create a removed album row from the engine's own manifest."""
    data = request.get_json(force=True, silent=True) or {}
    lib = g.lib
    folder = _manifest_dir(data.get("album_row_id"))
    # Pure shape validation stays here; everything that reads or changes the
    # library comes after the idempotency check (H5).
    if folder is None:
        return _error("album_row_id is not a valid engine id", "INVALID_ALBUM_ROW_ID")

    op_id, _fingerprint, early = ops._idempotency_precheck("album_row_rollback", data)
    if early is not None:
        return early

    def fail(message: str, code: str, status: int = 400):
        ops.update_operation(op_id, "failed", error=message, error_code=code)
        return _error(message, code, status)

    try:
        with open(os.path.join(folder, MANIFEST_NAME), encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, ValueError):
        return fail("no engine album-row record for this id", "ALBUM_ROW_NOT_FOUND", 404)
    if not isinstance(manifest, dict) or manifest.get("kind") != ALBUM_ROW_KIND:
        return fail("that record is not an album-row removal", "WRONG_RECORD_KIND")
    manifest_status = manifest.get("status")
    if manifest_status not in ("applied", "applying"):
        return fail("that album row was already restored", "ALBUM_ROW_ALREADY_RESTORED", 409)
    album_id = manifest.get("album_id")
    snapshot = manifest.get("snapshot")
    if not isinstance(album_id, int) or not isinstance(snapshot, dict):
        return fail("the engine album-row record is malformed", "ALBUM_ROW_RECORD_INVALID")
    try:
        with ops.mutation_lock:
            existing = lib.get_album(album_id)
            if existing is not None:
                # A crash before removal leaves the original row intact.
                # Check it under the lock before recording this no-op.
                if manifest_status != "applying" or not _row_matches(existing, snapshot):
                    return fail(f"album {album_id} exists again", "ALBUM_ID_OCCUPIED", 409)
                manifest["status"] = "restored"
                _write_manifest(folder, manifest)
                result = {"success": True, "album_id": album_id, "restored": False,
                          "already_present": True}
            else:
                album = _restore_album_row(lib, album_id, snapshot)
                manifest["status"] = "restored"
                _write_manifest(folder, manifest)
                result = {"success": True, "album_id": album.id, "restored": True}
        ops.update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception:
        ops.log.exception("album-row rollback failed")
        return fail("Rollback failed", "ROLLBACK_FAILED", 500)


_NOT_STARTED = "The rollback could not start; nothing was changed."


def _incomplete(quarantine_id: str) -> str:
    return ("Rollback failed and part of the import changed; the engine's quarantine "
            f"record {quarantine_id} lists the steps that ran. Inspect the library before retrying.")


_UNSUPPORTED = ("This platform can't move files safely: it has no pinned directory operations "
                "(dir_fd). Run Web Manager in its Linux container.")


def _link_refusal(paths: List[str]) -> Optional[Tuple[str, str]]:
    """``(error_code, message)`` when a folder of ``paths`` (or its nearest
    existing parent) cannot be shown to have hard links, which every safe
    move needs (R3-10); None when they all have them. A probe that fails for
    another reason (read-only, no access) refuses too (sec R4-1). A root
    that does not exist yet (a first quarantine) is made by the move itself
    and cannot be probed: there the mover's own link check refuses before
    the source moves."""
    roots, seen = _pin_roots(), set()
    for path in paths:
        folder = os.path.dirname(path)
        if not path or folder in seen:
            continue
        seen.add(folder)
        root = pinned_fs.root_for(path, roots)
        if not root or not os.path.isdir(root):
            continue
        try:
            if not pinned_fs.links_work(root, path):
                return "LINK_UNSUPPORTED", (
                    f"The folder {folder} is on a filesystem without hard links. Moving a file "
                    "without ever replacing another one needs them, so nothing was changed. Keep "
                    "the library and the quarantine folder on a filesystem with hard links "
                    "(for example ext4, XFS, Btrfs, ZFS or NFS).")
        except OSError as exc:
            return "LINK_CHECK_FAILED", (
                f"Could not check the folder {folder} before moving files "
                f"({exc.strerror or exc}); nothing was changed. Make sure Web Manager can write "
                "to it, then try again.")
    return None


def _import_records():
    """Every readable import-rollback record: (quarantine id, manifest)."""
    root = _quarantine_root()
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return
    for name in names:
        folder = _manifest_dir(name)
        if folder is None:
            continue
        try:
            with open(os.path.join(folder, MANIFEST_NAME), encoding="utf-8") as fh:
                manifest = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(manifest, dict) and manifest.get("kind") == IMPORT_ROLLBACK_KIND:
            yield name, manifest


def _recorded_undo(key: str) -> Optional[Dict[str, Any]]:
    """The outcome any import record keeps for this undo key (F6): a key is
    global, like the rollback's, so reusing it on another record after the
    registry forgot it is a collision, not a new undo."""
    for _name, manifest in _import_records():
        kept = (manifest.get("undo_results") or {}).get(key) if isinstance(manifest.get("undo_results"), dict) else None
        if isinstance(kept, dict):
            return kept
    return None


def _recorded_rollback(key: str, fingerprint: str) -> Optional[Tuple[str, Optional[Dict[str, Any]], str]]:
    """The outcome the engine's own record keeps for an import rollback run
    with this idempotency key: ("succeeded", result, "") or ("failed", None,
    error), or ("collision", None, "") for a different request under the
    same key (P5); None when no record has one (never ran, or changed
    nothing). An incomplete rollback stays a failure even after it was
    undone (N1)."""
    for name, manifest in _import_records():
        if manifest.get("idempotency_key") != key:
            continue
        status = manifest.get("status")
        if status == "compensated":
            continue  # changed nothing: the key was forgotten
        if manifest.get("request_fingerprint") not in (None, fingerprint):
            return "collision", None, ""
        if isinstance(manifest.get("result"), dict):
            return "succeeded", manifest["result"], ""
        return "failed", None, str(manifest.get("error") or _incomplete(name))
    return None


@ops.webmanager_bp.route("/import/rollback", methods=["POST"])
def run_import_rollback():
    """Undo a confirmed import: quarantine the imported files, drop the rows."""
    data = request.get_json(force=True, silent=True) or {}
    if not pinned_fs.supported():
        return _error(_UNSUPPORTED, "PINNED_FS_UNSUPPORTED", 409)
    lib = g.lib
    try:
        album_id = int(data.get("album_id"))
    except (TypeError, ValueError):
        return _error("album_id must be an integer", "INVALID_ALBUM_ID")
    requested = data.get("item_ids")
    if not isinstance(requested, list) or not requested:
        return _error("item_ids must be a non-empty list", "INVALID_ITEM_IDS")
    if len(requested) > MAX_ITEMS:
        return _error(f"item_ids must hold at most {MAX_ITEMS} entries", "INVALID_ITEM_IDS")
    move_files = bool(data.get("move_files", True))
    # dry_run: validate and report exactly what would be quarantined and
    # pruned, changing nothing and recording no operation (F5).
    # Strictly a bool (N1): a truthy string must never fall through to a real
    # rollback. Refused before any lookup, operation record or file access.
    dry_run = data.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return _error("dry_run must be true or false", "INVALID_DRY_RUN")

    # Precheck before the album/item lookups: a retry after a successful
    # rollback must replay the original result instead of ALBUM_NOT_FOUND (H5).
    op_id = token = fingerprint = None
    if not dry_run:
        op_id, fingerprint, early, token = ops._idempotency_precheck("import_rollback", data, with_token=True)
        if early is not None:
            return early
        # The registry entry is gone (a restart, or retention), but the
        # engine's own record keeps the outcome for good (#893 review F3).
        recorded = _recorded_rollback(op_id, fingerprint) if request.headers.get("Idempotency-Key") else None
        if recorded is not None:
            status, result, error = recorded
            if status == "collision":
                ops.forget_operation(op_id, token)
                return _error("Operation ID collision: payload does not match existing operation",
                              "OPERATION_COLLISION", 409)
            if status == "succeeded":
                ops.update_operation(op_id, "succeeded", result=result)
                return jsonify({"operation_id": op_id, "status": "succeeded", "result": result}), 200
            ops.update_operation(op_id, "failed", error=error, error_code="ROLLBACK_FAILED")
            return jsonify({"operation_id": op_id, "status": "failed", "error": error,
                            "error_code": "ROLLBACK_FAILED"}), 500

    def fail(message: str, code: str, status: int = 400, mutated: bool = False):
        # A refusal before the first change forgets the key, so the same
        # request can run once the cause is fixed (B1). Only a failure after
        # something changed is kept, and replayed.
        if op_id is not None:
            if mutated:
                ops.update_operation(op_id, "failed", error=message, error_code=code)
            else:
                ops.forget_operation(op_id, token)
        return _error(message, code, status)

    album = lib.get_album(album_id)
    if album is None:
        return fail("album not found", "ALBUM_NOT_FOUND", 404)

    # Validate every item before changing anything.
    plan: List[Dict[str, Any]] = []
    seen = set()
    for raw in requested:
        try:
            item_id = int(raw)
        except (TypeError, ValueError):
            return fail("item_ids must be integers", "INVALID_ITEM_IDS")
        if item_id in seen:
            return fail(f"item {item_id} listed twice", "DUPLICATE_ITEM")
        seen.add(item_id)
        item = lib.get_item(item_id)
        if item is None:
            return fail(f"item {item_id} not found", "ITEM_NOT_FOUND", 404)
        if item.album_id != album_id:
            return fail(f"item {item_id} is not in album {album_id}", "ITEM_NOT_IN_ALBUM", 409)
        path = _fspath(item.path)
        if move_files:
            if not os.path.isfile(path):
                return fail(f"item {item_id}: file missing", "ITEM_PATH_INVALID")
            if not _inside_allowed(path):
                return fail(f"item {item_id}: file outside allowed roots", "ITEM_PATH_INVALID")
            if not _plain_file(path):
                return fail(f"item {item_id}: file is reached through a link", "ITEM_PATH_INVALID")
        plan.append({"item": item, "path": path, "snapshot": _snapshot(item)})

    if dry_run:
        paths = [step["path"] for step in plan]
        art_path = _art_to_quarantine(lib, album, set(paths)) if move_files else ""
        # Sec R4-1: a preview never writes into the library's folders; only
        # the quarantine folder is probed here, the album folders on apply.
        refusal = _link_refusal([os.path.join(_quarantine_root(), "x")]) if move_files else None
        if refusal:
            return fail(refusal[1], refusal[0], 409)
        moved = paths + ([art_path] if art_path else [])
        live_ids = {int(i.id) for i in lib.items(f"album_id:{album_id}")}
        return jsonify({"dry_run": True, "album_id": album_id, "files_moved": move_files,
                        "membership_matches": live_ids == seen,
                        "files": paths if move_files else [], "art": art_path,
                        "quarantine_root": _quarantine_root() if move_files else "",
                        "pruned_dirs": (_prune_empty_dirs(moved, _prune_stops(lib), gone=moved)
                                        if move_files else [])})

    quarantine_id = uuid.uuid4().hex
    qdir = os.path.join(_quarantine_root(), quarantine_id)
    album_snapshot = _album_snapshot(album)
    records: List[Dict[str, Any]] = []
    try:
        for index, step in enumerate(plan):
            records.append({
                "item_id": step["snapshot"].get("id"),
                "original_path": step["path"],
                "quarantine_path": (os.path.join(qdir, "files",
                                                 f"{index:03d}_{os.path.basename(step['path'])}")
                                    if move_files else ""),
                "sha256": _sha256_file(step["path"]) if move_files else "",
                "snapshot": step["snapshot"],
                "file_moved": False,
                "row_removed": False,
            })
    except Exception:
        # A file changed or became unreadable between validation and here.
        # Nothing has been moved or removed yet.
        ops.log.exception("import rollback could not hash its sources")
        return fail(_NOT_STARTED, "ROLLBACK_NOT_STARTED", 409)
    # Q1b-D12: the album's cover goes too. Beets wrote it during the import
    # (set_art never overwrites; it picks a unique name), so it is part of what
    # the import created. Kept when another album row shares it.
    art: Optional[Dict[str, Any]] = None
    if move_files:
        art_path = _art_to_quarantine(lib, album, {r["original_path"] for r in records})
        if art_path:
            try:
                art = {"original_path": art_path, "sha256": _sha256_file(art_path), "file_moved": False,
                       "quarantine_path": os.path.join(qdir, "art", os.path.basename(art_path))}
            except OSError:
                ops.log.exception("import rollback could not hash the album art")
                return fail(_NOT_STARTED, "ROLLBACK_NOT_STARTED", 409)
    manifest: Dict[str, Any] = {"kind": IMPORT_ROLLBACK_KIND, "album_id": album_id,
                                "album_snapshot": album_snapshot, "items": records, "art": art,
                                "files_moved": move_files, "status": "applying", "pruned_dirs": [],
                                "idempotency_key": op_id,
                                "request_fingerprint": fingerprint}
    changed = False  # QA F2: did anything change before a failure?
    try:
        with ops.mutation_lock:
            # H4: the live album must still hold exactly the rows the import
            # created. Extra or missing rows mean the album changed since the
            # import, and removing it would orphan or misreport items.
            live_ids = {int(i.id) for i in lib.items(f"album_id:{album_id}")}
            if live_ids != seen:
                extra = sorted(live_ids - seen)
                missing = sorted(seen - live_ids)
                return fail("The album's items changed since the import "
                            f"(extra: {extra or 'none'}, missing: {missing or 'none'}); "
                            "review the album before undoing the import.",
                            "ALBUM_MEMBERSHIP_CHANGED", 409)
            album = lib.get_album(album_id)
            if album is None:
                return fail("album not found", "ALBUM_NOT_FOUND", 404)
            manifest["album_snapshot"] = _album_snapshot(album)
            album_snapshot = manifest["album_snapshot"]
            # The path/hash plan was built before the lock. Re-read both now so
            # a concurrent move or replacement cannot make us quarantine the
            # wrong bytes (Medium TOCTOU).
            for step, record in zip(plan, records):
                live = lib.get_item(int(record["item_id"]))
                if live is None or int(live.album_id) != album_id:
                    return fail(f"item {record['item_id']} changed while the rollback was preparing",
                                "ALBUM_MEMBERSHIP_CHANGED", 409)
                live_path = _fspath(live.path)
                if live_path != record["original_path"]:
                    return fail(f"item {record['item_id']} moved while the rollback was preparing",
                                "ITEM_PATH_CHANGED", 409)
                if move_files:
                    if not os.path.isfile(live_path) or not _plain_file(live_path):
                        return fail(f"item {record['item_id']}: file disappeared", "ITEM_PATH_INVALID")
                    if _sha256_file(live_path) != record["sha256"]:
                        return fail(f"item {record['item_id']}: file changed while the rollback was preparing",
                                    "ITEM_CONTENT_CHANGED", 409)
                step["item"] = live
                record["snapshot"] = _snapshot(live)
            # Under the lock, the whole eligibility check again (QA-N2): another
            # album may have started to share the cover, or it may have become
            # a symlink, since the plan was made.
            if art is not None and (_fspath(album.artpath) != art["original_path"]
                                    or _art_to_quarantine(lib, album, {r["original_path"] for r in records})
                                    != art["original_path"]
                                    or _sha256_file(art["original_path"]) != art["sha256"]):
                return fail("the album art changed while the rollback was preparing", "ART_CHANGED", 409)
            if move_files:
                refusal = _link_refusal([r["original_path"] for r in records]
                                        + ([art["original_path"]] if art else [])
                                        + [os.path.join(qdir, "files", "x")])
                if refusal:
                    return fail(refusal[1], refusal[0], 409)
            os.makedirs(os.path.join(qdir, "files"))
            # Written before the first move: a crash now has a record (H2).
            _write_manifest(qdir, manifest)
            changed = True
            for index, step in enumerate(plan):
                record = records[index]
                if move_files:
                    _recorded_move(qdir, manifest, record, step["path"], record["quarantine_path"], record["sha256"])
                    record["file_moved"] = True
                    _write_manifest(qdir, manifest)
                step["item"].remove(delete=False, with_album=False)
                record["row_removed"] = True
                _write_manifest(qdir, manifest)
            if art is not None:
                _recorded_move(qdir, manifest, art, art["original_path"], art["quarantine_path"], art["sha256"])
                art["file_moved"] = True
                _write_manifest(qdir, manifest)
            album.remove(delete=False, with_items=False)
            if move_files:
                manifest["pruned_dirs"] = _prune_empty_dirs(
                    [r["original_path"] for r in records] + ([art["original_path"]] if art else []),
                    _prune_stops(lib))
            result = {"success": True, "quarantine_id": quarantine_id, "album_id": album_id,
                      "quarantine_dir": qdir if move_files else "",
                      "removed": [{"item_id": r["item_id"], "original_path": r["original_path"],
                                   "quarantine_path": r["quarantine_path"]} for r in records],
                      "art": ({"original_path": art["original_path"], "quarantine_path": art["quarantine_path"]}
                              if art else None),
                      "pruned_dirs": manifest["pruned_dirs"],
                      "files_moved": move_files}
            # The outcome is kept with the engine's record, so a replayed key
            # returns it even after the registry forgot it (#893 review F3).
            manifest["status"] = "applied"
            manifest["result"] = result
            _write_manifest(qdir, manifest)
        ops.update_operation(op_id, "succeeded", result=result)
        return jsonify({"operation_id": op_id, **result})
    except Exception as exc:
        # F3: name a source the mover could not put back, in plain words.
        stranded = f" {exc}" if isinstance(exc, pinned_fs.Stranded) else ""
        if not changed:
            ops.log.exception("import rollback failed before it changed anything")
            for leftover in (os.path.join(qdir, "files"), qdir):
                try:
                    os.rmdir(leftover)
                except OSError:
                    pass
            return fail(_NOT_STARTED, "ROLLBACK_NOT_STARTED", 409)
        ops.log.exception("import rollback failed; restoring")
        # R3-4: a source left under its aside name is never "put back", even
        # when another file now has its original name.
        compensated = not stranded
        try:
            with ops.mutation_lock:
                # H1: the album row comes back FIRST, so every re-added item
                # keeps its album instead of becoming a singleton.
                if lib.get_album(album_id) is None:
                    _restore_album_row(lib, album_id, album_snapshot)
                # A path counts as restored only when this compensation moved
                # the quarantined file back to it (the pinned move verifies the
                # recorded sha256 and never replaces an entry). Something else
                # at an original path is another writer's file: the quarantined
                # copy stays, no row is re-added for it, and the record is
                # left incomplete for recovery (QA_INSTALL review A).
                def put_back(entry) -> bool:
                    nonlocal stranded
                    qpath, original = entry.get("quarantine_path") or "", entry["original_path"]
                    if not entry.get("file_moved"):
                        return True
                    if not qpath or not os.path.isfile(qpath) or os.path.lexists(original):
                        entry["restore_conflict"] = True
                        if os.path.lexists(original):
                            stranded += (f" Another file now exists at {original}; the imported file stays "
                                         f"in quarantine at {qpath}.")
                        return False
                    try:
                        _recorded_move(qdir, manifest, entry, qpath, original, str(entry.get("sha256") or ""))
                    except Exception as mexc:
                        ops.log.exception("import rollback could not put %s back", original)
                        if isinstance(mexc, pinned_fs.Stranded):
                            stranded += f" {mexc}"
                        entry["restore_conflict"] = True
                        return False
                    return True

                if art is not None and not put_back(art):
                    compensated = False
                for record in reversed(records):
                    back = put_back(record)
                    if not back:
                        compensated = False
                    if back and record.get("row_removed") and lib.get_item(record["item_id"]) is None:
                        try:
                            _readd(lib, record["snapshot"], record["original_path"], album_id=album_id)
                        except Exception:
                            compensated = False
                # F3: every original must be back, including one whose own
                # move failed and could not be put back.
                if move_files and any(not os.path.lexists(r["original_path"]) for r in records):
                    compensated = False
                if art is not None and not os.path.lexists(art["original_path"]):
                    compensated = False
                manifest["status"] = "compensated" if compensated else "incomplete"
                if not compensated:
                    manifest["error"] = _incomplete(quarantine_id) + stranded
                _write_manifest(qdir, manifest)
        except Exception as cexc:
            compensated = False
            if isinstance(cexc, pinned_fs.Stranded):
                stranded += f" {cexc}"
            ops.log.exception("import rollback restore failed")
            try:
                manifest["status"] = "incomplete"
                manifest["error"] = _incomplete(quarantine_id) + stranded
                _write_manifest(qdir, manifest)
            except Exception:
                pass
        if compensated:
            # QA F2: everything was put back, so nothing changed: a refusal
            # the same request may retry; the record stays for the audit.
            return fail("The rollback failed part-way and put everything back; nothing was changed "
                        f"(engine record {quarantine_id}).", "ROLLBACK_COMPENSATED", 409)
        return fail(_incomplete(quarantine_id) + stranded, "ROLLBACK_FAILED", 500, mutated=True)


@ops.webmanager_bp.route("/import/rollback/undo", methods=["POST"])
def run_import_rollback_undo():
    """Put an undone import back: the files where they were, the rows back."""
    data = request.get_json(force=True, silent=True) or {}
    if not pinned_fs.supported():
        return _error(_UNSUPPORTED, "PINNED_FS_UNSUPPORTED", 409)
    lib = g.lib
    folder = _manifest_dir(data.get("quarantine_id"))
    if folder is None:
        return _error("quarantine_id is not a valid engine quarantine id", "INVALID_QUARANTINE_ID")
    # The record's folder as the rollback named it (the configured quarantine
    # root, unresolved): the pinned moves walk below that root.
    lex_folder = os.path.join(_quarantine_root(), data["quarantine_id"])

    # Precheck before reading the manifest: a retry of a completed undo must
    # replay the original success, not IMPORT_ALREADY_UNDONE (H5).
    op_id, fingerprint, early, token = ops._idempotency_precheck("import_rollback_undo", data, with_token=True)
    if early is not None:
        return early

    def fail(message: str, code: str, status: int = 400, mutated: bool = False):
        # As for the rollback (B1): a refusal before the first change forgets
        # the key; only a failure after a change is kept and replayed.
        if mutated:
            ops.update_operation(op_id, "failed", error=message, error_code=code)
        else:
            ops.forget_operation(op_id, token)
        return _error(message, code, status)

    # F5: one undo at a time reads, checks and writes the record, so two
    # undos never act on, or save over, each other's view of it.
    with ops.mutation_lock:
        try:
            with open(os.path.join(folder, MANIFEST_NAME), encoding="utf-8") as fh:
                manifest = json.load(fh)
        except (OSError, ValueError):
            return fail("no engine import record for this id", "IMPORT_RECORD_NOT_FOUND", 404)
        if not isinstance(manifest, dict) or manifest.get("kind") != IMPORT_ROLLBACK_KIND:
            return fail("that record is not an import rollback", "WRONG_RECORD_KIND")
        status = manifest.get("status")
        # The outcome is kept with the engine's record, so a replayed key returns
        # it after a restart and after the registry forgot it (#893 review F3).
        # Every key's outcome is kept (N1), and replayed only for the same
        # request (P5).
        outcomes = manifest.get("undo_results") if isinstance(manifest.get("undo_results"), dict) else {}
        kept = _recorded_undo(op_id) if request.headers.get("Idempotency-Key") else None
        if isinstance(kept, dict):
            if kept.get("fingerprint") != fingerprint:
                return fail("Operation ID collision: payload does not match existing operation",
                            "OPERATION_COLLISION", 409)
            if kept.get("status") == "succeeded":
                ops.update_operation(op_id, "succeeded", result=kept.get("result"))
                return jsonify({"operation_id": op_id, "status": "succeeded", "result": kept.get("result")}), 200
            error = str(kept.get("error") or "Undo failed part-way.")
            ops.update_operation(op_id, "failed", error=error, error_code="UNDO_INCOMPLETE")
            return jsonify({"operation_id": op_id, "status": "failed", "error": error,
                            "error_code": "UNDO_INCOMPLETE"}), 500
        if status == "compensated":
            return fail("That import rollback failed and put everything back; there is nothing to undo.",
                        "IMPORT_ROLLBACK_INCOMPLETE", 409)
        if status not in ("applied", "applying", "incomplete", "undo_incomplete"):
            return fail("that import was already undone", "IMPORT_ALREADY_UNDONE", 409)
        # ``applying`` is a rollback interrupted after its durable manifest but
        # before its final status write, ``incomplete`` one whose compensation
        # did not finish, ``undo_incomplete`` an undo that failed part-way. Every
        # row/file below is preflighted against the disk and the library before
        # any change, so undo resumes from whatever partial state is there (H2,
        # #893 review F1).
        records = manifest.get("items") or []
        album_id = manifest.get("album_id")
        if not isinstance(album_id, int):
            return fail("the engine import record is malformed", "IMPORT_RECORD_INVALID")
        changed = album_was_missing = False
        try:
            with ops.mutation_lock:
                album_snapshot = manifest.get("album_snapshot") or {}
                album = lib.get_album(album_id)
                if album is not None and not _row_matches(album, album_snapshot):
                    return fail(f"album id {album_id} is taken again", "ALBUM_ID_OCCUPIED", 409)
                # R3-10: every move below (and settling one) needs hard links;
                # a folder without them refuses before anything changes.
                entries = [r for r in records if isinstance(r, dict)] + (
                    [manifest["art"]] if isinstance(manifest.get("art"), dict) else [])
                refusal = _link_refusal([p for e in entries if e.get("quarantine_path")
                                         for p in (_fspath(e.get("original_path")),
                                                   _fspath(e.get("quarantine_path"))) if p])
                if refusal:
                    return fail(refusal[1], refusal[0], 409)
                # F1: a move a crash cut short is finished (the copy is verified
                # identical) or reversed first, so the preflight sees whole files.
                for entry in [r for r in records if isinstance(r, dict)] + (
                        [manifest["art"]] if isinstance(manifest.get("art"), dict) else []):
                    try:
                        settled = _settle_recorded_move(entry)
                    except pinned_fs.Stranded as exc:
                        return fail(str(exc), "MOVE_STRANDED", 409)
                    except OSError:
                        return fail("recorded path is invalid", "RECORD_PATH_INVALID")
                    if settled:
                        ops.log.warning("import rollback undo: an interrupted move of %s was %s",
                                        entry.get("original_path"), settled)

                # H6: preflight EVERY source before changing anything. A record
                # whose quarantined file is gone (and whose original is not the
                # byte-identical one) must refuse, not re-add a row with no media.
                # The checks run under mutation_lock and the moves use O_EXCL, so
                # a file that appears later is never clobbered.
                moves: List[Dict[str, Any]] = []
                for record in records:
                    if not isinstance(record, dict):
                        return fail("the engine import record is malformed", "IMPORT_RECORD_INVALID")
                    original = _fspath(record.get("original_path"))
                    qpath = _fspath(record.get("quarantine_path"))
                    if not original or not _inside_allowed(original):
                        return fail("recorded path is invalid", "RECORD_PATH_INVALID")
                    if qpath and not (_contained(qpath, folder) and _under(qpath, lex_folder)
                                      and _plain_parents(qpath)):
                        return fail("recorded path is invalid", "RECORD_PATH_INVALID")
                    if not _plain_parents(original):
                        return fail("recorded path is invalid", "RECORD_PATH_INVALID")
                    want_sha = str(record.get("sha256") or "")
                    snapshot = record.get("snapshot") or {}
                    # A directory (or a dangling symlink) at the quarantine path is
                    # not a quarantined file; treat it as missing instead of
                    # handing it to the hasher or the mover.
                    q_exists = bool(qpath) and os.path.isfile(qpath)
                    o_exists = os.path.exists(original)
                    if not record.get("file_moved") and q_exists and want_sha \
                            and os.path.isfile(original) and _sha256_file(original) == want_sha:
                        # N3: a crash during the copy left a partial quarantine
                        # file beside the intact original. The original is the
                        # import's file; the partial copy is left where it is.
                        ops.log.warning("import rollback undo: %s is intact; leaving the partial "
                                        "quarantine copy %s in place", original, qpath)
                        move = False
                    else:
                        if q_exists and want_sha and _sha256_file(qpath) != want_sha:
                            return fail(f"quarantined file for item {record.get('item_id')} changed; "
                                        "nothing was restored", "QUARANTINE_FILE_CHANGED", 409)
                        if qpath:
                            if q_exists and o_exists and want_sha and _sha256_file(original) == want_sha:
                                # A previous undo copied the file back but did not
                                # remove the quarantine copy.
                                move = False
                            elif q_exists and o_exists:
                                return fail(f"{original} is occupied", "ORIGINAL_PATH_OCCUPIED", 409)
                            elif q_exists:
                                move = True
                            elif o_exists and want_sha and _sha256_file(original) == want_sha:
                                # A previous partial undo already put this file back.
                                move = False
                            elif o_exists:
                                return fail(f"{original} is occupied", "ORIGINAL_PATH_OCCUPIED", 409)
                            else:
                                return fail(f"quarantined file for item {record.get('item_id')} is missing; "
                                            "nothing was restored", "QUARANTINE_FILE_MISSING", 409)
                        elif not os.path.isfile(original):
                            return fail(f"file for item {record.get('item_id')} is missing; nothing was restored",
                                        "ITEM_PATH_INVALID", 409)
                        else:
                            move = False

                    # Is the row already back from a previous partial undo?
                    has_row = False
                    for live in (lib.items(f"album_id:{album_id}") if album is not None else []):
                        if _fspath(live.path) == original:
                            if not _row_matches(live, snapshot):
                                return fail(f"an item at {original} changed since the import; "
                                            "nothing was restored", "ITEM_PATH_OCCUPIED", 409)
                            has_row = True
                            break
                    old_id = record.get("item_id")
                    if not has_row and str(old_id).isdigit():
                        row = lib.get_item(int(old_id))
                        has_row = row is not None and _row_matches(row, snapshot)
                    moves.append({"record": record, "original": original, "qpath": qpath,
                                  "move": move, "has_row": has_row, "snapshot": snapshot})

                art = manifest.get("art") if isinstance(manifest.get("art"), dict) else None
                art_move = False
                a_orig = _fspath((art or {}).get("original_path"))
                a_q = _fspath((art or {}).get("quarantine_path"))
                if art is not None and (not a_orig or not _inside_allowed(a_orig)
                                        or not a_q or not _contained(a_q, folder) or not _under(a_q, lex_folder)
                                        or not _plain_parents(a_q)
                                        or not _plain_parents(a_orig)):
                    return fail("recorded path is invalid", "RECORD_PATH_INVALID")
                # A crash between the cover's move and the manifest write that
                # records it leaves file_moved false with the file already in
                # quarantine: the file on disk decides (F2).
                if art is not None and (art.get("file_moved") or os.path.isfile(a_q)):
                    a_sha = str(art.get("sha256") or "")
                    if not art.get("file_moved") and os.path.isfile(a_q) and a_sha \
                            and os.path.isfile(a_orig) and _sha256_file(a_orig) == a_sha:
                        # N3, as for the items: the intact original stays and the
                        # partial quarantine copy is left in place.
                        ops.log.warning("import rollback undo: %s is intact; leaving the partial "
                                        "quarantine copy %s in place", a_orig, a_q)
                    elif os.path.isfile(a_q):
                        if a_sha and _sha256_file(a_q) != a_sha:
                            return fail("quarantined album art changed; nothing was restored",
                                        "QUARANTINE_FILE_CHANGED", 409)
                        if os.path.exists(a_orig):
                            # Same rule as the items: a crash mid-copy leaves both;
                            # a byte-identical original is already back.
                            if not (a_sha and os.path.isfile(a_orig) and _sha256_file(a_orig) == a_sha):
                                return fail(f"{a_orig} is occupied", "ORIGINAL_PATH_OCCUPIED", 409)
                        else:
                            art_move = True
                    elif not (os.path.isfile(a_orig) and a_sha and _sha256_file(a_orig) == a_sha):
                        return fail("quarantined album art is missing; nothing was restored",
                                    "QUARANTINE_FILE_MISSING", 409)

                # N4: ``changed`` follows the first real write, not the intent.
                if album is None:
                    album_was_missing = True
                    album = _restore_album_row(lib, album_id, album_snapshot)
                changed = changed or album_was_missing
                if art_move:
                    _recorded_move(folder, manifest, art, _fspath(art["quarantine_path"]), _fspath(art["original_path"]), a_sha)
                    changed = True
                restored = []
                for step in moves:
                    record = step["record"]
                    original = step["original"]
                    if step["move"]:
                        _recorded_move(folder, manifest, record, step["qpath"], original, str(record.get("sha256") or ""))
                        changed = True
                    item = None
                    if step["has_row"]:
                        for live in lib.items(f"album_id:{album.id}"):
                            if _fspath(live.path) == original and _row_matches(live, step["snapshot"]):
                                item = live
                                break
                        if item is None:
                            raise OSError(f"the restored row for {original} disappeared")
                    else:
                        item = _readd(lib, step["snapshot"], original, album_id=album.id)
                        changed = True
                    restored.append({"old_item_id": record.get("item_id"), "new_item_id": item.id,
                                     "path": original, "album_id": item.album_id})
                result = {"success": True, "restored": restored, "album_id": album.id}
                outcomes[op_id] = {"fingerprint": fingerprint, "status": "succeeded", "result": result}
                manifest.update(status="undone", undo_results=outcomes)
                _write_manifest(folder, manifest)
            ops.update_operation(op_id, "succeeded", result=result)
            return jsonify({"operation_id": op_id, **result})
        except Exception:
            if not changed and album_was_missing:
                try:  # a row half-written by _restore_album_row is a change
                    changed = lib.get_album(album_id) is not None
                except Exception:
                    changed = True
            if not changed:
                ops.log.exception("import rollback undo failed before it changed anything")
                return fail("The undo could not start; nothing was changed.", "UNDO_NOT_STARTED", 409)
            ops.log.exception("import rollback undo failed part-way")
            # Review F1: the record says so, and the next undo resumes from what
            # is on disk and in the library (every step is preflighted again).
            message = ("Undo failed part-way. Run the undo again to finish it from the engine record "
                       f"{data.get('quarantine_id')}.")
            try:
                outcomes[op_id] = {"fingerprint": fingerprint, "status": "failed", "error": message}
                manifest.update(status="undo_incomplete", undo_results=outcomes)
                _write_manifest(folder, manifest)
            except Exception:
                ops.log.exception("could not record the failed undo")
            return fail(message, "UNDO_INCOMPLETE", 500, mutated=True)


@ops.webmanager_bp.route("/item-path/restore", methods=["POST"])
def run_item_path_restore():
    """Serialize the exact-path restore with every other plugin mutation."""
    if not pinned_fs.supported():
        return _error(_UNSUPPORTED, "PINNED_FS_UNSUPPORTED", 409)
    with ops.mutation_lock:
        return _run_item_path_restore()


def _run_item_path_restore():
    """Put explicit tracks back at the exact paths an earlier apply moved them
    away from (C3).

    Beets' own move uses the configured path format, which can rename a file
    (`01 Track.wav` -> `01 Track 1.wav`) even when the album artist is the only
    field restored. An artist-folder rollback therefore cannot rely on
    ``beet modify -a`` alone: it asks this op for the original paths. The op is
    content-idempotent -- a file already at the target is accepted when its
    SHA-256 matches, so a crash between the move and the row update resumes --
    and it never replaces an existing file (``_move_no_clobber``).
    """
    data = request.get_json(force=True, silent=True) or {}
    entries = data.get("items")
    lib = g.lib
    op_id, _fingerprint, early = ops._idempotency_precheck("item_path_restore", data)
    if early is not None:
        return early

    def fail(message: str, code: str, status: int = 400):
        ops.update_operation(op_id, "failed", error=message, error_code=code)
        return _error(message, code, status)

    if not isinstance(entries, list) or not entries:
        return fail("items must be a non-empty list", "INVALID_ITEMS")
    if len(entries) > MAX_ITEMS:
        return fail(f"at most {MAX_ITEMS} paths per request", "TOO_MANY_ITEMS")

    prepared: List[Dict[str, Any]] = []
    targets: set = set()
    for raw in entries:
        if not isinstance(raw, dict):
            return fail("each item must be an object", "INVALID_ITEMS")
        try:
            iid = int(raw.get("id"))
        except (TypeError, ValueError):
            return fail("item id must be an integer", "INVALID_ITEM_ID")
        want = raw.get("path")
        if not isinstance(want, str) or not want.strip() or "\x00" in want:
            return fail("path must be a non-empty string", "INVALID_PATH")
        # Use the canonical value admitted by the containment resolver, not
        # the request spelling after a boolean check. This is the same
        # source-to-filesystem boundary used by the other plugin operations.
        target = ops.resolve_safe_descendant(want, ops.get_allowed_roots())
        if target is None:
            return fail("path outside allowed roots", "PATH_NOT_ALLOWED", 403)
        expected = str(raw.get("sha256") or "").lower()
        if expected and not (len(expected) == 64 and all(c in "0123456789abcdef" for c in expected)):
            return fail("sha256 must be a hex digest", "INVALID_SHA256")
        item = lib.get_item(iid)
        if item is None:
            return fail(f"item {iid} not found", "ITEM_NOT_FOUND", 404)
        src = _fspath(item.path)
        if src and not _inside_allowed(src):
            # Never move a file from outside the allowed roots into the
            # library: a stale or tampered row must not become a copy channel.
            return fail("source path outside allowed roots", "PATH_NOT_ALLOWED", 403)
        key = os.path.normcase(os.path.realpath(target))
        if key in targets:
            return fail("two items target the same path", "DUPLICATE_TARGET")
        targets.add(key)
        prepared.append({"id": iid, "from": src, "to": target,
                         "sha256": expected, "mode": ""})

    # Preflight every entry before touching a file. A destination that
    # already exists is never overwritten: the only accepted occupant is the
    # very file this operation already moved there (same digest), which is
    # the resume path after a crash.
    for p in prepared:
        src, dst = p["from"], p["to"]
        if os.path.isdir(dst):
            return fail(f"destination is a directory: {dst}", "DESTINATION_IS_DIRECTORY", 409)
        if src and os.path.exists(src) and not os.path.isfile(src):
            return fail(f"source is not a file: {src}", "SOURCE_NOT_A_FILE", 409)
        same = bool(src) and os.path.normcase(os.path.realpath(src)) == os.path.normcase(os.path.realpath(dst))
        if same:
            if not os.path.isfile(dst):
                return fail(f"file is missing: {dst}", "SOURCE_MISSING", 409)
            p["mode"] = "done"
        elif os.path.exists(dst):
            if not src or not os.path.exists(src):
                if not p["sha256"] or _sha256_file(dst) != p["sha256"]:
                    return fail(f"destination already exists: {dst}", "DESTINATION_OCCUPIED", 409)
                p["mode"] = "row"
            else:
                return fail(f"destination already exists: {dst}", "DESTINATION_OCCUPIED", 409)
        else:
            if not src or not os.path.exists(src):
                return fail(f"file is missing: {src or dst}", "SOURCE_MISSING", 409)
            p["mode"] = "move"

    # QA R4-1: every folder a move goes through has hard links, checked
    # before the first one, so no filesystem leaves a partial restore.
    refusal = _link_refusal([path for p in prepared if p["mode"] == "move" for path in (p["from"], p["to"])])
    if refusal:
        return fail(refusal[1], refusal[0], 409)

    restored: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for p in prepared:
        try:
            if p["mode"] == "move":
                if p["sha256"] and _sha256_file(p["from"]) != p["sha256"]:
                    failed.append({"id": p["id"], "error_code": "HASH_MISMATCH",
                                   "error": f"file changed since the rollback began: {p['from']}"})
                    continue
                _move_no_clobber(p["from"], p["to"], p["sha256"])
            if p["sha256"] and _sha256_file(p["to"]) != p["sha256"]:
                failed.append({"id": p["id"], "error_code": "HASH_MISMATCH",
                               "error": f"file did not verify after the restore: {p['to']}"})
                continue
            with lib.transaction():
                live = lib.get_item(p["id"])
                if live is None:
                    failed.append({"id": p["id"], "error_code": "ITEM_NOT_FOUND",
                                   "error": f"item {p['id']} disappeared"})
                    continue
                live.path = os.fsencode(p["to"])
                live.store()
            live = lib.get_item(p["id"])
            if live is None or os.path.normcase(os.path.abspath(_fspath(live.path))) != os.path.normcase(p["to"]):
                failed.append({"id": p["id"], "error_code": "ROW_NOT_RESTORED",
                               "error": f"item {p['id']} still points elsewhere"})
                continue
            restored.append({"id": p["id"], "path": p["to"], "resumed": p["mode"] != "move"})
        except Exception as exc:
            ops.log.exception("item path restore failed for %s", p["id"])
            failed.append({"id": p["id"], "error_code": "MOVE_FAILED", "error": str(exc)})

    result = {"success": not failed, "restored": restored, "failed": failed}
    if failed:
        ops.update_operation(op_id, "failed", error="Restore did not finish for every item",
                             error_code="RESTORE_FAILED", result=result)
    else:
        ops.update_operation(op_id, "succeeded", result=result)
    return jsonify({"operation_id": op_id, **result})
